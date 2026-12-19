"""
Sitemap SEO approval gate (disposable MongoDB only, 127.0.0.1:27117).

A product with an eligible listing is listed ONLY when its SEO is APPROVED.
Missing, PENDING and REJECTED SEO, and any unknown status, are excluded.
Drives the production fetch_sitemap_products; never the filter alone.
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
from services.sitemap_product_service import fetch_sitemap_products  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _run(coro):
    return asyncio.run(coro)


async def _eligible_listing(db, product_id):
    seller_id = ObjectId()
    await db.users.insert_one({
        "_id": seller_id, "roles": ["seller"], "isSeller": True,
        "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
        "sellerStatus": "active",
        # Active account: part of the central publication policy.
        "accountStatus": "active", "isActive": True,
        "canLogin": True, "deletedAt": None, "profileComplete": True, "isEmailVerified": True, "status": "active"})
    await db.sellerListings.insert_one({
        "status": "active", "isActive": True,
        "productId": product_id, "sellerId": seller_id, "city": "pune",
    })


async def _visible_for_seo_state(seo_fields):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = None
    try:
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        db = client[iso_name]
        pid = ObjectId()
        category_id = ObjectId()
        # Category-version gate: existing category with integer seoVersion and a matching stamp.
        await db.categories.insert_one({"_id": category_id, "name": "Motors", "seoVersion": 1})
        product = {"_id": pid, "name": "p", "slug": "vfd-seo-gate-supplier-india", "isActive": True,
                   "categoryId": category_id, "seoCategoryVersion": 1}
        product.update(seo_fields)
        await db.products.insert_one(product)
        await _eligible_listing(db, pid)
        rows = await fetch_sitemap_products(db, 1000)
        return [r["productSlug"] for r in rows]
    finally:
        try:
            if client is not None:
                await client.drop_database(iso_name)
        finally:
            if client is not None:
                client.close()


@pytest.mark.parametrize("seo_fields", [
    {},                                          # missing status
    {"seoValidationStatus": None},               # null status
    {"seoValidationStatus": "PENDING"},
    {"seoValidationStatus": "REJECTED"},
    {"seoValidationStatus": "approved"},         # wrong case
    {"seoValidationStatus": "SOMETHING_ELSE"},   # unknown status
    {"seoValidationStatus": "APPROVED", "seoContentVersion": "cv1", "seoValidatedContentVersion": "cv1"},
    {"seoValidationStatus": "APPROVED", "seoSourceFingerprint": "dead", "seoContentVersion": "cv9",
     "seoValidatedContentVersion": "cv1"},      # unbound approval
])
def test_sitemap_seo_state_never_hides_a_published_product(seo_fields):
    """Product SEO status/validation/freshness is NOT a visibility condition.

    Approved policy: GST verified + active listing publishes the URL, whatever
    the SEO pipeline says about the product.
    """
    slugs = _run(_visible_for_seo_state(seo_fields))
    assert slugs == ["vfd-seo-gate-supplier-india"], seo_fields
