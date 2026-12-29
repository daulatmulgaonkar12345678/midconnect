"""
POST /import/process (products) — integration test against the disposable MongoDB.

Drives the REAL export_import_router.process_import handler through an ASGI
transport on the test's own event loop. Only the auth verifier and the
Firebase-backed user lookup are injected; products/sellerListings/seo_refresh_jobs
are real collections on the disposable DB.

Verifies:
  - inserted product is seoValidationStatus=PENDING and seoManuallyEdited=False;
  - SEO enqueue happens after the product is persisted (job exists afterwards);
  - a queue failure leaves the product and eligible listing publicly visible;
  - a successful enqueue does not approve the product.
"""
import asyncio
import io
import os
import sys
import uuid

import pytest
from bson import ObjectId
from fastapi import FastAPI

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

ROUTE = "/import/process"


def _run(coro):
    return asyncio.run(coro)


async def _fresh_db(name_suffix):
    from motor.motor_asyncio import AsyncIOMotorClient
    iso = "midconnect_phase1_test_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
    return client, client[iso], iso


class _FailingJobsDB:
    """Wraps the real database; only the SEO queue collection raises on write."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        if name == "seo_refresh_jobs":
            class _Boom:
                def __getattr__(self_inner, attr):
                    async def _fail(*a, **k):
                        raise RuntimeError("simulated queue outage")
                    return _fail
            return _Boom()
        return getattr(self._real, name)

    def __getitem__(self, name):
        return self._real[name] if name != "seo_refresh_jobs" else self.seo_refresh_jobs


def _build_app(db, seller_user_id):
    from routers.export_import_router import init_export_import_router

    async def verify(token):
        return {"uid": f"uid-{seller_user_id}"}

    app = FastAPI()
    app.include_router(init_export_import_router(db, verify))
    return app


async def _seed_seller(db, seller_id):
    await db.users.insert_one({
        "_id": seller_id,
        "firebaseUid": f"uid-{seller_id}",
        "roles": ["seller"],
        "isSeller": True,
        "accountType": "seller",
        "status": "active",
        "accountStatus": "active",
        "isActive": True,
        "deletedAt": None,
        "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
    })


def _csv_bytes(product_name):
    return (
        "Product Name,HSN Code,Category,Unit,Description,Selling Price,Purchase Price,Stock Quantity,Low Stock Alert\n"
        f"{product_name},8504,Motors,piece,Imported motor description,250,200,5,2\n"
    ).encode("utf-8")


async def _post_import(app, seller_id, product_name):
    import httpx
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            ROUTE,
            headers={"Authorization": "Bearer test-token"},
            files={"file": ("products.csv", io.BytesIO(_csv_bytes(product_name)), "text/csv")},
            data={"data_type": "products"},
        )


def test_import_inserts_pending_unedited_product_and_enqueues_after_persist():
    async def scenario():
        client, db, iso = await _fresh_db("ok")
        try:
            seller_id = ObjectId()
            await _seed_seller(db, seller_id)
            name = "Import Motor " + uuid.uuid4().hex[:6]
            resp = await _post_import(_build_app(db, seller_id), seller_id, name)
            assert resp.status_code == 200, resp.text
            assert resp.json().get("imported") == 1, resp.text

            product = await db.products.find_one({"name": name, "sellerId": seller_id})
            assert product is not None, "product was not persisted"
            assert product["seoValidationStatus"] == "PENDING"
            assert product["seoManuallyEdited"] is False

            job = await db.seo_refresh_jobs.find_one({"entityId": str(product["_id"])})
            assert job is not None, "SEO refresh job was not enqueued"
            # Successful enqueue must NOT approve the product.
            assert (await db.products.find_one({"_id": product["_id"]}))["seoValidationStatus"] == "PENDING"
        finally:
            await client.drop_database(iso)
            client.close()
    _run(scenario())


def test_queue_failure_preserves_public_product_visibility():
    async def scenario():
        from services.publication_eligibility import (
            product_is_publicly_visible,
            listing_is_publishable,
        )
        client, db, iso = await _fresh_db("qf")
        try:
            seller_id = ObjectId()
            await _seed_seller(db, seller_id)
            name = "Queue Fail Motor " + uuid.uuid4().hex[:6]
            app = _build_app(_FailingJobsDB(db), seller_id)
            resp = await _post_import(app, seller_id, name)
            assert resp.status_code == 200, resp.text

            product = await db.products.find_one({"name": name, "sellerId": seller_id})
            assert product is not None, "product must persist even when the queue fails"
            assert product["seoValidationStatus"] == "PENDING"
            assert product["seoManuallyEdited"] is False
            assert product_is_publicly_visible(product) is True

            listing = await db.sellerListings.find_one({
                "productId": product["_id"],
                "sellerId": seller_id,
            })
            assert listing is not None, "listing must persist despite SEO queue failure"
            assert listing["status"] == "active"
            assert listing["isActive"] is True

            seller = await db.users.find_one({"_id": seller_id})
            assert listing_is_publishable(listing, seller) is True
            assert await db.seo_refresh_jobs.count_documents({}) == 0
        finally:
            await client.drop_database(iso)
            client.close()
    _run(scenario())
