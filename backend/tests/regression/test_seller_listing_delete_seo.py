"""
Seller listing delete/archive — SEO refresh ordering (disposable MongoDB only).

Drives the REAL ``DELETE /seller/listings/{id}`` route handler built by
``create_seller_router`` against seeded disposable collections, and asserts the
durable ``seo_refresh_jobs`` produced. Requires PHASE1_TEST_MONGO_URL and
PHASE1_TEST_DB_NAME (guarded); each test drops its own collections afterwards.
"""
import asyncio
import os
import sys
import uuid

import pytest

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402
from bson import ObjectId  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from services import seo_refresh_queue as q  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)

async def _with_db(fn, db_wrapper=None):
    """Run ``fn`` against a fresh, uniquely named database that is dropped afterwards.

    Never touches the shared DB_NAME database or its collections/indexes.
    """
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = None
    try:
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso_name]
        await q.SEORefreshQueue(db).ensure_indexes()
        return await fn(db if db_wrapper is None else db_wrapper(db))
    finally:
        try:
            if client is not None:
                await client.drop_database(iso_name)
        finally:
            if client is not None:
                client.close()


def _route_handler(db):
    """Return the real DELETE /seller/listings/{listing_id} endpoint from the router."""
    from seller_products import create_seller_router

    async def _auth(*_a, **_k):  # never called: the handler receives `seller` directly
        raise AssertionError("auth dependency must not run in this test")

    router = create_seller_router(db, _auth, _auth)
    for route in router.routes:
        if getattr(route, "path", "") == "/seller/listings/{listing_id}" and "DELETE" in route.methods:
            return route.endpoint
    raise AssertionError("DELETE /seller/listings/{listing_id} route not found")


def _open_jobs_for(jobs, product_id):
    return [
        j for j in jobs
        if j["entityId"] == str(product_id) and j["status"] in q.OPEN_STATUSES
    ]


class _FailingDeleteCollection:
    """Proxy for sellerListings whose delete_one reports zero rows deleted."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def delete_one(self, *_a, **_k):
        class _Result:
            deleted_count = 0

        return _Result()


class _FailingUpdateCollection:
    """Proxy for sellerListings whose update_one reports zero documents modified."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def update_one(self, *_a, **_k):
        class _Result:
            matched_count = 0
            modified_count = 0

        return _Result()


class _DbWith:
    """Wraps the real db, substituting one sellerListings collection proxy."""

    def __init__(self, real, listings):
        self._real = real
        self.sellerListings = listings

    def __getattr__(self, name):
        return getattr(self._real, name)

    def __getitem__(self, name):
        # The queue addresses collections by subscript (db["seo_refresh_jobs"]).
        return self._real[name] if name != "sellerListings" else self.sellerListings


def _seller_doc(seller_oid):
    return {"_id": seller_oid, "roles": ["seller"]}


# ----------------------------------------------------------------- hard delete

def test_successful_hard_delete_queues_exactly_one_product_refresh():
    seller, listing, product = ObjectId(), ObjectId(), ObjectId()

    async def scenario(db):
        await db.sellerListings.insert_one({"_id": listing, "sellerId": seller, "productId": product})
        result = await _route_handler(db)(
            listing_id=str(listing), seller=_seller_doc(seller), hardDelete=True
        )
        remaining = await db.sellerListings.count_documents({"_id": listing})
        jobs = await db.seo_refresh_jobs.find({}).to_list(None)
        return result, remaining, jobs

    result, remaining, jobs = asyncio.run(_with_db(scenario))
    assert result == {"message": "Listing permanently deleted"}
    assert remaining == 0
    assert len(_open_jobs_for(jobs, product)) == 1
    assert _open_jobs_for(jobs, product)[0]["eventType"] == "listing_removed"
    assert len(jobs) == 1


def test_failed_hard_delete_queues_nothing():
    """A hard delete that removed no document is a 404, and queues no SEO refresh."""
    seller, listing, product = ObjectId(), ObjectId(), ObjectId()

    async def scenario(db):
        await db.sellerListings.insert_one({"_id": listing, "sellerId": seller, "productId": product})
        wrapped = _DbWith(db, _FailingDeleteCollection(db.sellerListings))
        with pytest.raises(HTTPException) as exc:
            await _route_handler(wrapped)(
                listing_id=str(listing), seller=_seller_doc(seller), hardDelete=True
            )
        return exc.value, await db.seo_refresh_jobs.count_documents({})

    error, job_count = asyncio.run(_with_db(scenario))
    assert error.status_code == 404
    assert error.detail == "Listing not found"
    assert job_count == 0


def test_hard_delete_of_another_sellers_listing_is_404_and_queues_nothing():
    owner, intruder, listing, product = ObjectId(), ObjectId(), ObjectId(), ObjectId()

    async def scenario(db):
        await db.sellerListings.insert_one({"_id": listing, "sellerId": owner, "productId": product})
        with pytest.raises(HTTPException) as exc:
            await _route_handler(db)(
                listing_id=str(listing), seller=_seller_doc(intruder), hardDelete=True
            )
        still_there = await db.sellerListings.count_documents({"_id": listing, "sellerId": owner})
        return exc.value.status_code, still_there, await db.seo_refresh_jobs.count_documents({})

    status, still_there, job_count = asyncio.run(_with_db(scenario))
    assert status == 404
    assert still_there == 1
    assert job_count == 0


# -------------------------------------------------------------------- archive

def test_successful_archive_queues_exactly_one_product_refresh_and_syncs_fields():
    seller, listing, product = ObjectId(), ObjectId(), ObjectId()

    async def scenario(db):
        await db.sellerListings.insert_one({
            "_id": listing, "sellerId": seller, "productId": product,
            "status": "active", "is_active": True, "isActive": True,
        })
        result = await _route_handler(db)(
            listing_id=str(listing), seller=_seller_doc(seller), hardDelete=False
        )
        doc = await db.sellerListings.find_one({"_id": listing})
        jobs = await db.seo_refresh_jobs.find({}).to_list(None)
        return result, doc, jobs

    result, doc, jobs = asyncio.run(_with_db(scenario))
    assert result == {"message": "Listing archived", "status": "archived"}
    assert doc["status"] == "archived"
    assert doc["is_active"] is False
    assert doc["isActive"] is False
    assert len(_open_jobs_for(jobs, product)) == 1
    assert len(jobs) == 1


def test_failed_archive_queues_nothing():
    """An archive that matched no document is a 404, and queues no SEO refresh."""
    seller, listing, product = ObjectId(), ObjectId(), ObjectId()

    async def scenario(db):
        await db.sellerListings.insert_one({"_id": listing, "sellerId": seller, "productId": product})
        wrapped = _DbWith(db, _FailingUpdateCollection(db.sellerListings))
        with pytest.raises(HTTPException) as exc:
            await _route_handler(wrapped)(
                listing_id=str(listing), seller=_seller_doc(seller), hardDelete=False
            )
        return exc.value, await db.seo_refresh_jobs.count_documents({})

    error, job_count = asyncio.run(_with_db(scenario))
    assert error.status_code == 404
    assert error.detail == "Listing not found"
    assert job_count == 0


def test_archive_of_another_sellers_listing_is_404_and_leaves_it_untouched():
    owner, intruder, listing, product = ObjectId(), ObjectId(), ObjectId(), ObjectId()

    async def scenario(db):
        await db.sellerListings.insert_one({
            "_id": listing, "sellerId": owner, "productId": product,
            "status": "active", "is_active": True, "isActive": True,
        })
        with pytest.raises(HTTPException) as exc:
            await _route_handler(db)(
                listing_id=str(listing), seller=_seller_doc(intruder), hardDelete=False
            )
        doc = await db.sellerListings.find_one({"_id": listing})
        return exc.value.status_code, doc["status"], await db.seo_refresh_jobs.count_documents({})

    status, doc_status, job_count = asyncio.run(_with_db(scenario))
    assert status == 404
    assert doc_status == "active"
    assert job_count == 0


def test_ownership_filter_is_applied_at_the_write_not_only_the_lookup():
    """If the lookup passes but the write is stale-owned, the write must still match nothing."""
    owner, other, listing, product = ObjectId(), ObjectId(), ObjectId(), ObjectId()

    async def scenario(db):
        await db.sellerListings.insert_one({"_id": listing, "sellerId": owner, "productId": product})
        seen = {}

        class _Spy(_FailingDeleteCollection):
            async def delete_one(self, flt, *a, **k):
                seen["filter"] = flt
                return await super().delete_one(flt, *a, **k)

        # The write removes nothing, so the handler must fail closed with a 404.
        with pytest.raises(HTTPException) as exc:
            await _route_handler(_DbWith(db, _Spy(db.sellerListings)))(
                listing_id=str(listing), seller=_seller_doc(owner), hardDelete=True
            )
        return seen.get("filter"), exc.value.status_code, (
            await db.seo_refresh_jobs.count_documents({})
        )

    flt, status, job_count = asyncio.run(_with_db(scenario))
    assert status == 404
    assert flt == {"_id": listing, "sellerId": owner}
    assert job_count == 0


# ------------------------------------------------------- queue failure isolation

def test_queue_failure_does_not_break_a_successful_hard_delete(monkeypatch):
    seller, listing, product = ObjectId(), ObjectId(), ObjectId()

    async def boom(self, *a, **k):
        raise RuntimeError("simulated queue outage")

    monkeypatch.setattr(q.SEORefreshQueue, "enqueue", boom)

    async def scenario(db):
        await db.sellerListings.insert_one({"_id": listing, "sellerId": seller, "productId": product})
        result = await _route_handler(db)(
            listing_id=str(listing), seller=_seller_doc(seller), hardDelete=True
        )
        return result, await db.sellerListings.count_documents({"_id": listing})

    result, remaining = asyncio.run(_with_db(scenario))
    assert result == {"message": "Listing permanently deleted"}
    assert remaining == 0


def test_queue_failure_does_not_break_a_successful_archive(monkeypatch):
    seller, listing, product = ObjectId(), ObjectId(), ObjectId()

    async def boom(self, *a, **k):
        raise RuntimeError("simulated queue outage")

    monkeypatch.setattr(q.SEORefreshQueue, "enqueue", boom)

    async def scenario(db):
        await db.sellerListings.insert_one({
            "_id": listing, "sellerId": seller, "productId": product,
            "status": "active", "is_active": True, "isActive": True,
        })
        result = await _route_handler(db)(
            listing_id=str(listing), seller=_seller_doc(seller), hardDelete=False
        )
        return result, await db.sellerListings.find_one({"_id": listing})

    result, doc = asyncio.run(_with_db(scenario))
    assert result == {"message": "Listing archived", "status": "archived"}
    assert doc["status"] == "archived"


# ------------------------------------------------------------ helper unit-ish

def test_enqueue_for_product_skips_none_and_never_raises():
    async def scenario(db):
        await q.enqueue_for_product(db, None, "listing_removed")
        await q.enqueue_for_product(db, ObjectId(), "listing_removed")
        return await db.seo_refresh_jobs.count_documents({})

    assert asyncio.run(_with_db(scenario)) == 1


def test_enqueue_for_product_swallows_queue_errors():
    class _Boom:
        def __getattr__(self, name):
            raise RuntimeError("simulated database outage")

    async def scenario():
        await q.enqueue_for_product(_Boom(), ObjectId(), "listing_removed")
        return "ok"

    assert asyncio.run(scenario()) == "ok"
