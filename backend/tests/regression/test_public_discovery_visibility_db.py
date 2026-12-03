"""
Public discovery visibility (disposable MongoDB only, 127.0.0.1:27117).

Every public product read must apply the one publication policy
(services/publication_eligibility). A product that the detail API rejects
(SEO not APPROVED, deleted, or deactivated) must also be absent from every
public discovery route. These tests call the REAL route handlers in server.py
through httpx, with server.db pointed at an isolated throwaway database.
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

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

CATEGORY_ID = ObjectId()
GOOD_SLUG = "good-pump-supplier-india"
BAD_SLUG = "bad-pump-supplier-india"


def _run(coro):
    return asyncio.run(coro)


async def _seed(db):
    """Two products in one category. GOOD: approved, eligible seller. BAD: SEO rejected."""
    seller = ObjectId()
    await db.users.insert_one({
        "_id": seller, "roles": ["seller"], "isSeller": True,
        "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
        "profile": {"city": "pune"},  # canonical seller city
        "sellerStatus": "active",
    })
    good, bad = ObjectId(), ObjectId()
    base = {
        "categoryId": CATEGORY_ID, "family": "Pump", "variant": "Centrifugal",
        "active": True, "isActive": True, "status": "active",
        "description": "centrifugal pump", "unit": "pcs",
    }
    # Category version gate: the category carries a version and the approved product is
    # stamped with it, as the SEO worker would leave it.
    await db.categories.insert_one({"_id": CATEGORY_ID, "name": "Pumps", "seoVersion": 1})
    await db.products.insert_one({**base, "_id": good, "name": "Good Pump", "slug": GOOD_SLUG,
                                  "seoValidationStatus": "APPROVED", "seoCategoryVersion": 1})
    await db.products.insert_one({**base, "_id": bad, "name": "Bad Pump", "slug": BAD_SLUG,
                                  "seoValidationStatus": "REJECTED"})
    for pid in (good, bad):
        await db.sellerListings.insert_one({
            "status": "active", "isActive": True, "productId": pid, "sellerId": seller,
            "categoryId": CATEGORY_ID, "categoryName": "Pumps", "productName": "x",
            "city": "pune", "pricingTiers": [{"minQty": 1, "pricePerUnit": 10}],
            "images": [], "createdAt": None, "updatedAt": None,
        })
    return good, bad


async def _with_app(seed_fn, check_fn):
    """Run check_fn(client, good, bad) against the real app with an isolated DB."""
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
        good, bad = await seed_fn(db)
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await check_fn(client, good, bad)
    finally:
        server.db = saved
        try:
            await mongo.drop_database(iso_name)
        finally:
            mongo.close()


def _ids(payload):
    """Collect every product identifier or slug appearing in a JSON payload."""
    found = set()

    def walk(node):
        if isinstance(node, dict):
            for key in ("slug", "productSlug"):
                if isinstance(node.get(key), str):
                    found.add(node[key])
            # Typeahead/hierarchy rows carry the product name, not a slug.
            name = node.get("name")
            if name == "Good Pump":
                found.add(GOOD_SLUG)
            elif name == "Bad Pump":
                found.add(BAD_SLUG)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        elif isinstance(node, str) and node in (GOOD_SLUG, BAD_SLUG):
            found.add(node)

    walk(payload)
    return found


def test_rejected_product_absent_from_every_discovery_route():
    async def check(client, good, bad):
        # The detail API must reject the BAD product (the reference policy).
        r = await client.get(f"/api/products/{bad}")
        assert r.status_code == 404, r.text
        r = await client.get(f"/api/products/{good}")
        assert r.status_code == 200, r.text

        seen = {}
        seen["search"] = _ids((await client.get("/api/products/search", params={"q": "pump"})).json())
        seen["typeahead"] = _ids((await client.get("/api/products/search/typeahead", params={"q": "pump"})).json())
        seen["hierarchy"] = _ids((await client.get("/api/products/hierarchy")).json())
        seen["by_category"] = _ids((await client.get(f"/api/products/by-category/{CATEGORY_ID}")).json())
        seen["variants"] = _ids((await client.get(f"/api/products/variants/{CATEGORY_ID}/Pump")).json())
        seen["list"] = _ids((await client.get("/api/products")).json())

        for route, found in seen.items():
            assert BAD_SLUG not in found, f"{route} leaked the rejected product"
        # The approved product must still be discoverable (guards against over-blocking).
        assert GOOD_SLUG in seen["search"]
        assert GOOD_SLUG in seen["typeahead"]
        assert GOOD_SLUG in seen["list"]

    _run(_with_app(_seed, check))


async def _seed_with_seller(db, *, seller_fields, listing_fields, seo, slug):
    """Seed one product with one listing; the seller and listing states are parameters."""
    seller = ObjectId()
    await db.categories.update_one({"_id": CATEGORY_ID}, {"$set": {"seoVersion": 1}}, upsert=True)
    await db.users.insert_one({"_id": seller, "roles": ["seller"], "isSeller": True,
                               "profile": {"city": "pune"}, **seller_fields})
    pid = ObjectId()
    await db.products.insert_one({
        "_id": pid, "name": "Matrix Pump", "slug": slug, "categoryId": CATEGORY_ID,
        "family": "Pump", "variant": "Matrix", "active": True, "isActive": True,
        "status": "active", "seoValidationStatus": seo, "description": "matrix pump", "unit": "pcs",
        "seoCategoryVersion": 1,
    })
    await db.sellerListings.insert_one({
        "productId": pid, "sellerId": seller, "categoryId": CATEGORY_ID, "categoryName": "Pumps",
        "productName": "Matrix Pump", "city": "pune", "pricingTiers": [{"minQty": 1, "pricePerUnit": 10}],
        "images": [], "createdAt": None, "updatedAt": None, **listing_fields,
    })
    return pid


VERIFIED = {"sellerStatus": "active", "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True}}
UNVERIFIED = {"gst": {"status": "pending", "verified": False}}
SUSPENDED = {**VERIFIED, "status": "suspended"}
BANNED = {**VERIFIED, "isBanned": True}
ACTIVE_LISTING = {"status": "active", "isActive": True}
INACTIVE_LISTING = {"status": "inactive", "isActive": False}


@pytest.mark.parametrize("seller_fields,listing_fields,seo,expect_visible", [
    (VERIFIED, ACTIVE_LISTING, "APPROVED", True),
    (VERIFIED, ACTIVE_LISTING, "PENDING", False),
    (VERIFIED, ACTIVE_LISTING, "REJECTED", False),
    (VERIFIED, ACTIVE_LISTING, None, False),          # SEO missing: fail closed
    (VERIFIED, ACTIVE_LISTING, "UNKNOWN_X", False),   # unknown status: fail closed
    (UNVERIFIED, ACTIVE_LISTING, "APPROVED", False),  # GST not verified
    (SUSPENDED, ACTIVE_LISTING, "APPROVED", False),   # suspended seller
    (BANNED, ACTIVE_LISTING, "APPROVED", False),      # banned seller
    (VERIFIED, INACTIVE_LISTING, "APPROVED", False),  # inactive listing
])
def test_seller_listing_and_seo_states_on_discovery(seller_fields, listing_fields, seo, expect_visible):
    slug = "matrix-pump-" + uuid.uuid4().hex[:6] + "-supplier-india"

    async def seed(db):
        await _seed_with_seller(db, seller_fields=seller_fields, listing_fields=listing_fields,
                                seo=seo, slug=slug)
        return None, None

    async def check(client, _g, _b):
        # Find the product id via search, then apply the detail API as the reference.
        search = (await client.get("/api/products/search", params={"q": "Matrix"})).json()
        rows = [r for r in search if r.get("slug") == slug]
        if not rows:
            # The product is hidden from search: the detail API must agree.
            return False
        detail = await client.get(f"/api/products/detail/{slug}")
        assert (detail.status_code == 200) is expect_visible, detail.text[:200]
        return True

    visible = _run(_with_app(seed, check))
    assert visible is expect_visible


def test_city_and_cities_routes_hide_rejected_product():
    async def check(client, good, bad):
        # Rejected product: city and cities pages must 404 exactly like not-found.
        r = await client.get(f"/api/products/{BAD_SLUG}/city/pune")
        assert r.status_code == 404, r.text
        r = await client.get(f"/api/products/{BAD_SLUG}/cities")
        assert r.status_code == 404, r.text
        # Approved product: its city page is served (guards against over-blocking).
        r = await client.get(f"/api/products/{GOOD_SLUG}/city/pune")
        assert r.status_code == 200, r.text

    _run(_with_app(_seed, check))


def test_enterprise_search_excludes_rejected_product():
    async def check(client, good, bad):
        r = await client.get("/api/search", params={"q": "pump"})
        assert r.status_code == 200, r.text
        assert "Bad Pump" not in r.text

    _run(_with_app(_seed, check))
