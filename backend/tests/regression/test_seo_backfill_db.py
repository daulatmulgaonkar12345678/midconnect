"""
Existing-product SEO backfill (disposable MongoDB only, 127.0.0.1:27117).

Dry-run is strictly read-only and counts every product. Execution enqueues in
bounded, resumable batches without skipping products, and never changes
publication state or manual SEO. Drives the production seo_backfill functions.
"""
import asyncio
import os
import sys
import uuid

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _run(coro):
    return asyncio.run(coro)


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
    db = client[iso_name]
    try:
        return await fn(db)
    finally:
        try:
            await client.drop_database(iso_name)
        finally:
            client.close()


async def _seed_mixed(db):
    """Five products covering the SEO states, with one eligible and one ineligible listing."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    ids = {k: ObjectId() for k in ("approved", "pending", "rejected", "nostatus", "manual")}
    await db.products.insert_many([
        {"_id": ids["approved"], "name": "A", "slug": "a-supplier-india", "isActive": True,
         "seoValidationStatus": "APPROVED", "seoContent": "x", "updatedAt": now, "seoFreshAt": now},
        {"_id": ids["pending"], "name": "P", "slug": "p-supplier-india", "isActive": True,
         "seoValidationStatus": "PENDING", "seoContent": "x", "updatedAt": now, "seoFreshAt": now},
        {"_id": ids["rejected"], "name": "R", "slug": "r-supplier-india", "isActive": True,
         "seoValidationStatus": "REJECTED", "seoContent": "x", "updatedAt": now, "seoFreshAt": now},
        {"_id": ids["nostatus"], "name": "N", "slug": "n-supplier-india", "isActive": True,
         "seoContent": "", "updatedAt": now},
        {"_id": ids["manual"], "name": "M", "slug": "m-supplier-india", "isActive": True,
         "seoValidationStatus": "APPROVED", "seoManuallyEdited": True, "seoContent": "hand written",
         "seoTitle": "Manual Title", "updatedAt": now, "seoFreshAt": now},
    ])
    seller_ok, seller_bad = ObjectId(), ObjectId()
    # Every public seller-visibility condition (services/publication_eligibility
    # .seller_visibility_gates); seller_bad differs only in its GST state.
    public_seller_fields = {
        "roles": ["seller"],
        "sellerStatus": "active",
        "status": "active",
        "accountStatus": "active",
        "isActive": True,
        "deletedAt": None,
        "isBanned": False,
        "isSuspended": False,
    }
    await db.users.insert_many([
        {**public_seller_fields, "_id": seller_ok,
         "gst": {"number": "27ABCDE1234F1Z5", "status": "verified", "verified": True}},
        {**public_seller_fields, "_id": seller_bad,
         "gst": {"number": "27ABCDE1234F1Z5", "status": "pending", "verified": False}},
    ])
    await db.sellerListings.insert_many([
        {"productId": ids["approved"], "sellerId": seller_ok, "status": "active", "isActive": True},
        {"productId": ids["pending"], "sellerId": seller_bad, "status": "active", "isActive": True},
    ])
    return ids


def test_dry_run_counts_every_product_and_writes_nothing():
    async def scenario(db):
        await _seed_mixed(db)
        jobs_before = await db.seo_refresh_jobs.count_documents({})
        products_before = await db.products.find({}).to_list(None)
        from services.seo_backfill import dry_run_report
        report = await dry_run_report(db)
        jobs_after = await db.seo_refresh_jobs.count_documents({})
        products_after = await db.products.find({}).to_list(None)
        return report, jobs_before, jobs_after, products_before, products_after

    report, jb, ja, pb, pa = _run(_with_db(scenario))
    assert report["writes"] == 0 and report["mode"] == "dry-run"
    assert report["totalProducts"] == 5
    assert report["validationStatus"]["APPROVED"] == 2
    assert report["validationStatus"]["PENDING"] == 1
    assert report["validationStatus"]["REJECTED"] == 1
    assert report["validationStatus"]["missingOrUnknown"] == 1
    assert report["withPublishableListing"] == 1
    assert report["productsOnlyIneligibleListings"] == 1
    assert report["approximateRefreshCandidates"] == 3  # total minus APPROVED (approximation)
    assert ja == jb, "dry-run enqueued jobs"
    assert pa == pb, "dry-run changed products"


def test_batches_cover_every_product_without_skipping_and_resume():
    async def scenario(db):
        ids = await _seed_mixed(db)
        seen = []
        ticks = 0
        from services.seo_backfill import execute_batch
        while True:
            report = await execute_batch(db, batch_size=2, max_enqueue=2)
            ticks += 1
            assert ticks < 20
            if report["done"]:
                break
        jobs = await db.seo_refresh_jobs.find({}, {"entityId": 1}).to_list(None)
        seen = {j["entityId"] for j in jobs}
        return ids, seen, ticks

    ids, seen, ticks = _run(_with_db(scenario))
    assert seen == {str(i) for i in ids.values()}, "a product was skipped"
    assert ticks >= 3


def test_execution_preserves_manual_seo_and_publication_state():
    async def scenario(db):
        ids = await _seed_mixed(db)
        before = {d["_id"]: d async for d in db.products.find({})}
        from services.seo_backfill import execute_batch
        while not (await execute_batch(db, batch_size=10, max_enqueue=10))["done"]:
            pass
        after = {d["_id"]: d async for d in db.products.find({})}
        return ids, before, after

    ids, before, after = _run(_with_db(scenario))
    # Backfill only enqueues: no product document is written by execution.
    assert before == after, "backfill execution wrote product documents"
    manual = after[ids["manual"]]
    assert manual["seoManuallyEdited"] is True
    assert manual["seoTitle"] == "Manual Title"
    assert manual["seoContent"] == "hand written"
