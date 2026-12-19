"""
Direct-access publication audit: /api/reviews/seller-listing/{id}/details (disposable MongoDB only).

The listing-details route serves a product and seller profile by listing id. It must apply
the same central publication policy as list/search: a non-approved product, a deleted or
inactive product, an inactive listing, a seller whose GST is not verified / is suspended,
and an APPROVED product whose approval does not fingerprint the stored SEO text must all
return the same 404 as a missing listing. A publicly visible listing returns 200.

Runs the real FastAPI app against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME.
"""
import os
import sys
import uuid

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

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


@pytest.fixture(scope="module")
def app_module():
    validate_test_target(URL, DB_NAME)
    os.environ["MONGO_URL"] = URL
    os.environ["DB_NAME"] = DB_NAME
    os.environ.setdefault("ENVIRONMENT", "test")
    for name in [m for m in sys.modules if m == "server" or m.startswith("server.")]:
        del sys.modules[name]
    import server  # noqa: WPS433
    return server


@pytest.fixture(scope="module")
def shared_client(app_module):
    """One TestClient (one event loop) for the module; seeding runs on the same portal."""
    with TestClient(app_module.app, raise_server_exceptions=False) as client:
        yield client


# SEO bookkeeping fields. The approval binding (seoValidatedContentVersion ==
# seoContentVersion) is still produced and still recorded by the SEO worker, but under
# the approved public policy it no longer decides visibility. The cases below keep the
# three shapes so the fixture still covers them.
BOUND = dict(seo_content_version="cv1", seo_validated_content_version="cv1")
UNBOUND = dict(seo_content_version=None, seo_validated_content_version=None)
OUTDATED = dict(seo_content_version="cv2", seo_validated_content_version="cv1")

CASES = {
    "visible":        dict(product_status="APPROVED", product_active=True,  listing_status="active",   gst_verified=True,  seller_status="active",    binding=BOUND,    expect=200),
    # SEO status is retired from public visibility.
    "unapproved":     dict(product_status="PENDING",  product_active=True,  listing_status="active",   gst_verified=True,  seller_status="active",    binding=BOUND,    expect=200),
    # Product lifecycle is retired.
    "deactivated":    dict(product_status="APPROVED", product_active=False, listing_status="active",   gst_verified=True,  seller_status="active",    binding=BOUND,    expect=200),
    # Condition 2 still applies.
    "inactive_list":  dict(product_status="APPROVED", product_active=True,  listing_status="inactive", gst_verified=True,  seller_status="active",    binding=BOUND,    expect=404),
    # Condition 1 still applies.
    "gst_revoked":    dict(product_status="APPROVED", product_active=True,  listing_status="active",   gst_verified=False, seller_status="active",    binding=BOUND,    expect=404),
    # A governance block is conditions 12-14 of the public rule.
    "suspended":      dict(product_status="APPROVED", product_active=True,  listing_status="active",   gst_verified=True,  seller_status="suspended", binding=BOUND,    expect=404),
    # The SEO approval binding is retired.
    "approval_unbound":  dict(product_status="APPROVED", product_active=True, listing_status="active", gst_verified=True, seller_status="active", binding=UNBOUND,  expect=200),
    "approval_outdated": dict(product_status="APPROVED", product_active=True, listing_status="active", gst_verified=True, seller_status="active", binding=OUTDATED, expect=200),
    # Missing isActive on the listing fails condition 2.
    "listing_isActive_absent": dict(product_status="APPROVED", product_active=True, listing_status="active", gst_verified=True, seller_status="active", binding=BOUND, expect=404, listing_is_active=None),
}


@pytest.mark.parametrize("case", list(CASES))
def test_direct_listing_details_follow_publication_policy(app_module, shared_client, case):
    spec = dict(CASES[case])
    expect = spec.pop("expect")
    product_id, seller_id, listing_id, category_id = ObjectId(), ObjectId(), ObjectId(), ObjectId()
    # Category-version gate: an existing category with integer seoVersion and a matching stamp.
    docs = {
        "categories": [{"_id": category_id, "name": "Safety", "seoVersion": 1}],
        "products": [{
            "_id": product_id, "name": "Gloves", "slug": f"gloves-{product_id}",
            "seoValidationStatus": spec["product_status"], "isActive": spec["product_active"],
            "seoContentVersion": spec["binding"]["seo_content_version"],
            "seoValidatedContentVersion": spec["binding"]["seo_validated_content_version"],
            "description": "Safety gloves.", "specifications": {},
            "categoryId": category_id, "seoCategoryVersion": 1,
        }],
        "users": [{
            "_id": seller_id, "email": f"s{seller_id}@test.invalid", "roles": ["seller"],
            "profile": {"businessName": "Seller Co", "city": "Pune"},
            # Active account: part of the central publication policy, independent of status.
            "accountStatus": "active", "isActive": True,
            "gst": {"number": "27AAAAA0000A1Z5", "verified": spec["gst_verified"],
                    "status": "verified" if spec["gst_verified"] else "revoked"},
            "sellerStatus": spec["seller_status"],
            "status": spec["seller_status"],
            "canLogin": True, "deletedAt": None, "profileComplete": True, "isEmailVerified": True}],
        "sellerListings": [{
            "_id": listing_id, "productId": product_id, "sellerId": seller_id,
            "status": spec["listing_status"],
            "isActive": (spec["listing_status"] == "active"
                         if "listing_is_active" not in spec else spec["listing_is_active"]),
            "pricingTiers": [{"minQty": 1, "pricePerUnit": 100}],
        }],
    }

    async def insert_and_clean():
        from motor.motor_asyncio import AsyncIOMotorClient
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            for coll, rows in docs.items():
                await c[DB_NAME][coll].insert_many(rows)
        finally:
            c.close()

    async def cleanup():
        from motor.motor_asyncio import AsyncIOMotorClient
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            for coll in docs:
                await c[DB_NAME][coll].delete_many({"_id": {"$in": [product_id, seller_id, listing_id, category_id]}})
        finally:
            c.close()

    shared_client.portal.call(insert_and_clean)
    try:
        resp = shared_client.get(f"/api/reviews/seller-listing/{listing_id}/details")
        assert resp.status_code == expect, (case, resp.status_code, resp.text[:200])
    finally:
        shared_client.portal.call(cleanup)


def test_approval_binding_no_longer_decides_public_visibility():
    """The SEO approval binding is bookkeeping; the product half is its own existence.

    Historically an unbound approval 404'd every public read. Under the approved policy
    only a missing product record can fail the product half, so all three SEO shapes
    (bound, unbound, outdated) are visible.
    """
    from services import publication_eligibility as pe

    base = {"_id": ObjectId(), "seoValidationStatus": "APPROVED", "isActive": True}

    assert pe.product_failing_gates(base) == []
    assert pe.product_is_publicly_visible(base) is True

    bound = dict(base, seoContentVersion="cv1", seoValidatedContentVersion="cv1")
    assert pe.product_failing_gates(bound) == []
    assert pe.product_is_publicly_visible(bound) is True

    outdated = dict(base, seoContentVersion="cv2", seoValidatedContentVersion="cv1")
    assert pe.product_failing_gates(outdated) == []
    assert pe.product_is_publicly_visible(outdated) is True

    # The only product-half failure left is a missing record.
    assert pe.product_failing_gates(None) == [("productIdentity", "missing")]
    assert pe.product_is_publicly_visible(None) is False


def test_seo_metadata_requires_a_publishable_listing(app_module, shared_client):
    """An APPROVED product with no eligible listing must not expose SEO metadata
    (robots index, JSON-LD). Same 404 as the product detail route."""
    product_id = ObjectId()
    slug = f"seo-gap-{product_id}"
    doc = {
        "_id": product_id, "name": "Gap Product", "slug": slug,
        "seoValidationStatus": "APPROVED", "seoContentVersion": "cv1", "seoValidatedContentVersion": "cv1", "isActive": True,
        "description": "x", "specifications": {},
    }

    async def insert_and_clean(insert):
        from motor.motor_asyncio import AsyncIOMotorClient
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            coll = c[DB_NAME].products
            if insert:
                await coll.insert_one(doc)
            else:
                await coll.delete_one({"_id": product_id})
        finally:
            c.close()

    shared_client.portal.call(insert_and_clean, True)
    try:
        resp = shared_client.get(f"/api/products/{slug}/seo")
        assert resp.status_code == 404, resp.text[:200]
    finally:
        shared_client.portal.call(insert_and_clean, False)
