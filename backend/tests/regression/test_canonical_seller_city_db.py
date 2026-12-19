"""
Canonical seller city: profile.city first, top-level city fallback (regression).

Pure-function tests exercise the real helpers in services/seller_city.py.
The DB tests (disposable MongoDB only, skipped when unset) seed sellers and run the
real CitySEOService aggregations for /products/{slug}/cities and the city page.

Rules under test:
- profile.city is canonical and is never overwritten by the fallback.
- top-level city is used only when profile.city is absent, null or blank.
- values are trimmed and lowercased; no city is invented.
"""
import os
import sys

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from services.seller_city import normalize_city, resolve_seller_city, seller_city_expr  # noqa: E402
from phase1_db_guard import UnsafeTestDatabase, validate_test_target  # noqa: E402


# ---------------------------------------------------------------- pure helpers

@pytest.mark.parametrize("seller, expected", [
    ({"profile": {"city": "Pune"}}, "pune"),                          # profile only
    ({"city": "Pune"}, "pune"),                                       # top-level only
    ({"profile": {"city": "Pune"}, "city": "Mumbai"}, "pune"),        # conflict: profile wins
    ({"profile": {"city": "  Pune  "}, "city": "Mumbai"}, "pune"),    # whitespace + profile wins
    ({"profile": {"city": ""}, "city": "Mumbai"}, "mumbai"),          # blank profile -> fallback
    ({"profile": {"city": "   "}, "city": " Mumbai "}, "mumbai"),     # blank profile, padded fallback
    ({"profile": {"city": None}, "city": "Pune"}, "pune"),            # null profile -> fallback
    ({"profile": {}, "city": "Pune"}, "pune"),                        # absent profile.city -> fallback
    ({"profile": {}}, ""),                                            # missing city -> nothing invented
    ({}, ""),                                                         # no profile, no city
    ({"profile": {"city": 42}, "city": None}, ""),                    # non-string ignored
    (None, ""),                                                       # no seller document
])
def test_resolve_seller_city_precedence(seller, expected):
    assert resolve_seller_city(seller) == expected


def test_normalize_city_trims_and_lowercases():
    assert normalize_city("  PUNE ") == "pune"
    assert normalize_city("") == ""
    assert normalize_city(None) == ""


def test_seller_city_expr_is_profile_first_then_top_level():
    expr = seller_city_expr("$seller")
    # The expression must reference profile.city first, then top-level city.
    text = repr(expr)
    assert text.index("seller.profile.city") < text.index("seller.city")


# ---------------------------------------------------------------- guard tests (no DB)

APPROVED_URL = "mongodb://127.0.0.1:27117/"
APPROVED_DB = "midconnect_phase1_test"


def test_guard_accepts_approved_disposable_target():
    validate_test_target(APPROVED_URL, APPROVED_DB)
    validate_test_target(APPROVED_URL, "midconnect_phase1_test_city01")


@pytest.mark.parametrize("url", [
    "mongodb+srv://user:pw@cluster0.example.mongodb.net/",  # Atlas
    "mongodb://atlas-host.example.com:27117/",              # non-loopback host
    "mongodb://127.0.0.1:27017/",                           # default port
    "mongodb://localhost:27017/",                           # default port, localhost
])
def test_guard_rejects_atlas_and_wrong_port(url):
    with pytest.raises(UnsafeTestDatabase):
        validate_test_target(url, APPROVED_DB)


@pytest.mark.parametrize("db_name", [
    "b2b_marketplace",   # forbidden production name
    "midconnect",        # forbidden production name
    "midconnect_prod",   # not a phase1 test name
    "",                  # empty
])
def test_guard_rejects_non_approved_database_names(db_name):
    with pytest.raises(UnsafeTestDatabase):
        validate_test_target(APPROVED_URL, db_name)


# ---------------------------------------------------------------- DB tests

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

db_only = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _seller(sid, *, profile_city=None, top_city=None, profile=True):
    doc = {
        "_id": sid, "email": f"{sid}@city.invalid", "roles": ["seller"],
        "status": "active", "accountStatus": "active", "sellerStatus": "active",
        "isActive": True,
        "gst": {"number": "27ABCDE1234F1Z5", "verified": True, "status": "verified"},
        "profile": {"businessName": f"Biz {sid}"},
        "canLogin": True, "profileComplete": True, "isEmailVerified": True}
    if profile_city is not None:
        doc["profile"]["city"] = profile_city
    if top_city is not None:
        doc["city"] = top_city
    return doc


@db_only
def test_pune_cities_discovery_and_page_with_top_level_only_seller():
    """Reproduces the Pune /cities bug: a seller whose city is only top-level
    must appear under Pune, not be dropped into 'other'."""
    validate_test_target(URL, DB_NAME)  # refuse non-disposable targets before any client exists
    import asyncio
    from motor.motor_asyncio import AsyncIOMotorClient
    from services.city_seo_service import create_city_seo_service

    product_id, s_profile, s_top, s_none, s_conflict = (ObjectId() for _ in range(5))
    slug = f"city-canon-{str(product_id)[-8:]}"

    sellers = [
        _seller(s_profile, profile_city="Pune"),
        _seller(s_top, top_city="Pune"),                       # legacy top-level only
        _seller(s_none),                                       # no city at all
        _seller(s_conflict, profile_city="Mumbai", top_city="Pune"),  # profile wins -> Mumbai
    ]
    product = {"_id": product_id, "name": "VFD", "slug": slug, "isActive": True,
               "seoValidationStatus": "APPROVED", "seoContentVersion": "cv1", "seoValidatedContentVersion": "cv1", "isDeleted": False, "deletedAt": None,
               "description": "vfd", "specifications": {}}
    listings = [
        {"_id": ObjectId(), "productId": product_id, "sellerId": s["_id"], "status": "active",
         "isActive": True, "pricingTiers": [{"minQty": 1, "pricePerUnit": 100}]}
        for s in sellers
    ]

    async def run():
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        db = c[DB_NAME]
        try:
            await db.users.insert_many(sellers)
            await db.products.insert_one(product)
            await db.sellerListings.insert_many(listings)
            svc = create_city_seo_service(db)
            cities = await svc.get_available_cities_for_product(product_id)
            eligible, count = await svc.check_city_page_eligibility(product_id, "Pune")
            return cities, eligible, count
        finally:
            await db.users.delete_many({"_id": {"$in": [s["_id"] for s in sellers]}})
            await db.products.delete_many({"_id": product_id})
            await db.sellerListings.delete_many({"productId": product_id})
            c.close()

    cities, eligible, count = asyncio.run(run())
    names = {c["slug"]: c["sellerCount"] for c in cities}
    # Pune: profile-Pune seller + top-level-only Pune seller = 2
    assert names.get("pune") == 2, cities
    # Mumbai: the conflicting seller counts under profile.city (Mumbai), not Pune
    assert names.get("mumbai") == 1, cities
    # The seller with no city is not invented into any city
    assert "other" not in names
    assert eligible is True and count == 2
