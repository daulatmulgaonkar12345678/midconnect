"""
SEO refresh queue — database-backed regression (disposable MongoDB only).

Requires PHASE1_TEST_MONGO_URL and PHASE1_TEST_DB_NAME pointing at the
disposable loopback instance (guarded by phase1_db_guard). Skips otherwise, and
the skip reason is reported; a skip is NOT evidence of database behaviour.

Each test uses its own collection name inside the disposable database and
drops it afterwards.
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402
from services import seo_refresh_queue as q  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)


def _run(coro):
    return asyncio.run(coro)


async def _with_queue(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    # Each test gets its own disposable database, dropped as a whole afterwards.
    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
    db = client[iso_name]
    queue = q.SEORefreshQueue(db)
    try:
        await queue.ensure_indexes()
        return await fn(queue)
    finally:
        try:
            await client.drop_database(iso_name)
        finally:
            client.close()


def _pid():
    return uuid.uuid4().hex[:24]


def test_enqueue_coalesces_open_job_for_same_entity():
    entity = _pid()

    async def scenario(queue):
        a = await queue.enqueue("product", entity, "listing_price_changed")
        b = await queue.enqueue("product", entity, "listing_stock_changed")
        assert a["_id"] == b["_id"], "second change must coalesce into the open job"
        assert await queue.collection.count_documents({"dedupeKey": f"product:{entity}"}) == 1
        stored = await queue.collection.find_one({"_id": a["_id"]})
        assert stored["sourceVersion"] == 2
        assert stored["eventType"] == "listing_stock_changed"

    _run(_with_queue(scenario))


def test_completed_job_does_not_block_future_refresh():
    entity = _pid()

    async def scenario(queue):
        job = await queue.enqueue("product", entity, "product_updated")
        claimed = await queue.claim_next("w1")
        assert claimed["_id"] == job["_id"]
        assert await queue.complete(claimed) is True
        again = await queue.enqueue("product", entity, "listing_created")
        assert again["_id"] != job["_id"], "a completed entity must accept a new job"
        assert again["status"] == q.STATUS_PENDING

    _run(_with_queue(scenario))


def test_concurrent_claims_never_return_the_same_job():
    async def scenario(queue):
        for _ in range(5):
            await queue.enqueue("product", _pid(), "product_updated")

        async def claim(worker):
            return await queue.claim_next(worker)

        results = await asyncio.gather(*[claim(f"w{i}") for i in range(12)])
        claimed = [r for r in results if r is not None]
        ids = [r["_id"] for r in claimed]
        assert len(ids) == 5, "exactly the 5 runnable jobs are claimed"
        assert len(set(ids)) == len(ids), "no job may be claimed twice"

    _run(_with_queue(scenario))


def test_retry_then_success_and_backoff_is_in_future():
    entity = _pid()

    async def scenario(queue):
        await queue.enqueue("product", entity, "product_updated")
        job = await queue.claim_next("w1")
        status = await queue.fail_retryable(job, RuntimeError("transient"))
        assert status == q.STATUS_RETRY
        stored = await queue.collection.find_one({"_id": job["_id"]})
        assert stored["status"] == q.STATUS_RETRY
        assert stored["lockedBy"] is None
        assert stored["nextAttemptAt"] > datetime.now(timezone.utc) - timedelta(seconds=5)
        # Not runnable yet because of backoff.
        assert await queue.claim_next("w2") is None

    _run(_with_queue(scenario))


def test_max_attempts_moves_job_to_failed():
    entity = _pid()

    async def scenario(queue):
        await queue.enqueue("product", entity, "product_updated", max_attempts=2)
        first = await queue.claim_next("w1")
        assert await queue.fail_retryable(first, RuntimeError("boom")) == q.STATUS_RETRY
        # Make it runnable again immediately for the test.
        await queue.collection.update_one(
            {"_id": first["_id"]}, {"$set": {"nextAttemptAt": datetime.now(timezone.utc)}}
        )
        second = await queue.claim_next("w1")
        assert second["attempts"] == 2
        assert await queue.fail_retryable(second, RuntimeError("boom")) == q.STATUS_FAILED
        stored = await queue.collection.find_one({"_id": first["_id"]})
        assert stored["status"] == q.STATUS_FAILED
        assert "RuntimeError" in stored["lastError"]

    _run(_with_queue(scenario))


def test_permanent_failure_is_terminal_and_visible():
    entity = _pid()

    async def scenario(queue):
        await queue.enqueue("product", entity, "product_deleted")
        job = await queue.claim_next("w1")
        assert await queue.fail_permanent(job, LookupError("product gone")) == q.STATUS_FAILED
        counts = await queue.status_counts()
        assert counts[q.STATUS_FAILED] >= 1

    _run(_with_queue(scenario))


def test_abandoned_processing_job_is_recovered():
    entity = _pid()

    async def scenario(queue):
        await queue.enqueue("product", entity, "product_updated")
        job = await queue.claim_next("crashed-worker")
        # Simulate a worker that died long ago holding the lease.
        await queue.collection.update_one(
            {"_id": job["_id"]},
            {"$set": {"lockedAt": datetime.now(timezone.utc) - timedelta(hours=1)}},
        )
        recovered = await queue.recover_abandoned(lease_seconds=q.LEASE_SECONDS)
        assert recovered == 1
        stored = await queue.collection.find_one({"_id": job["_id"]})
        assert stored["status"] == q.STATUS_RETRY
        assert stored["lockedBy"] is None

        # And the job can be claimed again.
        again = await queue.claim_next("new-worker")
        assert again is not None and again["_id"] == job["_id"]

    _run(_with_queue(scenario))


def test_abandoned_job_out_of_attempts_fails_not_loops():
    entity = _pid()

    async def scenario(queue):
        await queue.enqueue("product", entity, "product_updated", max_attempts=1)
        job = await queue.claim_next("crashed-worker")
        await queue.collection.update_one(
            {"_id": job["_id"]},
            {"$set": {"lockedAt": datetime.now(timezone.utc) - timedelta(hours=1)}},
        )
        await queue.recover_abandoned(lease_seconds=q.LEASE_SECONDS)
        stored = await queue.collection.find_one({"_id": job["_id"]})
        assert stored["status"] == q.STATUS_FAILED

    _run(_with_queue(scenario))


def test_complete_rearms_when_newer_change_arrived_during_processing():
    entity = _pid()

    async def scenario(queue):
        await queue.enqueue("product", entity, "listing_price_changed")
        claimed = await queue.claim_next("w1")
        # A newer change lands while the worker is still processing.
        await queue.enqueue("product", entity, "listing_stock_changed")
        completed = await queue.complete(claimed)
        assert completed is False, "stale worker must not mark newer data fresh"
        stored = await queue.collection.find_one({"_id": claimed["_id"]})
        assert stored["status"] == q.STATUS_PENDING
        assert stored["completedAt"] is None

    _run(_with_queue(scenario))


def test_lost_lock_cannot_complete_a_job_claimed_by_someone_else():
    entity = _pid()

    async def scenario(queue):
        await queue.enqueue("product", entity, "product_updated")
        first = await queue.claim_next("w1")
        await queue.collection.update_one(
            {"_id": first["_id"]},
            {"$set": {"lockedBy": "w2-took-over"}},
        )
        completed = await queue.complete(first)
        assert completed is False
        stored = await queue.collection.find_one({"_id": first["_id"]})
        assert stored["status"] == q.STATUS_PROCESSING

    _run(_with_queue(scenario))


def test_indexes_enforce_single_open_job_per_entity():
    entity = _pid()

    async def scenario(queue):
        now = datetime.now(timezone.utc)
        base = {
            "dedupeKey": f"product:{entity}",
            "entityType": "product",
            "entityId": entity,
            "createdAt": now,
            "updatedAt": now,
            "nextAttemptAt": now,
        }
        await queue.collection.insert_one({**base, "status": q.STATUS_PENDING})
        from pymongo.errors import DuplicateKeyError

        with pytest.raises(DuplicateKeyError):
            await queue.collection.insert_one({**base, "status": q.STATUS_PROCESSING})
        # A completed job with the same key is allowed.
        await queue.collection.insert_one({**base, "status": q.STATUS_COMPLETED})

    _run(_with_queue(scenario))
