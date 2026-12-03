"""
SEO refresh worker — database-backed regression (disposable MongoDB only).

Requires PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME (guarded). Skips otherwise.
Covers processing from CURRENT source data, idempotent re-runs, permanent
failure for a deleted product, and freshness markers that never regress.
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


async def _with_db(fn):
    """Run ``fn`` against a fresh, uniquely named database dropped afterwards.

    Queue claims, status counts and worker runs see only this test's data.
    """
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = None
    try:
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso_name]
        tag = uuid.uuid4().hex[:10]
        category_id = ObjectId()
        await db.categories.insert_one({"_id": category_id, "name": f"Test Cat {tag}"})
        product_id = ObjectId()
        await db.products.insert_one({
            "_id": product_id,
            "name": f"Weak Product {tag}",
            "categoryId": category_id,
            "slug": None,
            "seoVersion": 0,
        })
        return await fn(db, product_id, category_id)
    finally:
        try:
            if client is not None:
                await client.drop_database(iso_name)
        finally:
            if client is not None:
                client.close()


def _run(coro):
    return asyncio.run(coro)


def test_worker_regenerates_weak_product_from_current_source():
    async def scenario(db, product_id, _cat):
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        await queue.enqueue("product", str(product_id), "product_updated")
        worker = w.SEORefreshWorker(db, worker_id="t-w1")

        outcome = await worker.run_once()
        assert outcome == q.STATUS_COMPLETED
        product = await db.products.find_one({"_id": product_id})
        assert product["seoVersion"] > 0
        assert product.get("seoTitle")
        assert product.get("seoSourceUpdatedAt") is not None
        assert product.get("seoFreshAt") is not None

    _run(_with_db(scenario))


def test_worker_consolidates_latest_source_state():
    async def scenario(db, product_id, _cat):
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        await queue.enqueue("product", str(product_id), "listing_price_changed")
        # The product name changes after the event but before processing.
        await db.products.update_one({"_id": product_id}, {"$set": {"name": "Renamed Latest Pump"}})
        await queue.enqueue("product", str(product_id), "product_updated")
        worker = w.SEORefreshWorker(db, worker_id="t-w2")
        assert await worker.run_once() == q.STATUS_COMPLETED

        product = await db.products.find_one({"_id": product_id})
        assert "Renamed Latest Pump" in product["seoTitle"], "SEO must reflect the latest name"

    _run(_with_db(scenario))


def test_reprocessing_is_idempotent_on_fresh_product():
    async def scenario(db, product_id, _cat):
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        worker = w.SEORefreshWorker(db, worker_id="t-w3")

        await queue.enqueue("product", str(product_id), "product_updated")
        assert await worker.run_once() == q.STATUS_COMPLETED
        first = await db.products.find_one({"_id": product_id})

        await queue.enqueue("product", str(product_id), "product_updated")
        assert await worker.run_once() == q.STATUS_COMPLETED
        second = await db.products.find_one({"_id": product_id})

        # Regeneration is a no-op on an already-fresh product: content is stable.
        assert second["seoTitle"] == first["seoTitle"]
        assert second["seoContent"] == first["seoContent"]
        assert second["seoVersion"] == first["seoVersion"]

    _run(_with_db(scenario))


def test_deleted_product_fails_permanently_without_retry():
    async def scenario(db, product_id, _cat):
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        await queue.enqueue("product", str(ObjectId()), "product_deleted")
        worker = w.SEORefreshWorker(db, worker_id="t-w4")
        assert await worker.run_once() == q.STATUS_FAILED
        counts = await queue.status_counts()
        assert counts[q.STATUS_RETRY] == 0

    _run(_with_db(scenario))


def test_stale_processing_cannot_mark_newer_change_fresh():
    async def scenario(db, product_id, _cat):
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        await queue.enqueue("product", str(product_id), "listing_price_changed")
        claimed = await queue.claim_next("t-w5")
        # A newer change arrives while this worker is processing.
        await queue.enqueue("product", str(product_id), "listing_stock_changed")
        assert await queue.complete(claimed) is False
        stored = await queue.collection.find_one({"_id": claimed["_id"]})
        assert stored["status"] == q.STATUS_PENDING

    _run(_with_db(scenario))
