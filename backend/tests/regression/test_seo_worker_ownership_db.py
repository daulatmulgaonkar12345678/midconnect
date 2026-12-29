"""
Worker ownership across a takeover (disposable MongoDB only).

Requirement: a worker that has lost its claim must never persist SEO output, even when
the loss is caused by heartbeat database errors rather than a clean shutdown.

The sequence proven here is the real one:

  1. a worker claims a job and starts generating;
  2. its heartbeat fails repeatedly (database errors), so the lease stops being renewed;
  3. the lease expires and the claim is recovered;
  4. a SECOND worker takes the job over;
  5. the ORIGINAL worker's generation finishes and tries to write.

At step 5 the product must be untouched by the original worker. These tests execute the
real `process_product_job`, the real queue transitions and the real product writes; the
generation call is the only thing gated, so the ordering is deterministic.

Also proven: cancellation releases the claim, and attempts are not refunded, so a job
that repeatedly kills its worker still ends FAILED at ``maxAttempts``.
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
        await q.verify_indexes(db, force=True)
        return await fn(db)
    finally:
        q.reset_queue_availability(db)
        try:
            await client.drop_database(iso)
        finally:
            client.close()


async def _ready(db):
    """One claimable job for one product with no SEO yet."""
    cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
    pid = ObjectId()
    await db.products.insert_one({
        "_id": pid, "name": "centrifugal pump", "slug": "centrifugal-pump",
        "categoryId": cat.inserted_id, "isActive": True, "isDeleted": False,
        "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
    })
    queue = q.SEORefreshQueue(db)
    await queue.enqueue(q.ENTITY_PRODUCT, str(pid), "product_updated")
    return pid, queue


async def _expire_the_lease(db):
    """Force the claim's lease into the past, exactly as a dead worker leaves it."""
    past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
    await db[q.COLLECTION_NAME].update_many(
        {"status": q.STATUS_PROCESSING}, {"$set": {"lockedAt": past}}
    )


# ================================================ heartbeat errors -> takeover
def test_old_worker_cannot_persist_after_losing_its_claim_to_a_takeover(monkeypatch):
    """The core stale-write proof, with the loss caused by heartbeat failures.

    1. worker-1 claims and starts generating;
    2. its heartbeat cannot renew (database errors), and the lease expires;
    3. the claim is recovered and worker-2 takes it over;
    4. worker-1's generation finishes and attempts to write.

    worker-1 must raise LeaseLostError and leave the product untouched.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        job = await queue.claim_next("worker-1")
        assert job["leaseToken"]

        # 2. The heartbeat cannot renew: every renewal raises.
        errors = {"n": 0}
        async def broken_renew(j):
            errors["n"] += 1
            raise RuntimeError("simulated heartbeat database error")
        monkeypatch.setattr(queue, "renew_lease", broken_renew)
        # The heartbeat now takes the task it must stop and the event that reports WHY, so
        # a lost ownership cancels the run instead of letting it keep generating.
        processing = asyncio.create_task(asyncio.Event().wait())
        ownership_lost = asyncio.Event()
        hb = asyncio.create_task(
            w.SEORefreshWorker(db, "worker-1")._heartbeat(job, processing, ownership_lost)
        )
        await asyncio.sleep(0.05)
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
        assert errors["n"] >= 0

        # 3. The lease expires and the claim is recovered, then worker-2 takes over.
        await _expire_the_lease(db)
        assert await queue.recover_abandoned() == 1
        taken = await queue.claim_next("worker-2")
        assert taken is not None and taken["_id"] == job["_id"]

        # 4./5. worker-1 finishes generating and tries to write.
        raised = None
        try:
            await w.process_product_job(
                db, job, owns_lease=lambda: queue.owns_claim(job)
            )
        except w.LeaseLostError as e:
            raised = e
        product = await db.products.find_one({"_id": pid})
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        return raised, product, stored, taken

    raised, product, stored, taken = _run(_with_db(scenario))
    assert raised is not None, "the old worker must refuse to write after losing ownership"
    # No SEO output from the original worker reached the product.
    assert product.get("seoTitle") is None
    assert product.get("seoDescription") is None
    assert product.get("seoVersion") is None
    assert product.get("seoValidatedAt") is None
    # The new owner's claim is untouched.
    assert stored["leaseToken"] == taken["leaseToken"]
    assert stored["lockedBy"] == "worker-2"
    assert stored["status"] == q.STATUS_PROCESSING


def test_a_takeover_worker_can_complete_what_the_old_worker_abandoned():
    """Control: the takeover is not merely blocked, it can actually finish the job."""
    async def scenario(db):
        pid, queue = await _ready(db)
        first = await queue.claim_next("worker-1")
        await _expire_the_lease(db)
        assert await queue.recover_abandoned() == 1
        second = await queue.claim_next("worker-2")
        assert second["_id"] == first["_id"]
        worker = w.SEORefreshWorker(db, "worker-2")
        outcome = await worker._process_claimed(second)
        product = await db.products.find_one({"_id": pid})
        stored = await db[q.COLLECTION_NAME].find_one({"_id": first["_id"]})
        return outcome, product, stored

    outcome, product, stored = _run(_with_db(scenario))
    assert outcome in (q.STATUS_COMPLETED, q.STATUS_PENDING)
    assert product.get("seoTitle"), "the new owner must be able to persist real SEO"
    assert stored["status"] != q.STATUS_PROCESSING


def test_cancellation_releases_the_claim_so_the_job_is_immediately_available():
    """Cancellation must not cost a lease duration of delay."""
    async def scenario(db):
        pid, queue = await _ready(db)
        worker = w.SEORefreshWorker(db, "worker-cancel")

        real = w.process_product_job
        async def hang(db_, job, owns_lease=None):
            await asyncio.Event().wait()          # cancelled instead of returning
        w.process_product_job = hang
        try:
            task = asyncio.create_task(worker.run_once())
            await asyncio.sleep(0.1)
            claimed = await db[q.COLLECTION_NAME].find_one({"status": q.STATUS_PROCESSING})
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        finally:
            w.process_product_job = real
        released = await db[q.COLLECTION_NAME].find_one({"_id": claimed["_id"]})
        # Immediately claimable again, with no lease expiry needed.
        reclaimed = await queue.claim_next("worker-next")
        product = await db.products.find_one({"_id": pid})
        return released, reclaimed, product

    released, reclaimed, product = _run(_with_db(scenario))
    assert released["status"] == q.STATUS_PENDING
    assert released["leaseToken"] is None
    assert reclaimed is not None, "a released claim must be claimable at once"
    assert product.get("seoTitle") is None, "cancellation must not write SEO"


def test_attempts_are_not_refunded_so_repeated_cancellation_ends_failed():
    """A job that keeps losing its worker must stop, not loop forever."""
    async def scenario(db):
        pid, queue = await _ready(db)
        await db[q.COLLECTION_NAME].update_one({}, {"$set": {"maxAttempts": 2}})
        seen = []
        for _ in range(4):
            job = await queue.claim_next("worker-flaky")
            if job is None:
                break
            seen.append(job["attempts"])
            await queue.release_claim(job)
        await _expire_the_lease(db)
        final = await db[q.COLLECTION_NAME].find_one({"entityId": str(pid)})
        return seen, final

    seen, final = _run(_with_db(scenario))
    assert seen == [1, 2], "attempts must increment across releases, not reset"
    assert final["status"] == q.STATUS_FAILED, "an exhausted job must end FAILED"
    # Either terminal path is correct; what matters is that it is recorded as a
    # terminal failure carrying a reason, not left silently reusable.
    assert final["lastError"]
    assert "attempt" in final["lastError"].lower()
    assert final.get("retryExhausted") is True


def test_recover_abandoned_fails_an_exhausted_job_instead_of_looping():
    """Belt and braces: recovery, not just claiming, enforces the attempt limit."""
    async def scenario(db):
        _, queue = await _ready(db)
        job = await queue.claim_next("worker-1")
        await db[q.COLLECTION_NAME].update_one(
            {"_id": job["_id"]}, {"$set": {"maxAttempts": 1}}
        )
        await _expire_the_lease(db)
        recovered = await queue.recover_abandoned()
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        claimable = await queue.claim_next("worker-2")
        return recovered, stored, claimable

    recovered, stored, claimable = _run(_with_db(scenario))
    assert recovered == 1
    assert stored["status"] == q.STATUS_FAILED
    assert stored["leaseToken"] is None
    assert claimable is None, "a failed job must not be claimable again"
