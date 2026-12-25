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
from fastapi import HTTPException  # noqa: E402
from routers.enterprise_products import create_enterprise_product_router  # noqa: E402
from services.publication_eligibility import seller_gst_is_verified  # noqa: E402

# The nine public seller conditions, as the policy requires them. The fixture used to
# write ``role: "seller"`` (singular, not a policy field), no roles key, no GST number or
# status and no deletion signal, so ``publishable_seller_match`` rejected every seller and
# the endpoint answered 404 "Product not found" at routers/enterprise_products.py:205 -
# the seller-eligibility filter, NOT the slug resolver or the product lookup. The seller
# below is fully eligible; each test then overrides only the field it is about.
ELIGIBLE_SELLER = {
    "roles": ["seller"],
    "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
    "status": "active",
    "accountStatus": "active",
    "isActive": True,
    "deletedAt": None,
}

# Overrides that break `gst` outright, used where a test is about GST eligibility.
UNVERIFIED_GST = {"gst": {"number": "27AAAAA0000A1Z5", "status": "pending", "verified": False}}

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
        base = {"_id": sid, "profile": {"city": "Pune", "businessName": "Co"},
                **{k: (dict(v) if isinstance(v, dict) else v) for k, v in ELIGIBLE_SELLER.items()}}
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


# ---- positive: a canonical verified GST block makes the seller eligible and verified

@pytest.mark.parametrize("gst", [
    {"number": "27AAAAA0000A1Z5", "verified": True, "status": "verified"},
], ids=["canonical-verified"])
def test_verified_gst_in_either_representation_is_eligible(gst):
    """The endpoint reports a verified GST seller.

    Only the canonical block is asserted here. A partial block such as
    ``{"verified": True}`` (no number, no status) is NOT publicly eligible - condition
    3 needs a non-empty ``gst.number`` - so it belongs to the ineligible cases below,
    where ``test_shared_gst_predicate_matches_expected`` records the narrower answer of
    the shared GST helper. This test used to include both partial shapes as positive,
    which a full policy evaluation correctly refuses.
    """
    out = _call({"gst": gst})
    assert out["summary"]["sellerCount"] == 1
    assert out["summary"]["verifiedSellerCount"] == 1
    assert out["summary"]["listingCount"] == 1
    assert out["sellers"][0]["gstVerified"] is True


# ---- negative: unverified GST is not eligible in either representation

@pytest.mark.parametrize("gst", [
    {"number": "27AAAAA0000A1Z5", "verified": False, "status": "pending"},
    {"number": "27AAAAA0000A1Z5", "verified": False, "status": "rejected"},
    {"number": "27AAAAA0000A1Z5", "status": "pending"},
    {},                                                     # no GST block at all
    {"number": "27AAAAA0000A1Z5", "status": "verified"},     # verified flag missing
    {"verified": True, "status": "verified"},                # number missing
    {"number": "", "verified": True, "status": "verified"},  # number empty
    {"number": "27AAAAA0000A1Z5", "verified": True},         # gst.status missing
    {"number": "27AAAAA0000A1Z5", "verified": True, "status": "pending"},
], ids=["flag-false", "rejected", "pending-only", "empty", "verified-flag-missing",
        "number-missing", "number-empty", "gst-status-missing", "gst-status-pending"])
def test_unverified_gst_is_not_eligible(gst):
    """A product whose only seller fails a public GST condition is not public at all.

    The rejection surfaces as 404 at the central listing filter, before any summary is
    computed - the endpoint does not serve a product that no eligible seller publishes.
    """
    with pytest.raises(HTTPException) as caught:
        _call({"gst": gst})
    assert caught.value.status_code == 404, caught.value.detail
    assert caught.value.detail == "Product not found"


# ---- negative: existing restrictions still apply even with verified GST

@pytest.mark.parametrize("extra", [
    {"status": "banned"},
    {"status": "suspended"},
    {"isBanned": True},
    {"isSuspended": True},
    {"accountStatus": "deleted"},
    {"isActive": False},
], ids=["status-banned", "status-suspended", "isBanned", "isSuspended",
        "account-deleted", "seller-inactive"])
def test_restricted_seller_excluded_even_with_verified_gst(extra):
    """Governance and account restrictions hide the product even with verified GST."""
    with pytest.raises(HTTPException) as caught:
        _call(extra)
    assert caught.value.status_code == 404, caught.value.detail


def test_seller_status_approval_does_not_restrict_the_public_endpoint():
    """``sellerStatus`` is authorization, not visibility: the product stays public.

    A pending, unapproved seller with all nine public conditions satisfied is served,
    which is the separation this endpoint must keep.
    """
    for value in ("pending", "rejected", "suspended", "banned", "verified", None):
        out = _call({"sellerStatus": value} if value is not None else {"sellerStatus": None})
        assert out["summary"]["sellerCount"] == 1, value
        assert out["sellers"][0]["gstVerified"] is True, value


def test_one_eligible_seller_is_enough_on_the_public_endpoint():
    """H: one genuinely eligible seller keeps the product public.

    A second, ineligible seller on the same product contributes nothing: no count, no
    price, no seller row. The eligible seller alone decides the response.
    """
    async def seed_and_call():
        from motor.motor_asyncio import AsyncIOMotorClient
        iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, iso)
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        db = client[iso]
        try:
            cat, pid = ObjectId(), ObjectId()
            await db.categories.insert_one({"_id": cat, "name": "c", "seoVersion": 1})
            await db.products.insert_one({"_id": pid, "name": "p", "slug": f"mix-{pid}",
                                          "isActive": True, "categoryId": cat,
                                          "seoValidationStatus": "APPROVED",
                                          "seoCategoryVersion": 1})
            good, bad = ObjectId(), ObjectId()
            await db.users.insert_one({"_id": good, **ELIGIBLE_SELLER,
                                       "profile": {"city": "Pune"}})
            await db.users.insert_one({"_id": bad, **{**ELIGIBLE_SELLER, **UNVERIFIED_GST},
                                       "profile": {"city": "Pune"}})
            for sid, price in ((bad, 1), (good, 40)):
                await db.sellerListings.insert_one({
                    "_id": ObjectId(), "status": "active", "isActive": True,
                    "productId": pid, "sellerId": sid,
                    "pricingTiers": [{"pricePerUnit": price}],
                })
            return await _endpoint(db)(product_id=str(pid), page=1, limit=20)
        finally:
            await client.drop_database(iso)
            client.close()

    out = asyncio.run(seed_and_call())
    assert out["summary"]["sellerCount"] == 1, "only the eligible seller counts"
    assert out["summary"]["listingCount"] == 1, "the ineligible listing is not counted"
    assert out["summary"]["minPrice"] == 40, "the ineligible seller's price must not apply"
    assert len(out["sellers"]) == 1, out["sellers"]


# ---- the Python profile predicate agrees with the aggregation on the same values

@pytest.mark.parametrize("gst,expected", [
    # seller_gst_is_verified is the single GST CONDITION (``gst.verified is True``), not
    # the nine-condition rule: it answers only "is the verified flag set?". A partial block
    # can satisfy it while the seller still fails conditions 3/4 - which is why the two
    # partial shapes above ([-flag-only], [-status-only]) moved to the ineligible cases.
    ({"verified": True}, True),
    ({"verified": True, "number": "27AAAAA0000A1Z5", "status": "verified"}, True),
    ({"status": "verified"}, False),          # legacy status word never authorizes alone
    ({"verified": False, "status": "pending"}, False),
    ({"status": "pending"}, False),
    ({"verified": "true"}, False),            # a string is not the Boolean
    ({}, False),
    (None, False),
])
def test_shared_gst_predicate_matches_expected(gst, expected):
    assert seller_gst_is_verified({"gst": gst}) is expected
