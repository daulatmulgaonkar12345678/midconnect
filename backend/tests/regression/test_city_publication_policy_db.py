"""
City sitemap (mode=all) publication policy — positive and negative cases, plus a
comparison with the central publication policy on identical fixtures.

Disposable MongoDB only (PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME). Skips when
unset. Every scenario runs in its own uniquely named database that is dropped.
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
from services import publication_eligibility as pe  # noqa: E402
from services.city_eligibility_service import fetch_eligible_pairs  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

CITY = "pune"
TIERS = [{"pricePerUnit": 10}]


class Scenario:
    """One product, one seller, one listing, with a fresh disposable database."""

    def __init__(self):
        from motor.motor_asyncio import AsyncIOMotorClient
        self.iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, self.iso)
        self.client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        self.db = self.client[self.iso]
        self.tag = "CPP-" + uuid.uuid4().hex[:8]
        self.cat = ObjectId()
        self.pid = ObjectId()
        self.sid = ObjectId()

    async def seed(self, *, category=True, category_version=1, seo_version=1,
                   product=None, seller=None, listing=None):
        if category:
            await self.db.categories.insert_one(
                {"_id": self.cat, "name": "c", "seoVersion": seo_version})
        prod = {"_id": self.pid, "tag": self.tag, "name": "p", "slug": f"{self.tag}-prod",
                "isActive": True, "seoValidationStatus": "APPROVED", "seoContentVersion": "cv1", "seoValidatedContentVersion": "cv1", "categoryId": self.cat,
                "seoCategoryVersion": category_version}
        prod.update(product or {})
        await self.db.products.insert_one(prod)
        # A seller satisfying all NINE public eligibility conditions.
        # canLogin / profileComplete / email verification are NOT among them:
        # they must never hide an already published product.
        user = {"_id": self.sid, "roles": ["seller"], "tag": self.tag, "isActive": True,
                "status": "active",
                "accountStatus": "active", "sellerStatus": "active", "profile": {"city": CITY},
                "gst": {"number": "27AAAAA0000A1Z5", "verified": True, "status": "verified"},
                "canLogin": True, "deletedAt": None, "profileComplete": True,
                "isEmailVerified": True}
        user.update(seller or {})
        await self.db.users.insert_one(user)
        lst = {"_id": ObjectId(), "tag": self.tag, "status": "active", "isActive": True,
               "sellerId": self.sid, "productId": self.pid, "city": CITY, "pricingTiers": TIERS}
        lst.update(listing or {})
        await self.db.sellerListings.insert_one(lst)

    async def city_visible(self) -> bool:
        rows = await fetch_eligible_pairs(self.db, [CITY], 1000)
        return any(r["productSlug"] == f"{self.tag}-prod" for r in rows)

    async def central_visible(self) -> bool:
        """Central policy: product-level visibility AND a publishable listing.

        publicly_listed_product_ids applies the seller/listing half and the category
        gate; product_is_publicly_visible applies the product-level half.
        """
        product = await self.db.products.find_one({"_id": self.pid})
        listed = await pe.publicly_listed_product_ids(self.db)
        return self.pid in listed and pe.product_is_publicly_visible(product)

    async def drop(self):
        try:
            await self.client.drop_database(self.iso)
        finally:
            self.client.close()


def _run(coro):
    return asyncio.run(coro)


def _check(seed_kwargs=None, env=None, monkeypatch=None):
    async def go():
        s = Scenario()
        try:
            await s.seed(**(seed_kwargs or {}))
            return await s.city_visible(), await s.central_visible()
        finally:
            await s.drop()
    if env is not None and monkeypatch is not None:
        for k, v in env.items():
            monkeypatch.setenv(k, v)
    return _run(go())


# ---------------------------------------------------------------- positive case

def test_publishable_fixture_is_visible_in_city_and_central(monkeypatch):
    city, central = _check()
    assert city is True and central is True


# ------------------------------------------- negative cases, one per condition

# The two approved conditions, and only these, must exclude a product from both the
# city sitemap and the central policy.
NEGATIVE_CASES = [
    ("listing_inactive", {"listing": {"isActive": False}}),
    ("listing_not_active_status", {"listing": {"status": "paused"}}),
    ("listing_isActive_missing", {"listing": {"isActive": None}}),
    ("gst_unverified", {"seller": {"gst": {"verified": False, "status": "pending"}}}),
    ("gst_missing", {"seller": {"gst": {}}}),
]

# Conditions of the public rule that also exclude from the city sitemap, and the
# fields that are not conditions at all (SEO, category version, sellerStatus).
NEGATIVE_CASES += [
    ("product_deleted_flag", {"product": {"isDeleted": True}}),
    ("product_deleted_at", {"product": {"deletedAt": "2026-01-01T00:00:00Z"}}),
    ("gst_number_missing", {"seller": {"gst": {"verified": True, "status": "verified"}}}),
    ("gst_status_pending", {"seller": {"gst": {
        "number": "27AAAAA0000A1Z5", "verified": True, "status": "pending"}}}),
    ("seller_status_not_active", {"seller": {"status": "pending"}}),
    ("seller_banned_status", {"seller": {"status": "banned"}}),
    ("seller_suspended_status", {"seller": {"status": "suspended"}}),
    ("seller_is_banned_flag", {"seller": {"isBanned": True}}),
    ("seller_is_suspended_flag", {"seller": {"isSuspended": True}}),
    ("seller_account_inactive", {"seller": {"accountStatus": "inactive"}}),
    ("seller_deleted", {"seller": {"deletedAt": "2026-01-01T00:00:00Z"}}),
    ("seller_role_missing", {"seller": {"roles": []}}),
]

# Never visibility conditions: they must not exclude from either surface.
RETIRED_CASES = [
    ("seo_not_approved", {"product": {"seoValidationStatus": "PENDING"}}),
    ("seo_missing", {"product": {"seoValidationStatus": None}}),
    ("product_inactive", {"product": {"isActive": False}}),
    ("seller_status_pending", {"seller": {"sellerStatus": "pending"}}),
    ("email_unverified", {"seller": {"isEmailVerified": False}}),
    ("seller_cannot_login", {"seller": {"canLogin": False}}),
    ("seller_profile_incomplete", {"seller": {"profileComplete": False}}),
    ("category_missing", {"category": False}),
    ("version_missing", {"product": {"seoCategoryVersion": None}}),
    ("version_mismatch", {"product": {"seoCategoryVersion": 2}}),
    ("version_string", {"product": {"seoCategoryVersion": "1"}}),
]


@pytest.mark.parametrize("name,overrides", NEGATIVE_CASES, ids=[c[0] for c in NEGATIVE_CASES])
def test_each_publication_condition_excludes_city_and_central(name, overrides):
    city, central = _check(seed_kwargs=dict(overrides))
    assert city is False, f"city sitemap must exclude {name}"
    assert central is False, f"central policy must exclude {name}"


@pytest.mark.parametrize("name,overrides", RETIRED_CASES, ids=[c[0] for c in RETIRED_CASES])
def test_retired_condition_does_not_exclude_city_or_central(name, overrides):
    """SEO, lifecycle, governance and category-version state must not hide a product."""
    kwargs = dict(overrides)
    if name == "category_missing":
        kwargs = {"category": False}
    city, central = _check(seed_kwargs=kwargs)
    assert city is True, f"city sitemap must not exclude {name}"
    assert central is True, f"central policy must not exclude {name}"


def test_gst_status_only_is_excluded_in_both():
    """Legacy ``gst.status`` text is descriptive: neither path may authorize.

    UdyogConnect_Architecture_Audit_Phase1 ("status is descriptive only; code that
    tests gst.status would wrongly authorize"). The parity claim is the point of the
    test: city sitemap and central policy agree.
    """
    kwargs = {"seller": {"gst": {"status": "verified"}}}
    city, central = _check(seed_kwargs=kwargs)
    assert city is False and central is False


def test_gst_verified_flag_alone_is_not_enough():
    """The GST block needs a number and the verified status as well as the flag."""
    kwargs = {"seller": {"gst": {"verified": True}}}
    city, central = _check(seed_kwargs=kwargs)
    assert city is False and central is False


def test_category_version_gate_is_retired_regardless_of_the_env_flag(monkeypatch):
    """The category-version gate no longer has a public path, enabled or disabled."""
    for value in ("enabled", "disabled"):
        monkeypatch.setenv("SEO_CATEGORY_VERSION_GATE", value)
        city, central = _check(seed_kwargs={"product": {"seoCategoryVersion": 9}})
        assert city is True and central is True, value
        # The approved conditions still exclude.
        city, central = _check(seed_kwargs={"seller": {"gst": {"verified": False}}})
        assert city is False and central is False, value
    monkeypatch.delenv("SEO_CATEGORY_VERSION_GATE", raising=False)
