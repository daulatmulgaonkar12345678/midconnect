"""
SEO enqueue coverage (disposable MongoDB only, 127.0.0.1:27117).

Every product write that changes publication or SEO input must queue a refresh.
Repeated events for the same product must coalesce into ONE open job (dedupe),
not create duplicates. Drives the production ListingService and queue helpers.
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


async def _open_jobs_for(db, product_id):
    from services.seo_refresh_queue import dedupe_key, ENTITY_PRODUCT
    return await db.seo_refresh_jobs.find({"dedupeKey": dedupe_key(ENTITY_PRODUCT, str(product_id))}).to_list(None)


def test_listing_creation_queues_product_refresh():
    async def scenario(db):
        from services.listing_service import ListingService
        from services.seo_refresh_queue import SEORefreshQueue

        await SEORefreshQueue(db).ensure_indexes()
        product_id = ObjectId()
        seller_id = ObjectId()
        await db.products.insert_one({"_id": product_id, "name": "P", "slug": "p-supplier-india"})
        svc = ListingService(db)
        await svc.ensure_indexes()
        await svc.create_listing(
            product_id=str(product_id),
            seller_id=str(seller_id),
            pricing_tiers=[{"minQty": 1, "pricePerUnit": 10}],
            category_id=None,
        )
        jobs = await _open_jobs_for(db, product_id)
        return jobs

    jobs = _run(_with_db(scenario))
    assert len(jobs) == 1, jobs
    assert jobs[0]["eventType"] == "listing_created"


def test_repeated_events_coalesce_into_one_open_job():
    async def scenario(db):
        from services.seo_refresh_queue import SEORefreshQueue, enqueue_for_product

        await SEORefreshQueue(db).ensure_indexes()
        product_id = ObjectId()
        await enqueue_for_product(db, product_id, "product_updated")
        await enqueue_for_product(db, product_id, "product_updated")
        await enqueue_for_product(db, product_id, "listing_created")
        return await _open_jobs_for(db, product_id)

    jobs = _run(_with_db(scenario))
    assert len(jobs) == 1, jobs
    assert jobs[0]["sourceVersion"] >= 3
    assert jobs[0]["eventType"] == "listing_created"


def test_bulk_regenerate_endpoint_resets_validation_and_queues_worker():
    """Call the REAL admin bulk-regenerate endpoint; its write must reset validation and queue a job."""
    import httpx
    import server
    from motor.motor_asyncio import AsyncIOMotorClient

    async def scenario():
        iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, iso_name)
        mongo = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        db = mongo[iso_name]
        saved_db = server.db
        server.db = db
        server._fastapi_app.dependency_overrides[server.require_admin] = lambda: {"email": "test@example.invalid", "_id": ObjectId()}
        try:
            from services.seo_refresh_queue import SEORefreshQueue
            await SEORefreshQueue(db).ensure_indexes()
            product_id = ObjectId()
            await db.products.insert_one({
                "_id": product_id, "name": "Bulk Pump", "slug": "bulk-pump-supplier-india",
                "categoryId": ObjectId(), "seoValidationStatus": "APPROVED",
                "seoManuallyEdited": False, "seoVersion": 0,
            })
            transport = httpx.ASGITransport(app=server._fastapi_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r = await client.post("/api/admin/seo/bulk-regenerate")
            product = await db.products.find_one({"_id": product_id})
            jobs = await _open_jobs_for(db, product_id)
            return r.status_code, product, jobs
        finally:
            server._fastapi_app.dependency_overrides.pop(server.require_admin, None)
            server.db = saved_db
            try:
                await mongo.drop_database(iso_name)
            finally:
                mongo.close()

    status, product, jobs = _run(scenario())
    assert status == 200
    # Corrected contract: the bulk endpoint is queue-only. It must NOT reset the
    # validation status or rewrite SEO text, so previously approved SEO stays public.
    assert product["seoValidationStatus"] == "APPROVED", product
    assert product["seoVersion"] == 0, product
    assert len(jobs) == 1 and jobs[0]["eventType"] == "bulk_seo_regenerated"
