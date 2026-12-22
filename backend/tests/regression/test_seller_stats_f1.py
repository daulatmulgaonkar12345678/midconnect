"""
F1 seller-count semantics — regression tests (disposable MongoDB only).

Runs against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME. Skips when unset.

Verifies the three distinct seller-count surfaces after the F1 fix, on one
seeded product with deliberately mixed seller health:

- listingCount        = ELIGIBLE active listings (2) — the public number; listings
                        whose seller is banned / deleted / deactivated / unverified /
                        missing are excluded;
- totalActiveListingCount = ALL active listings (7), internal diagnostic data:
                        asserted on the service only, and asserted ABSENT from
                        every public payload;
- sellerCount         = DISTINCT ELIGIBLE sellers (1) under
                        publication_eligibility.seller_visibility_gates — the
                        authoritative supplier count;
- verifiedSellerCount = eligible sellers with users.gst.verified (1).

Checked on: the seller-stats service, /api/products/{slug}/seo,
/api/products/{slug} and /api/products/{id}/enterprise — plus the generated
description/JSON-LD, which must carry the eligible-seller number and never
the listing count.
"""
import asyncio
import os
import sys
import uuid

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

import os as _os
import sys as _sys
_BACKEND = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "..")
_sys.path.insert(0, _BACKEND)
_sys.path.insert(0, _os.path.join(_BACKEND, "tests"))
from phase1_db_guard import validate_test_target

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _load_app(mongo_url: str, db_name: str):
    """Import a fresh copy of server.py bound to the given Mongo target."""
    os.environ["MONGO_URL"] = mongo_url
    os.environ["DB_NAME"] = db_name
    os.environ.setdefault("ENVIRONMENT", "test")
    for name in [m for m in sys.modules if m == "server" or m.startswith("server.")]:
        del sys.modules[name]
    import server  # noqa: WPS433 - deliberate import after env is set
    return server


@pytest.fixture(scope="module")
def app_module():
    """Start the app against a dedicated isolated database; restore env afterwards."""
    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    saved = {k: os.environ.get(k) for k in ("MONGO_URL", "DB_NAME", "ENVIRONMENT")}
    try:
        yield _load_app(URL, iso_name)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _drop_module_db(iso_name)


def _drop_module_db(iso_name):
    """Drop only the module's isolated database (never the shared DB_NAME)."""
    from pymongo import MongoClient

    client = MongoClient(URL, serverSelectionTimeoutMS=5000)
    try:
        client.drop_database(iso_name)
    finally:
        client.close()


@pytest.fixture(scope="module")
def shared_client(app_module):
    with TestClient(app_module.app, raise_server_exceptions=False) as client:
        yield client


class Seed:
    """One product, six listings across five sellers of mixed health."""

    def __init__(self):
        self.tag = "f1-" + uuid.uuid4().hex[:8]
        self.slug = f"{self.tag}-widget"
        self.product_id = ObjectId()
        self.category_id = ObjectId()
        self.seller_ok_verified = ObjectId()   # eligible + gst.verified (2 listings)
        self.seller_ok_plain = ObjectId()      # eligible, not verified (1 listing)
        self.seller_banned = ObjectId()        # excluded by sellerStatus
        self.seller_deleted = ObjectId()       # excluded by accountStatus
        self.seller_inactive = ObjectId()      # excluded by isActive False

    def user_docs(self):
        # Every field the public seller-visibility rule reads (services.publication_eligibility
        # .seller_visibility_gates). sellerStatus is NOT a visibility condition.
        def _common(**over):
            doc = {
                "roles": ["seller"],
                "status": "active",
                "accountStatus": "active",
                "isActive": True,
                "deletedAt": None,
                "isBanned": False,
                "isSuspended": False,
                "gst": {
                    "number": "27ABCDE1234F1Z5",
                    "verified": True,
                    "status": "verified",
                },
            }
            gst_verified = over.pop("gst_verified", True)
            if not gst_verified:
                doc["gst"] = {"number": "27ABCDE1234F1Z5", "verified": False,
                              "status": "pending"}
            doc.update(over)
            return doc

        return [
            {**_common(), "_id": self.seller_ok_verified, "tag": self.tag,
             "sellerStatus": "active",
             "profile": {"city": "pune", "businessName": "Alpha Works"}},
            {**_common(gst_verified=False), "_id": self.seller_ok_plain, "tag": self.tag,
             "sellerStatus": "active",
             "profile": {"city": "delhi", "businessName": "Beta Traders"}},
            {**_common(isBanned=True), "_id": self.seller_banned, "tag": self.tag,
             "sellerStatus": "banned",
             "profile": {"city": "pune", "businessName": "Banned Co"}},
            {**_common(accountStatus="deleted"), "_id": self.seller_deleted, "tag": self.tag,
             "sellerStatus": "active",
             "profile": {"city": "pune", "businessName": "Deleted Co"}},
            {**_common(isActive=False), "_id": self.seller_inactive, "tag": self.tag,
             "sellerStatus": "active",
             "profile": {"city": "pune", "businessName": "Inactive Co"}},
        ]

    def product_doc(self):
        # SEO state and the category version are recorded here for the SEO paths, but
        # neither is a public visibility condition: services.publication_eligibility
        # .product_failing_gates reads only the record's existence and its deletion
        # signals (isDeleted / deletedAt). A product of an eligible seller stays public
        # whether or not its SEO is approved.
        return {"_id": self.product_id, "tag": self.tag, "name": "F1 Widget",
                "slug": self.slug, "isActive": True, "seoValidationStatus": "APPROVED",
                "categoryId": self.category_id, "seoCategoryVersion": 1}

    def category_doc(self):
        return {"_id": self.category_id, "tag": self.tag, "name": "F1 Category", "seoVersion": 1}

    def listing_docs(self):
        def listing(seller_id, listing_is_active=True):
            return {"_id": ObjectId(), "tag": self.tag, "productId": self.product_id,
                    "sellerId": seller_id, "status": "active",
                    "isActive": listing_is_active, "pricingTiers": [], "moq": 1}

        return [
            listing(self.seller_ok_verified),
            listing(self.seller_ok_verified),
            listing(self.seller_ok_plain),
            listing(self.seller_banned),
            listing(self.seller_deleted),
            listing(self.seller_inactive),
            listing(ObjectId()),  # seller document missing entirely
        ]

    @property
    def expected(self):
        # 7 active listings; 1 distinct eligible seller (GST-verified, not banned/deleted/
        # inactive). The unverified seller is NOT eligible: only GST-verified sellers may
        # supply public products (publication policy).
        return {
            # Public eligible active listings: the 2 listings of the GST-verified,
            # live seller only. The unverified seller's 1 listing is NOT public
            # (publication rule: GST-verified sellers only).
            "listingCount": 2,
            "totalActiveListingCount": 7,  # all active listings (internal)
            "sellerCount": 1,
            "verifiedSellerCount": 1,
        }


@pytest.fixture
def seeded(app_module, shared_client):
    seed = Seed()
    client = shared_client
    db_name = app_module.DB_NAME  # the module-owned isolated database

    async def insert():
        from motor.motor_asyncio import AsyncIOMotorClient
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            db = c[db_name]
            await db.users.insert_many(seed.user_docs())
            await db.categories.insert_one(seed.category_doc())
            await db.products.insert_one(seed.product_doc())
            await db.sellerListings.insert_many(seed.listing_docs())
        finally:
            c.close()

    async def cleanup():
        from motor.motor_asyncio import AsyncIOMotorClient
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            db = c[db_name]
            await db.users.delete_many({"tag": seed.tag})
            await db.products.delete_many({"tag": seed.tag})
            await db.sellerListings.delete_many({"tag": seed.tag})
        finally:
            c.close()

    client.portal.call(insert)
    try:
        yield seed
    finally:
        client.portal.call(cleanup)


def test_service_counts_are_distinct_and_authoritative():
    """The seller-stats service reports all three counts from one aggregation."""
    from motor.motor_asyncio import AsyncIOMotorClient
    from services.seller_stats_service import fetch_product_seller_stats

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)

    async def scenario():
        seed = Seed()
        client = None
        try:
            client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
            db = client[iso_name]
            await db.users.insert_many(seed.user_docs())
            await db.categories.insert_one(seed.category_doc())
            await db.products.insert_one(seed.product_doc())
            await db.sellerListings.insert_many(seed.listing_docs())
            stats = await fetch_product_seller_stats(db, seed.product_id)
            return stats, seed.expected
        finally:
            try:
                if client is not None:
                    await client.drop_database(iso_name)
            finally:
                if client is not None:
                    client.close()

    stats, expected = asyncio.run(scenario())
    assert stats["listingCount"] == expected["listingCount"]
    assert stats["totalActiveListingCount"] == expected["totalActiveListingCount"]
    assert stats["sellerCount"] == expected["sellerCount"]
    assert stats["verifiedSellerCount"] == expected["verifiedSellerCount"]


def test_seo_payload_distinguishes_listings_sellers_verified(shared_client, seeded):
    seed = seeded
    resp = shared_client.get(f"/api/products/{seed.slug}/seo")
    assert resp.status_code == 200, resp.text
    data = resp.json()

    assert data["sellerCount"] == seed.expected["sellerCount"]
    assert data["listingCount"] == seed.expected["listingCount"]
    # totalActiveListingCount is internal diagnostic data and is deliberately not
    # part of the public SEO payload (see test_publication_policy_remediation_db).
    assert "totalActiveListingCount" not in data
    assert data["verifiedSellerCount"] == seed.expected["verifiedSellerCount"]

    # SEO copy never claims a supplier count below two, and never makes an
    # unsupported verification claim. With one eligible seller the "N+ sellers"
    # sentence is correctly absent (the generator only emits it for count > 1).
    assert f"{seed.expected['sellerCount']}+ sellers" not in data["seoDescription"]
    assert "verified sellers" not in data["seoDescription"].lower()
    assert "verified sellers" not in data["jsonLd"]["description"].lower()
    assert "sellers with transparent pricing" not in data["jsonLd"]["description"]

    # Cards shown are only from counted eligible (GST-verified) sellers: the unverified
    # "Beta Traders" must not appear publicly.
    cards = [s for group in data["sellersByCity"].values() for s in group]
    assert len(cards) == 2
    assert {c["companyName"] for c in cards} == {"Alpha Works"}


def test_product_detail_counts_are_eligible_sellers_not_cards(shared_client, seeded):
    seed = seeded
    resp = shared_client.get(f"/api/products/detail/{seed.slug}")
    assert resp.status_code == 200, resp.text
    data = resp.json()

    assert data["sellerCount"] == seed.expected["sellerCount"]
    assert data["listingCount"] == seed.expected["listingCount"]
    # Internal diagnostic count: not exposed on this public endpoint.
    assert "totalActiveListingCount" not in data
    assert data["verifiedSellerCount"] == seed.expected["verifiedSellerCount"]


def test_enterprise_summary_matches_authoritative_counts(shared_client, seeded):
    seed = seeded
    resp = shared_client.get(f"/api/products/{seed.product_id}/enterprise")
    assert resp.status_code == 200, resp.text
    summary = resp.json()["summary"]

    assert summary["sellerCount"] == seed.expected["sellerCount"]
    assert summary["listingCount"] == seed.expected["listingCount"]
    # Internal diagnostic count: not exposed on this public endpoint.
    assert "totalActiveListingCount" not in summary
    assert summary["verifiedSellerCount"] == seed.expected["verifiedSellerCount"]
