"""
Lease fencing for the SEO refresh queue (disposable MongoDB only).

Each claim gets its own leaseToken. An expired or superseded claim must never
complete, fail, re-arm or renew a job owned by a newer claim, even when both
claims were made by the same worker identity.

Uses the existing Phase 1 guard: PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME.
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


async def _with_queue(scenario):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
    db = client[iso_name]
    queue = q.SEORefreshQueue(db)
    try:
        await queue.ensure_indexes()
        return await scenario(queue)
    finally:
        try:
            await client.drop_database(iso_name)
        finally:
            client.close()


def _pid():
    return str(uuid.uuid4().hex[:24])


def _expire(queue, job_id):
    return queue.collection.update_one(
        {"_id": job_id},
        {"$set": {"lockedAt": datetime.now(timezone.utc) - timedelta(hours=1)}},
    )


def test_each_claim_gets_a_distinct_lease_token():
    async def scenario(queue):
        await queue.enqueue("product", _pid(), "product_updated")
        first = await queue.claim_next("same-worker")
        assert first["leaseToken"]
        await _expire(queue, first["_id"])
        await queue.recover_abandoned(lease_seconds=q.LEASE_SECONDS)
        second = await queue.claim_next("same-worker")
        assert second["_id"] == first["_id"]
        assert second["leaseToken"] != first["leaseToken"]

    _run(_with_queue(scenario))


def test_same_worker_expired_claim_cannot_complete_newer_claim():
    async def scenario(queue):
        await queue.enqueue("product", _pid(), "product_updated")
        old = await queue.claim_next("same-worker")
        await _expire(queue, old["_id"])
        await queue.recover_abandoned(lease_seconds=q.LEASE_SECONDS)
        new = await queue.claim_next("same-worker")

        assert await queue.complete(old) is False
        stored = await queue.collection.find_one({"_id": new["_id"]})
        assert stored["status"] == q.STATUS_PROCESSING
        assert stored["leaseToken"] == new["leaseToken"]

        assert await queue.complete(new) is True

    _run(_with_queue(scenario))


def test_same_worker_expired_claim_cannot_retry_or_fail_newer_claim():
    async def scenario(queue):
        await queue.enqueue("product", _pid(), "product_updated", max_attempts=5)
        old = await queue.claim_next("same-worker")
        await _expire(queue, old["_id"])
        await queue.recover_abandoned(lease_seconds=q.LEASE_SECONDS)
        new = await queue.claim_next("same-worker")

        status = await queue.fail_retryable(old, RuntimeError("stale"))
        assert status == q.STATUS_LEASE_LOST
        status = await queue.fail_permanent(old, LookupError("stale"))
        assert status == q.STATUS_LEASE_LOST
        stored = await queue.collection.find_one({"_id": new["_id"]})
        assert stored["status"] == q.STATUS_PROCESSING
        assert stored["lastError"] != "RuntimeError: stale"

    _run(_with_queue(scenario))


def test_failure_transition_reports_lease_lost_instead_of_success():
    async def scenario(queue):
        await queue.enqueue("product", _pid(), "product_updated")
        job = await queue.claim_next("w1")
        # Another actor takes the job over: token changes.
        await queue.collection.update_one(
            {"_id": job["_id"]}, {"$set": {"leaseToken": uuid.uuid4().hex}}
        )
        assert await queue.fail_retryable(job, RuntimeError("x")) == q.STATUS_LEASE_LOST
        assert await queue.fail_permanent(job, LookupError("x")) == q.STATUS_LEASE_LOST
        stored = await queue.collection.find_one({"_id": job["_id"]})
        assert stored["status"] == q.STATUS_PROCESSING

    _run(_with_queue(scenario))


def test_lease_renewal_by_current_owner_and_rejection_by_old_owner():
    async def scenario(queue):
        await queue.enqueue("product", _pid(), "product_updated")
        old = await queue.claim_next("same-worker")
        await _expire(queue, old["_id"])
        await queue.recover_abandoned(lease_seconds=q.LEASE_SECONDS)
        new = await queue.claim_next("same-worker")

        assert await queue.renew_lease(old) is False
        assert await queue.renew_lease(new) is True
        stored = await queue.collection.find_one({"_id": new["_id"]})
        assert datetime.now(timezone.utc) - stored["lockedAt"].replace(tzinfo=timezone.utc) < timedelta(minutes=1)

    _run(_with_queue(scenario))


def test_concurrent_claims_return_exactly_one_owner():
    async def scenario(queue):
        await queue.enqueue("product", _pid(), "product_updated")
        results = await asyncio.gather(
            queue.claim_next("w1"), queue.claim_next("w2"), queue.claim_next("w3")
        )
        claimed = [r for r in results if r is not None]
        assert len(claimed) == 1
        assert claimed[0]["leaseToken"]

    _run(_with_queue(scenario))
