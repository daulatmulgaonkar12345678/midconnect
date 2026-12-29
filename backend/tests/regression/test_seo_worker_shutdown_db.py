"""
Worker shutdown safety (disposable MongoDB only).

A claim abandoned by shutdown or cancellation must not be left PROCESSING until its
10 minute lease expires, and a worker that is cancelled mid-generation must never
persist stale SEO output. These tests drive the real worker, the real queue and the
real product-processing path.

Covered:
  * ``release_claim()`` returns a claim to PENDING without recording an outcome;
  * it is fenced by the lease token, so a stale claim cannot disturb a newer owner;
  * a cancelled ``run_once()`` releases its claim (no stuck job);
  * cancellation before any product write leaves the product untouched;
  * a permanent shutdown after cancelling leaves nothing still PROCESSING;
  * the attempt is not refunded, so a job that repeatedly kills its worker still
    stops at ``maxAttempts``;
  * the heartbeat survives a transient renewal error instead of silently stopping.
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402
from services import seo_refresh_queue as q  # noqa: E402
from services import seo_refresh_worker as w  # noqa: E402
from services.seo_service import SEO_VERSION  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)

T = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)


def _run(coro):
    return asyncio.run(coro)


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000, tz_aware=True)
    db = client[iso]
    try:
        return await fn(db)
    finally:
        q.reset_queue_availability(db)
        try:
            await client.drop_database(iso)
        finally:
            client.close()


async def _ready(db, *, products=1):
    """An AVAILABLE queue plus N weak products with an open job each."""
    await q.verify_indexes(db, force=True)
    cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": SEO_VERSION})
    ids = []
    queue = q.SEORefreshQueue(db)
    for i in range(products):
        pid = ObjectId()
        ids.append(pid)
        await db.products.insert_one({
            "_id": pid, "name": "industrial pump %d" % i, "slug": "pump-%d" % i,
            "categoryId": cat.inserted_id, "isActive": True, "isDeleted": False,
            "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
        })
        await queue.enqueue(q.ENTITY_PRODUCT, str(pid), "product_updated")
    return ids, queue


# ------------------------------------------------------- release_claim
def test_release_claim_returns_a_claim_to_pending():
    """The job becomes runnable again at once instead of waiting out the lease."""
    async def scenario(db):
        _, queue = await _ready(db)
        job = await queue.claim_next("worker-1")
        released = await queue.release_claim(job)
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        return released, stored

    released, stored = _run(_with_db(scenario))
    assert released is True
    assert stored["status"] == q.STATUS_PENDING
    assert stored["lockedAt"] is None
    assert stored["lockedBy"] is None
    assert stored["leaseToken"] is None
    assert stored["nextAttemptAt"] is not None, "a released job must be runnable now"


def test_release_claim_does_not_refund_the_attempt():
    """Repeated cancellation must still stop at maxAttempts instead of looping."""
    async def scenario(db):
        _, queue = await _ready(db)
        job = await queue.claim_next("worker-1")
        assert job["attempts"] == 1
        await queue.release_claim(job)
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        return job["attempts"], stored["attempts"]

    claimed, stored = _run(_with_db(scenario))
    assert stored == claimed, "the attempt count must not be reset by a release"


def test_release_claim_is_fenced_against_a_newer_owner():
    """A stale claim must not overwrite the state of the job's new owner."""
    async def scenario(db):
        _, queue = await _ready(db)
        stale = await queue.claim_next("worker-1")
        # Simulate lease expiry and recovery, then a fresh claim by someone else.
        await db[q.COLLECTION_NAME].update_one(
            {"_id": stale["_id"]},
            {"$set": {"lockedAt": datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)}},
        )
        assert await queue.recover_abandoned() == 1
        fresh = await queue.claim_next("worker-2")
        assert fresh is not None and fresh["_id"] == stale["_id"]
        released = await queue.release_claim(stale)      # old token: must be refused
        stored = await db[q.COLLECTION_NAME].find_one({"_id": stale["_id"]})
        return released, stored, fresh

    released, stored, fresh = _run(_with_db(scenario))
    assert released is False
    assert stored["status"] == q.STATUS_PROCESSING, "the new owner's claim must survive"
    assert stored["leaseToken"] == fresh["leaseToken"]
    assert stored["lockedBy"] == "worker-2"


def test_release_claim_refuses_while_the_queue_is_unavailable():
    """Releasing rewrites `status`, the field the unique index covers: not while unverified."""
    async def scenario(db):
        _, queue = await _ready(db)
        job = await queue.claim_next("worker-1")
        q._availability[q._queue_key(db)] = {
            **q._unverified(), "state": q.STATE_DUPLICATES, "available": False,
        }
        released = await queue.release_claim(job)
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        return released, stored["status"]

    released, status = _run(_with_db(scenario))
    assert released is False
    assert status == q.STATUS_PROCESSING, "no record is touched while the queue is unavailable"


# -------------------------------------------- cancellation during processing
def test_cancelled_run_once_releases_the_claim_and_writes_nothing(monkeypatch):
    """Cancellation mid-generation: no stuck job, no stale SEO on the product."""
    async def scenario(db):
        ids, queue = await _ready(db)
        pid = ids[0]
        worker = w.SEORefreshWorker(db, worker_id="worker-cancel")

        async def hang(db_, job, owns_lease=None):
            await asyncio.Event().wait()          # never returns: cancelled instead
        monkeypatch.setattr(w, "process_product_job", hang)

        task = asyncio.create_task(worker.run_once())
        await asyncio.sleep(0.15)                 # let it claim and start processing
        claimed = await db[q.COLLECTION_NAME].find_one({"status": q.STATUS_PROCESSING})
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        stored = await db[q.COLLECTION_NAME].find_one({"_id": claimed["_id"]})
        product = await db.products.find_one({"_id": pid})
        return claimed, stored, product

    claimed, stored, product = _run(_with_db(scenario))
    assert claimed is not None, "the job must have been claimed before the cancel"
    assert stored["status"] == q.STATUS_PENDING, "a cancelled claim must not stay PROCESSING"
    assert stored["leaseToken"] is None
    # Nothing was generated, so nothing may have been written to the product.
    assert product.get("seoTitle") is None
    assert product.get("seoVersion") is None
    assert product.get("seoFreshAt") is None


def test_cancelled_run_once_leaves_no_processing_job_behind():
    """After a cancelled run the queue has no PROCESSING row to wait out."""
    async def scenario(db):
        await _ready(db, products=2)
        worker = w.SEORefreshWorker(db, worker_id="worker-shutdown")

        real = w.process_product_job
        async def slow(db_, job, owns_lease=None):
            await asyncio.sleep(5)
            return await real(db_, job, owns_lease=owns_lease)
        w.process_product_job = slow
        try:
            task = asyncio.create_task(worker.run_once())
            await asyncio.sleep(0.15)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        finally:
            w.process_product_job = real
        return await db[q.COLLECTION_NAME].count_documents({"status": q.STATUS_PROCESSING})

    stuck = _run(_with_db(scenario))
    assert stuck == 0, "shutdown must not leave a job PROCESSING for the lease duration"


def test_worker_stop_is_idempotent_and_leaves_no_task():
    async def scenario(db):
        await _ready(db)
        worker = w.SEORefreshWorker(db, worker_id="worker-stop")
        await worker.start()
        await worker.start()                     # second start must not create a task
        await worker.stop(timeout=5)
        await worker.stop(timeout=5)             # second stop must be safe
        return worker.running, worker._task

    running, task = _run(_with_db(scenario))
    assert running is False
    assert task is None


# ------------------------------------------------------------ heartbeat
def test_heartbeat_keeps_renewing_after_a_transient_error(monkeypatch):
    """A momentary database error must not silently disable lease renewal."""
    async def scenario(db):
        _, queue = await _ready(db)
        job = await queue.claim_next("worker-hb")
        # Acquire the product first, exactly as ``run_once`` does before it starts the
        # heartbeat. Without it the heartbeat's PRODUCT renewal is legitimately rejected
        # (this claim owns no product) and it would fail closed -- which is the correct
        # behaviour, but not the one this test is about (a transient DATABASE error).
        assert await w.acquire_product_ownership(db, job, queue=queue) is True
        calls = {"renew": 0}
        real = queue.renew_lease

        async def flaky(j):
            calls["renew"] += 1
            if calls["renew"] == 1:
                raise RuntimeError("simulated transient error")
            return await real(j)
        monkeypatch.setattr(queue, "renew_lease", flaky)
        monkeypatch.setattr(q, "LEASE_SECONDS", 0.15)

        worker = w.SEORefreshWorker(db, worker_id="worker-hb")
        worker.queue = queue
        # The heartbeat takes the run it must stop and the event reporting why.
        processing = asyncio.create_task(asyncio.Event().wait())
        ownership_lost = asyncio.Event()
        hb = asyncio.create_task(worker._heartbeat(job, processing, ownership_lost))
        await asyncio.sleep(0.5)
        hb.cancel()
        try:
            await hb
        except asyncio.CancelledError:
            pass
        processing.cancel()
        try:
            await processing
        except asyncio.CancelledError:
            pass
        assert ownership_lost.is_set() is False
        still_owned = await queue.owns_claim(job)
        return calls["renew"], still_owned

    renewals, still_owned = _run(_with_db(scenario))
    assert renewals >= 2, "the heartbeat must retry after an error"
    assert still_owned is True, "the claim must not be lost because of one error"
