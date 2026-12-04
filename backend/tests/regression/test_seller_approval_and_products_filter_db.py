"""
PR #1 Codex findings (disposable MongoDB only, 127.0.0.1:27117).

P1: a newly onboarded seller in sellerStatus "pending" must become publishable after
    GST verification + admin approval, through the real frontend route
    PATCH /api/admin/users/{id}/verify-gst (server.py admin_verify_gst).
    A pending seller with GST verified but not yet approved must stay hidden.
P2: GET /api/products must use the shared seller publication predicate
    (publication_eligibility.publishable_seller_match), so a non-publishable
    seller's listings never contribute public cards.

All routes are called through httpx against the real server.app with an isolated
throwaway database. Nothing here is a copy of production logic.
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
from services import publication_eligibility as pe  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

SLUG = "approval-pump-supplier-india"


def _run(coro):
    return asyncio.run(coro)


async def _seed_seller(db, seller_status, gst, status="active"):
    sid = ObjectId()
    await db.users.insert_one({
        "_id": sid, "roles": ["seller"], "isSeller": True, "email": f"{sid}@test.local",
        "gst": gst, "profile": {"city": "pune"}, "sellerStatus": seller_status,
        "status": status, "accountStatus": "active",
    })
    return sid


async def _seed_category(db):
    cat = ObjectId()
    await db.categories.insert_one({"_id": cat, "name": "Pumps", "seoVersion": 1})
    return cat


async def _seed_listing(db, seller, product, cat, status="active"):
    await db.sellerListings.insert_one({
        "status": status, "isActive": True, "productId": product, "sellerId": seller,
        "categoryId": cat, "categoryName": "Pumps", "productName": "Approval Pump",
        "city": "pune", "pricingTiers": [{"minQty": 1, "pricePerUnit": 42}],
        "images": [], "createdAt": None, "updatedAt": None,
    })


async def _seed_product(db, cat):
    pid = ObjectId()
    await db.products.insert_one({
        "_id": pid, "name": "Approval Pump", "slug": SLUG, "categoryId": cat,
        "family": "Pump", "variant": "Centrifugal", "active": True, "isActive": True,
        "status": "active", "description": "centrifugal pump", "unit": "pcs",
        "seoValidationStatus": "APPROVED", "seoCategoryVersion": 1,
    })
    return pid


async def _with_app(seed_fn, check_fn):
    """Run check_fn(client, db, ids) against the real app with an isolated DB."""
    import httpx
    from motor.motor_asyncio import AsyncIOMotorClient
    os.environ["MONGO_URL"] = URL
    os.environ["DB_NAME"] = DB_NAME
    os.environ.setdefault("ENVIRONMENT", "test")
    for _name in [m for m in sys.modules if m == "server" or m.startswith("server.")]:
        del sys.modules[_name]
    import server

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    mongo = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
    db = mongo[iso_name]
    saved = server.db
    server.db = db
    try:
        ids = await seed_fn(db)
        server._fastapi_app.dependency_overrides[server.require_admin] = lambda: {"_id": ObjectId(), "email": "admin@test.local"}
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await check_fn(client, db, ids)
    finally:
        server._fastapi_app.dependency_overrides.pop(server.require_admin, None)
        server.db = saved
        try:
            await mongo.drop_database(iso_name)
        finally:
            mongo.close()


def _public_product_ids(payload):
    items = payload if isinstance(payload, list) else payload.get("products", payload.get("items", []))
    return {str(p.get("_id") or p.get("id")) for p in items if isinstance(p, dict)}


# ---------------- P1: approval lifecycle through the real verify route ----------------

def test_new_pending_seller_is_publishable_after_verify_gst_route():
    """Newly onboarded (pending, GST unverified) -> PATCH verify-gst -> approved and publishable."""
    async def seed(db):
        seller = await _seed_seller(db, "pending", {"number": "27AAAAA0000A1Z5", "status": "pending", "verified": False})
        cat = await _seed_category(db)
        product = await _seed_product(db, cat)
        await _seed_listing(db, seller, product, cat)
        return seller, product

    async def check(client, db, ids):
        seller, product = ids
        resp = await client.patch(f"/api/admin/users/{seller}/verify-gst?verified=true", )
        assert resp.status_code == 200, resp.text
        stored = await db.users.find_one({"_id": seller})
        assert stored["gst"]["verified"] is True
        assert stored["sellerStatus"] == "approved", "pending seller must be promoted by verification"
        assert pe.seller_is_publishable(stored) is True
        listing = await db.sellerListings.find_one({"productId": product})
        assert pe.listing_is_publishable(listing, stored) is True

    _run(_with_app(seed, check))


def test_verify_gst_does_not_promote_blocked_sellers():
    """Suspended, banned and rejected sellers keep their status when GST is verified."""
    for blocked in ("suspended", "banned", "rejected"):
        async def seed(db, blocked=blocked):
            return await _seed_seller(db, blocked, {"number": "27AAAAA0000A1Z5", "status": "pending", "verified": False})

        async def check(client, db, seller, blocked=blocked):
            resp = await client.patch(f"/api/admin/users/{seller}/verify-gst?verified=true", )
            assert resp.status_code == 200, resp.text
            stored = await db.users.find_one({"_id": seller})
            assert stored["sellerStatus"] == blocked, f"{blocked} seller was promoted"
            assert pe.seller_is_publishable(stored) is False

        _run(_with_app(seed, check))


def test_gst_revoked_seller_listings_restore_without_bypassing_governance():
    """Revoke then re-verify: listings restore, but a suspended seller is not promoted."""
    async def seed(db):
        seller = await _seed_seller(db, "approved", {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True})
        cat = await _seed_category(db)
        product = await _seed_product(db, cat)
        await _seed_listing(db, seller, product, cat)
        return seller, product

    async def check(client, db, ids):
        seller, product = ids
        rev = await client.patch(f"/api/admin/users/{seller}/verify-gst?verified=false", )
        assert rev.status_code == 200, rev.text
        listing = await db.sellerListings.find_one({"productId": product})
        assert listing["status"] == "inactive"
        assert listing.get("gstRevokedAt") is not None
        # Governance: a revoked-and-suspended seller must not regain publication on re-verify.
        await db.users.update_one({"_id": seller}, {"$set": {"sellerStatus": "suspended"}})
        res = await client.patch(f"/api/admin/users/{seller}/verify-gst?verified=true", )
        assert res.status_code == 200, res.text
        stored = await db.users.find_one({"_id": seller})
        assert stored["sellerStatus"] == "suspended"
        assert pe.seller_is_publishable(stored) is False
        listing = await db.sellerListings.find_one({"productId": product})
        assert listing["status"] == "active", "revoked listing restores on re-verification"

    _run(_with_app(seed, check))


# ---------------- P2: /products uses the shared seller predicate ----------------

def test_products_excludes_pending_seller_with_verified_gst():
    async def seed(db):
        pending = await _seed_seller(db, "pending", {"status": "verified", "verified": True})
        approved = await _seed_seller(db, "approved", {"status": "verified", "verified": True})
        cat = await _seed_category(db)
        bad_product = await _seed_product(db, cat)
        await db.products.update_one({"_id": bad_product}, {"$set": {"slug": "pending-only-pump"}})
        await _seed_listing(db, pending, bad_product, cat)
        good_product = ObjectId()
        await db.products.insert_one({
            "_id": good_product, "name": "Approved Pump", "slug": "approved-only-pump",
            "categoryId": cat, "isActive": True, "status": "active",
            "seoValidationStatus": "APPROVED", "seoCategoryVersion": 1,
        })
        await _seed_listing(db, approved, good_product, cat)
        return bad_product, good_product

    async def check(client, db, ids):
        bad, good = ids
        resp = await client.get("/api/products")
        assert resp.status_code == 200, resp.text
        visible = _public_product_ids(resp.json())
        assert str(good) in visible, "approved seller's listing must appear"
        assert str(bad) not in visible, "pending seller's listing must not appear in /products"

    _run(_with_app(seed, check))


@pytest.mark.parametrize("blocked_status", ["suspended", "banned", "rejected", "pending"])
def test_products_hides_non_publishable_sellers_and_ignores_their_prices(blocked_status):
    """Each non-publishable sellerStatus (GST verified) must not change /products.

    Positive control: an approved, GST-verified seller's listing is visible.
    Shared product: a blocked seller lists the same product at a lower price (1 vs 42);
    the card must show sellerCount 1 and minPrice 42, not the blocked price.
    Governance-style fields are written as the app writes them (sellerStatus plus
    top-level status and isSuspended/isBanned flags where applicable).
    """
    async def seed(db):
        approved = await _seed_seller(db, "approved", {"status": "verified", "verified": True})
        blocked_fields = {"sellerStatus": blocked_status}
        if blocked_status == "suspended":
            blocked_fields.update({"status": "suspended", "isSuspended": True})
        elif blocked_status == "banned":
            blocked_fields.update({"status": "banned", "isBanned": True})
        blocked = ObjectId()
        await db.users.insert_one({
            "_id": blocked, "roles": ["seller"], "isSeller": True, "email": f"{blocked}@test.local",
            "gst": {"status": "verified", "verified": True}, "profile": {"city": "pune"},
            "accountStatus": "active", "status": "active", **blocked_fields,
        })
        cat = await _seed_category(db)
        shared = ObjectId()
        await db.products.insert_one({
            "_id": shared, "name": "Shared Pump", "slug": f"shared-pump-{blocked_status}",
            "categoryId": cat, "isActive": True, "status": "active",
            "seoValidationStatus": "APPROVED", "seoCategoryVersion": 1,
        })
        await _seed_listing(db, approved, shared, cat)
        await db.sellerListings.insert_one({
            "status": "active", "isActive": True, "productId": shared, "sellerId": blocked,
            "categoryId": cat, "categoryName": "Pumps", "productName": "Shared Pump",
            "city": "pune", "pricingTiers": [{"minQty": 1, "pricePerUnit": 1}],
            "images": [], "createdAt": None, "updatedAt": None,
        })
        blocked_only = ObjectId()
        await db.products.insert_one({
            "_id": blocked_only, "name": "Blocked Only Pump", "slug": f"blocked-only-pump-{blocked_status}",
            "categoryId": cat, "isActive": True, "status": "active",
            "seoValidationStatus": "APPROVED", "seoCategoryVersion": 1,
        })
        await db.sellerListings.insert_one({
            "status": "active", "isActive": True, "productId": blocked_only, "sellerId": blocked,
            "categoryId": cat, "categoryName": "Pumps", "productName": "Blocked Only Pump",
            "city": "pune", "pricingTiers": [{"minQty": 1, "pricePerUnit": 1}],
            "images": [], "createdAt": None, "updatedAt": None,
        })
        return shared, blocked_only

    async def check(client, db, ids):
        shared, blocked_only = ids
        resp = await client.get("/api/products")
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        items = payload if isinstance(payload, list) else payload.get("products", [])
        by_id = {str(p.get("_id") or p.get("id")): p for p in items if isinstance(p, dict)}
        assert str(blocked_only) not in by_id, f"{blocked_status} seller's only product must not appear"
        card = by_id.get(str(shared))
        assert card is not None, "product with an approved seller must still show"
        assert card["sellerCount"] == 1, f"{blocked_status} seller must not count"
        assert card["minPrice"] == 42, f"{blocked_status} seller's 1-unit price must not set the minimum"

    _run(_with_app(seed, check))


def test_products_card_counts_and_prices_exclude_non_publishable_sellers():
    async def seed(db):
        approved = await _seed_seller(db, "approved", {"status": "verified", "verified": True})
        blocked = await _seed_seller(db, "active", {"status": "verified", "verified": True}, status="suspended")
        cat = await _seed_category(db)
        product = ObjectId()
        await db.products.insert_one({
            "_id": product, "name": "Counted Pump", "slug": "counted-pump",
            "categoryId": cat, "isActive": True, "status": "active",
            "seoValidationStatus": "APPROVED", "seoCategoryVersion": 1,
        })
        await _seed_listing(db, approved, product, cat)
        await db.sellerListings.insert_one({
            "status": "active", "isActive": True, "productId": product, "sellerId": blocked,
            "categoryId": cat, "categoryName": "Pumps", "productName": "Counted Pump",
            "city": "pune", "pricingTiers": [{"minQty": 1, "pricePerUnit": 1}],
            "images": [], "createdAt": None, "updatedAt": None,
        })
        return product

    async def check(client, db, product):
        resp = await client.get("/api/products")
        assert resp.status_code == 200, resp.text
        items = resp.json() if isinstance(resp.json(), list) else resp.json().get("products", [])
        card = next((p for p in items if str(p.get("_id")) == str(product)), None)
        assert card is not None, "product with one eligible seller must still show"
        assert card["sellerCount"] == 1, "suspended seller must not count"
        assert card["minPrice"] == 42, "suspended seller's 1-unit price must not set the minimum"

    _run(_with_app(seed, check))

