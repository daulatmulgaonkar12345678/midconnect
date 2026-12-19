"""
Phase 1 — 20-case eligibility regression matrix (disposable MongoDB only).

Runs against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME. Skips when unset.
Every test uses unique product/seller ids (prefix P1T-) and deletes only what it inserted.
"""
import asyncio
import os
import uuid

import pytest
from bson import ObjectId

import os as _os
import sys as _sys
_BACKEND = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "..")
_sys.path.insert(0, _BACKEND)
_sys.path.insert(0, _os.path.join(_BACKEND, "tests"))
from phase1_db_guard import validate_test_target, UnsafeTestDatabase
from services.city_eligibility_service import fetch_eligible_pairs, PairOverflowError

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

CITY = "pune"


def _run(coro):
    return asyncio.run(coro)


class Harness:
    """Creates a fresh, uniquely named database per scenario and tracks inserted ids."""

    def __init__(self):
        from motor.motor_asyncio import AsyncIOMotorClient
        self.iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, self.iso_name)
        self.client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        self.db = self.client[self.iso_name]
        self.tag = "P1T-" + uuid.uuid4().hex[:8]
        self.users, self.products, self.listings = [], [], []

    def user(self, **fields):
        uid = ObjectId()
        # Canonical seller location is users.profile.city. Default every seller to CITY;
        # a test overrides `profile` (or omits it) to model other location states.
        # Publishable by default under the central policy: GST verified (verified flag),
        # not suspended/banned. Negative cases override these explicitly.
        doc = {"_id": uid, "roles": ["seller"], "tag": self.tag, "isActive": True,
               "accountStatus": "active", "sellerStatus": "active", "profile": {"city": CITY},
               "gst": {"verified": True, "status": "verified", "number": "27AAAAA0000A1Z5"}, **fields, "status": "active", "canLogin": True, "deletedAt": None, "profileComplete": True, "isEmailVerified": True}
        self.users.append(uid)
        return doc

    async def insert_user(self, **fields):
        doc = self.user(**fields)
        await self.db.users.insert_one(doc)
        return doc["_id"]

    async def product(self, slug=None, **fields):
        pid = ObjectId()
        # Publishable by default: SEO APPROVED and a category version stamped to match
        # the category (seoVersion 1). Negative cases override explicitly.
        cat = await self.category()
        doc = {"_id": pid, "tag": self.tag, "name": "p", "slug": slug or f"{self.tag}-prod",
               "isActive": True, "seoValidationStatus": "APPROVED", "seoContentVersion": "cv1", "seoValidatedContentVersion": "cv1",
               "categoryId": cat, "seoCategoryVersion": 1, **fields}
        await self.db.products.insert_one(doc)
        self.products.append(pid)
        return doc

    async def category(self):
        """One category per harness with an integer seoVersion of 1."""
        if not hasattr(self, "_cat"):
            self._cat = ObjectId()
            await self.db.categories.insert_one({"_id": self._cat, "name": "c", "seoVersion": 1})
        return self._cat

    async def listing(self, seller_id, product_id, city="pune", tiers=None, **fields):
        doc = {"_id": ObjectId(), "tag": self.tag, "status": "active", "isActive": True,
               "sellerId": seller_id, "productId": product_id, "city": city,
               "pricingTiers": tiers or [], **fields}
        await self.db.sellerListings.insert_one(doc)
        self.listings.append(doc["_id"])
        return doc

    async def cleanup(self):
        """Drop only this scenario's own database, then close the client."""
        try:
            await self.client.drop_database(self.iso_name)
        finally:
            self.client.close()


def _scenario_for(build, allowed):
    """Like _scenario, but evaluates the given allowed city list."""
    async def go():
        h = Harness()
        try:
            await build(h)
            rows = await fetch_eligible_pairs(h.db, allowed, 1000)
            return [r for r in rows if r["productSlug"].startswith(h.tag)]
        finally:
            await h.cleanup()
    return _run(go())


async def _eval(h: Harness, allowed=None, max_pairs=1000):
    rows = await fetch_eligible_pairs(h.db, allowed or [CITY], max_pairs)
    return [r for r in rows if r["productSlug"].startswith(h.tag)]


def _scenario(build):
    """Run an async scenario with a fresh harness, always cleaning up."""
    async def go():
        h = Harness()
        try:
            await build(h)
            return await _eval(h)
        finally:
            await h.cleanup()
    return _run(go())


def _one(rows):
    assert len(rows) == 1, rows
    return rows[0]


GOOD_TIER = [{"pricePerUnit": 12.5}]


def test_01_active_seller_numeric_price_one_seller():
    async def s(h):
        sid = await h.insert_user(sellerStatus="active")
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)
    r = _one(_scenario(s))
    assert r["cityEligible"] and r["priceEligible"] and not r["suppliersEligible"]


def test_02_deleted_seller_excluded_by_account_status():
    """``accountStatus`` is condition 7: a deleted account is not public supply."""
    async def s(h):
        sid = await h.insert_user(accountStatus="deleted")
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)
    assert _scenario(s) == []


def test_03_inactive_seller_excluded_by_is_active_flag():
    """``isActive`` is condition 8: an account that cannot log in is not public supply."""
    async def s(h):
        sid = await h.insert_user(isActive=False)
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)
    assert _scenario(s) == []


@pytest.mark.parametrize("status", ["suspended", "banned"])
def test_04_suspended_or_banned_seller_status_not_excluded(status):
    """users.sellerStatus governance values are NOT a public visibility condition."""
    async def s(h):
        sid = await h.insert_user(sellerStatus=status)
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)
    rows = _scenario(s)
    assert len(rows) == 1, rows
    assert rows[0]["cityEligible"]


def test_04b_unverified_gst_excluded():
    """The GST condition still hides: condition 1 is required."""
    async def s(h):
        sid = await h.insert_user(gst={"verified": False, "status": "pending"})
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)
    assert _scenario(s) == []


def test_05_canlogin_false_alone_not_excluded():
    async def s(h):
        sid = await h.insert_user(canLogin=False)
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)
    assert _one(_scenario(s))["cityEligible"]


def test_06_inactive_product_not_excluded_by_lifecycle_flag():
    """products.isActive is NOT a public visibility condition."""
    async def s(h):
        sid = await h.insert_user()
        p = await h.product(isActive=False)
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)
    rows = _scenario(s)
    assert len(rows) == 1, rows
    assert rows[0]["cityEligible"]


def test_07_no_valid_price_city_true_price_false():
    async def s(h):
        sid = await h.insert_user()
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=[])
    r = _one(_scenario(s))
    assert r["cityEligible"] and not r["priceEligible"]


def test_08_positive_numeric_price_true():
    async def s(h):
        sid = await h.insert_user()
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=[{"pricePerUnit": 12.5}])
    assert _one(_scenario(s))["priceEligible"]


@pytest.mark.parametrize("value", [0, -3, None])
def test_09_10_11_zero_negative_null_price_false(value):
    async def s(h):
        sid = await h.insert_user()
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=[{"pricePerUnit": value}])
    r = _one(_scenario(s))
    assert r["cityEligible"] and not r["priceEligible"]


def test_12_string_price_not_numeric_false():
    async def s(h):
        sid = await h.insert_user()
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=[{"pricePerUnit": "12"}])
    assert not _one(_scenario(s))["priceEligible"]


def test_13_zero_tier_with_legacy_price_no_fallback():
    async def s(h):
        sid = await h.insert_user()
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=[{"pricePerUnit": 0}], price=5)
    assert not _one(_scenario(s))["priceEligible"]


def test_14_two_listings_one_seller_not_suppliers():
    async def s(h):
        sid = await h.insert_user()
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)
    assert not _one(_scenario(s))["suppliersEligible"]


def test_15_two_distinct_sellers_suppliers_true():
    async def s(h):
        a = await h.insert_user()
        b = await h.insert_user()
        p = await h.product()
        await h.listing(a, p["_id"], tiers=GOOD_TIER)
        await h.listing(b, p["_id"], tiers=GOOD_TIER)
    assert _one(_scenario(s))["suppliersEligible"]


def test_16_intents_evaluated_independently():
    async def s(h):
        a = await h.insert_user()
        b = await h.insert_user()
        p = await h.product()
        await h.listing(a, p["_id"], tiers=[])            # city only
        await h.listing(b, p["_id"], tiers=GOOD_TIER)     # price + second seller
    r = _one(_scenario(s))
    assert r["cityEligible"] and r["priceEligible"] and r["suppliersEligible"]

    async def s2(h):
        a = await h.insert_user()
        p = await h.product()
        await h.listing(a, p["_id"], tiers=[])
    r2 = _one(_scenario(s2))
    assert r2["cityEligible"] and not r2["priceEligible"] and not r2["suppliersEligible"]


def test_17_listing_without_seller_document_excluded():
    async def s(h):
        p = await h.product()
        await h.listing(ObjectId(), p["_id"], tiers=GOOD_TIER)  # orphan sellerId
    assert _scenario(s) == []


def test_18_large_city_counted_completely():
    async def s(h):
        p = await h.product()
        for _ in range(60):  # 60 sellers, all in one city: no row cap truncation
            sid = await h.insert_user()
            await h.listing(sid, p["_id"], tiers=GOOD_TIER)
    r = _one(_scenario(s))
    assert r["suppliersEligible"] and r["listings"] == 60


def test_19_group_overflow_fails_loudly():
    async def s(h):
        for i in range(3):
            sid = await h.insert_user()
            p = await h.product(slug=f"{h.tag}-prod-{i}")
            await h.listing(sid, p["_id"], tiers=GOOD_TIER)

    async def go():
        h = Harness()
        try:
            await s(h)
            # Overflow must come from THIS test's three seeded pairs, so first prove they are present.
            seeded = [r for r in await fetch_eligible_pairs(h.db, [CITY], 1000)
                      if r["productSlug"].startswith(h.tag)]
            assert len(seeded) == 3, seeded
            await fetch_eligible_pairs(h.db, [CITY], max_pairs=1)
        finally:
            await h.cleanup()

    with pytest.raises(PairOverflowError):
        _run(go())


def test_20_listing_level_city_is_not_seller_location():
    # Owner decision: listing-level city is NOT the canonical seller location.
    # A seller with no city at all must not become a pune city page via a listing field.
    async def s(h):
        sid = await h.insert_user(profile={"businessName": "No City Co"})
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER, city="pune")
    assert _scenario(s) == []


def test_21_conflicting_profile_and_top_level_city_profile_wins():
    # profile.city is canonical; a conflicting top-level city must not add a second city.
    async def s(h):
        sid = await h.insert_user(profile={"city": "Pune"}, city="Mumbai")
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)
    assert _one(_scenario_for(s, [CITY]))["cityEligible"]
    assert _scenario_for(s, ["mumbai"]) == []


def test_22_legacy_top_level_city_fallback_when_profile_blank():
    # Backward-compatible fallback: blank/missing profile.city uses top-level city.
    async def s_missing(h):
        sid = await h.insert_user(profile={"businessName": "Legacy Co"}, city="  Pune ")
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)

    async def s_blank(h):
        sid = await h.insert_user(profile={"city": "   "}, city="PUNE")
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER)

    assert _one(_scenario_for(s_missing, [CITY]))["cityEligible"]
    assert _one(_scenario_for(s_blank, [CITY]))["cityEligible"]


def test_23_missing_city_everywhere_has_no_city_page():
    # No city is invented: a seller with neither profile.city nor top-level city is not attributed.
    async def s(h):
        sid = await h.insert_user(profile={"businessName": "Nowhere Co"})
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER, city="pune", sellerCity="pune")
    assert _scenario(s) == []


def test_24_conflicting_listing_cities_count_seller_once():
    # One seller whose listings disagree on city: the seller maps to exactly one city
    # (profile.city), counted once, and never appears in the other listing city.
    async def s(h):
        sid = await h.insert_user(profile={"city": "Pune"})
        p = await h.product()
        await h.listing(sid, p["_id"], tiers=GOOD_TIER, city="mumbai")
        await h.listing(sid, p["_id"], tiers=GOOD_TIER, city="delhi")
    rows = _scenario_for(s, [CITY])
    r = _one(rows)
    assert r["cityEligible"] and not r["suppliersEligible"]
    assert _scenario_for(s, ["mumbai"]) == []
    assert _scenario_for(s, ["delhi"]) == []
