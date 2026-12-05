"""
SEO event coverage — database-backed regression (disposable MongoDB only).

Drives the REAL seller-wide and listing-level hook helpers against seeded
disposable collections and asserts the durable refresh jobs they produce.

Requires PHASE1_TEST_MONGO_URL and PHASE1_TEST_DB_NAME (guarded). Each test
uses its own fresh collections and removes them afterwards.
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timezone

import pytest

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402
from bson import ObjectId  # noqa: E402
from services import seo_refresh_queue as q  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    # Each test gets its own disposable database, dropped as a whole afterwards.
    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
    db = client[iso_name]
    try:
        await q.SEORefreshQueue(db).ensure_indexes()
        return await fn(db)
    finally:
        try:
            await client.drop_database(iso_name)
        finally:
            client.close()


def _open_product_ids(jobs):
    return sorted(j["entityId"] for j in jobs if j["status"] in q.OPEN_STATUSES)


def test_seller_event_enqueues_exactly_the_sellers_own_products():
    seller = ObjectId()
    other_seller = ObjectId()
    p1, p2, p_other = ObjectId(), ObjectId(), ObjectId()

    async def scenario(db):
        await db.sellerListings.insert_many([
            {"sellerId": seller, "productId": p1},
            {"sellerId": seller, "productId": p2},
            {"sellerId": seller, "productId": p1},  # second listing, same product
            {"sellerId": other_seller, "productId": p_other},
        ])
        n = await q.enqueue_for_seller(db, seller, "gst_verified")
        jobs = await db.seo_refresh_jobs.find({}).to_list(None)
        return n, jobs

    n, jobs = asyncio.run(_with_db(scenario))
    assert n == 2  # distinct products of this seller only
    assert _open_product_ids(jobs) == sorted([str(p1), str(p2)])
    assert str(p_other) not in [j["entityId"] for j in jobs]


def test_seller_event_with_no_listings_enqueues_nothing():
    async def scenario(db):
        n = await q.enqueue_for_seller(db, ObjectId(), "seller_suspended")
        return n, await db.seo_refresh_jobs.count_documents({})

    n, count = asyncio.run(_with_db(scenario))
    assert n == 0
    assert count == 0


def test_repeated_seller_events_do_not_duplicate_jobs():
    seller = ObjectId()
    product = ObjectId()

    async def scenario(db):
        await db.sellerListings.insert_one({"sellerId": seller, "productId": product})
        await q.enqueue_for_seller(db, seller, "gst_verified")
        await q.enqueue_for_seller(db, seller, "gst_rejected")
        await q.enqueue_for_seller(db, seller, "seller_suspended")
        return await db.seo_refresh_jobs.find({}).to_list(None)

    jobs = asyncio.run(_with_db(scenario))
    assert len(jobs) == 1  # dedupe key coalesces into one open job
    assert jobs[0]["entityId"] == str(product)
    assert jobs[0]["sourceVersion"] >= 3


def test_listing_event_enqueues_only_its_product():
    listing, product, other_product = ObjectId(), ObjectId(), ObjectId()

    async def scenario(db):
        await db.sellerListings.insert_many([
            {"_id": listing, "sellerId": ObjectId(), "productId": product},
            {"sellerId": ObjectId(), "productId": other_product},
        ])
        await q.enqueue_for_listing(db, listing, "listing_stock_changed")
        return await db.seo_refresh_jobs.find({}).to_list(None)

    jobs = asyncio.run(_with_db(scenario))
    assert _open_product_ids(jobs) == [str(product)]


def test_listing_event_for_missing_listing_is_silent():
    async def scenario(db):
        await q.enqueue_for_listing(db, ObjectId(), "listing_stock_changed")
        return await db.seo_refresh_jobs.count_documents({})

    assert asyncio.run(_with_db(scenario)) == 0


def test_hook_failure_never_breaks_the_marketplace_write():
    """A queue failure must be logged and swallowed, not raised into the caller."""
    class _Boom:
        def __getattr__(self, name):
            raise RuntimeError("simulated database outage")

    async def scenario():
        # Neither helper may raise even when every database call fails.
        await q.enqueue_for_listing(_Boom(), ObjectId(), "listing_stock_changed")
        n = await q.enqueue_for_seller(_Boom(), ObjectId(), "gst_verified")
        return n

    assert asyncio.run(scenario()) == 0


def test_listing_event_enqueues_the_listings_product_and_dedupes():
    """Stock/price writers call enqueue_for_listing with the listing _id. It must map to
    the listing's productId and dedupe repeated events on the same product."""
    seller = ObjectId()
    product = ObjectId()
    listing = ObjectId()

    async def scenario(db):
        await db.sellerListings.insert_one({"_id": listing, "sellerId": seller, "productId": product})
        await q.enqueue_for_listing(db, listing, "invoice_stock_deducted")
        await q.enqueue_for_listing(db, listing, "invoice_stock_deducted")
        await q.enqueue_for_listing(db, listing, "composite_stock_changed")
        return await db.seo_refresh_jobs.find({}).to_list(None)

    jobs = asyncio.run(_with_db(scenario))
    assert _open_product_ids(jobs) == [str(product)]


def test_listing_event_for_missing_listing_is_non_raising():
    async def scenario(db):
        await q.enqueue_for_listing(db, ObjectId(), "composite_listing_deleted")
        return await db.seo_refresh_jobs.find({}).to_list(None)

    assert asyncio.run(_with_db(scenario)) == []
