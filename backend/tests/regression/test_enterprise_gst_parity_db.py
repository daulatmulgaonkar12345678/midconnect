"""
Enterprise product GST parity — production endpoint against the disposable DB.

Calls the real GET /products/{id}/enterprise handler (not a copy of its pipeline),
so the summary and seller GST aggregation are the code under test.
Disposable MongoDB only (PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME); skips when unset.
"""
import asyncio
import os
import uuid

import pytest
from bson import ObjectId

import sys as _sys
import os as _os
_BACKEND = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "..")
_sys.path.insert(0, _BACKEND)
_sys.path.insert(0, _os.path.join(_BACKEND, "tests"))
from phase1_db_guard import validate_test_target  # noqa: E402
from routers.enterprise_products import create_enterprise_product_router  # noqa: E402
from services.publication_eligibility import seller_gst_is_verified  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _endpoint(db):
    router = create_enterprise_product_router(db)
    for route in router.routes:
        if getattr(route, "path", "") == "/products/{product_id}/enterprise":
            return route.endpoint
    raise AssertionError("enterprise endpoint not found")


async def _seed_and_call(seller_doc):
    from motor.motor_asyncio import AsyncIOMotorClient
    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
    db = client[iso]
    try:
        cat = ObjectId()
        pid = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "c", "seoVersion": 1})
        await db.products.insert_one({"_id": pid, "name": "p", "slug": f"gst-{pid}",
                                      "isActive": True, "categoryId": cat,
                                      "seoValidationStatus": "APPROVED", "seoCategoryVersion": 1})
        sid = ObjectId()
        base = {"_id": sid, "role": "seller", "isActive": True, "accountStatus": "active",
                "profile": {"city": "Pune", "businessName": "Co"}}
        base.update(seller_doc)
        await db.users.insert_one(base)
        await db.sellerListings.insert_one({"_id": ObjectId(), "status": "active", "isActive": True,
                                            "productId": pid, "sellerId": sid,
                                            "pricingTiers": [{"pricePerUnit": 5}]})
        return await _endpoint(db)(product_id=str(pid), page=1, limit=20)
    finally:
        await client.drop_database(iso)
        client.close()


def _call(seller_doc):
    return asyncio.run(_seed_and_call(seller_doc))


# ---- positive: both GST representations make the seller eligible and verified

@pytest.mark.parametrize("gst", [
    {"verified": True, "status": "verified"},
    {"verified": True},
    {"status": "verified"},
], ids=["flag-and-status", "flag-only", "status-only"])
def test_verified_gst_in_either_representation_is_eligible(gst):
    out = _call({"gst": gst})
    assert out["summary"]["sellerCount"] == 1
    assert out["summary"]["verifiedSellerCount"] == 1
    assert out["summary"]["listingCount"] == 1
    assert out["sellers"][0]["gstVerified"] is True


# ---- negative: unverified GST is not eligible in either representation

@pytest.mark.parametrize("gst", [
    {"verified": False, "status": "pending"},
    {"verified": False, "status": "rejected"},
    {"status": "pending"},
    {},
], ids=["flag-false", "rejected", "pending-only", "empty"])
def test_unverified_gst_is_not_eligible(gst):
    out = _call({"gst": gst})
    assert out["summary"]["sellerCount"] == 0
    assert out["summary"]["verifiedSellerCount"] == 0
    assert out["summary"]["listingCount"] == 0
    assert out["sellers"][0]["gstVerified"] is False


# ---- negative: existing restrictions still apply even with verified GST

@pytest.mark.parametrize("extra", [
    {"status": "banned"},
    {"status": "suspended"},
    {"isBanned": True},
    {"isSuspended": True},
    {"sellerStatus": "banned"},
    {"accountStatus": "deleted"},
    {"isActive": False},
], ids=["status-banned", "status-suspended", "isBanned", "isSuspended",
        "sellerStatus-banned", "account-deleted", "seller-inactive"])
def test_restricted_seller_excluded_even_with_verified_gst(extra):
    out = _call({"gst": {"verified": True, "status": "verified"}, **extra})
    assert out["summary"]["sellerCount"] == 0
    assert out["summary"]["listingCount"] == 0


# ---- the Python profile predicate agrees with the aggregation on the same values

@pytest.mark.parametrize("gst,expected", [
    ({"verified": True}, True),
    ({"status": "verified"}, True),
    ({"verified": True, "status": "verified"}, True),
    ({"verified": False, "status": "pending"}, False),
    ({"status": "pending"}, False),
    ({}, False),
    (None, False),
])
def test_shared_gst_predicate_matches_expected(gst, expected):
    assert seller_gst_is_verified({"gst": gst}) is expected
