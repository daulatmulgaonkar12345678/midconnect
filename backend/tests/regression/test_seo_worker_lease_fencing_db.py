"""
SEO refresh worker — lease fencing of the product write (disposable MongoDB only).

A claim whose lease was taken over must persist nothing: no generated SEO, no
freshness markers, and no completion. The new owner's claim is left untouched.

Uses the Phase 1 guard: PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME.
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


async def _with_db(scenario):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
    db = client[iso_name]
    try:
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "Cat", "seoVersion": 1})
        pid = ObjectId()
        await db.products.insert_one(
            {"_id": pid, "name": "Old Name", "categoryId": cat, "slug": "old-name", "seoVersion": 0}
        )
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        await queue.enqueue("product", str(pid), "product_updated")
        return await scenario(db, queue, pid)
    finally:
        try:
            await client.drop_database(iso_name)
        finally:
            client.close()


async def _steal_lease(db, queue, job_a):
    """Expire claim A and let the same worker identity reclaim the job (claim B)."""
    await db.seo_refresh_jobs.update_one(
        {"_id": job_a["_id"]},
        {"$set": {"lockedAt": datetime.now(timezone.utc) - timedelta(hours=1)}},
    )
    await queue.recover_abandoned(lease_seconds=q.LEASE_SECONDS)
    return await queue.claim_next("same-worker")


def test_stale_claim_persists_nothing_after_lease_taken_over():
    async def scenario(db, queue, pid):
        job_a = await queue.claim_next("same-worker")
        job_b = await _steal_lease(db, queue, job_a)
        assert job_b is not None and job_b["leaseToken"] != job_a["leaseToken"]

        worker_a = w.SEORefreshWorker(db, worker_id="same-worker")
        status = await worker_a._process_claimed(job_a)

        assert status == q.STATUS_LEASE_LOST
        product = await db.products.find_one({"_id": pid})
        assert not product.get("seoSourceFingerprint"), "stale claim generated SEO was persisted"
        assert not product.get("seoTitle"), "stale claim wrote seoTitle"
        assert not product.get("seoFreshAt"), "stale claim wrote freshness markers"

        job_now = await db.seo_refresh_jobs.find_one({"_id": job_b["_id"]})
        assert job_now["status"] == q.STATUS_PROCESSING
        assert job_now["leaseToken"] == job_b["leaseToken"]

    asyncio.run(_with_db(scenario))


def test_current_owner_still_persists_after_takeover():
    async def scenario(db, queue, pid):
        job_a = await queue.claim_next("same-worker")
        job_b = await _steal_lease(db, queue, job_a)

        worker_b = w.SEORefreshWorker(db, worker_id="same-worker")
        status = await worker_b._process_claimed(job_b)

        assert status == q.STATUS_COMPLETED
        product = await db.products.find_one({"_id": pid})
        assert product.get("seoSourceFingerprint"), "current owner must persist SEO"
        assert product.get("seoTitle")

    asyncio.run(_with_db(scenario))
