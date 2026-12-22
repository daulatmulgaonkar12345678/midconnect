"""P4 regression: city/intent pages publish an index-eligibility verdict.

The rule (deliberately narrow):

  * a city page is index-eligible when the city has real supply
    (``seller_count > 0``);
  * ``price`` additionally needs a price anchor (``min_price`` is not None);
  * ``suppliers`` needs two distinct sellers (the sitemap's
    ``suppliersEligible``);
  * ``buy`` / ``wholesale`` / ``cheap`` are never submitted by the sitemap, so
    they are never index-eligible;
  * anything else reports ``indexEligible: False``.

What this file protects:

  1. the flag is emitted on every city/intent payload;
  2. the flag is advisory — the response and the page stay fully usable
     whatever the verdict;
  3. the flag never changes which products are visible: a not-eligible page
     is still a 200 with a product, and /api/products is untouched.

Disposable MongoDB only. Drives the REAL routes through httpx.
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

NINE_CONDITIONS = {
    "roles": ["seller"],
    "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
    "status": "active",
    "accountStatus": "active",
    "isActive": True,
    "deletedAt": None,
    "isBanned": False,
    "isSuspended": False,
}


async def _with_app(seed_fn, check_fn):
    import httpx
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    saved_env = {k: os.environ.get(k) for k in ("MONGO_URL", "DB_NAME", "ENVIRONMENT")}
    os.environ["MONGO_URL"] = URL
    os.environ["DB_NAME"] = iso_name
    os.environ.setdefault("ENVIRONMENT", "test")
    for name in [m for m in sys.modules if m == "server" or m.startswith("server.")]:
        del sys.modules[name]
    mongo = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
    db = mongo[iso_name]
    try:
        import server
        saved = server.db
        server.db = db
        try:
            ctx = await seed_fn(db)
            transport = httpx.ASGITransport(app=server.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await check_fn(client, db, ctx)
        finally:
            server.db = saved
    finally:
        try:
            await mongo.drop_database(iso_name)
        finally:
            mongo.close()
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


async def _catalog(db, *, city="Pune", price=500):
    """One visible product with one active listing in `city`."""
    cid = ObjectId()
    await db.categories.insert_one({"_id": cid, "name": "Solar Cat", "slug": "solar-cat"})
    pid = ObjectId()
    slug = "p-" + uuid.uuid4().hex[:8]
    await db.products.insert_one({
        "_id": pid, "name": "ACDB Panel", "slug": slug, "categoryId": cid,
        "categoryName": "Solar Cat", "isActive": True,
        "description": "AC distribution box for solar plants.",
    })
    sid = ObjectId()
    await db.users.insert_one({"_id": sid, **NINE_CONDITIONS,
                               "profile": {"businessName": "Acme Solar", "city": city}})
    await db.sellerListings.insert_one({
        "_id": ObjectId(), "productId": pid, "sellerId": sid, "categoryId": cid,
        "status": "active", "isActive": True, "productName": "ACDB Panel",
        "city": city,
        "pricingTiers": [{"minQty": 1, "pricePerUnit": price}],
        "pricePerUnit": price,
    })
    return {"slug": slug, "city": city, "pid": pid, "cid": cid}


# ------------------------------------------------------------- flag presence
def test_city_payload_always_reports_index_eligibility():
    """The verdict must be present (never absent) so the frontend never has to
    guess: an absent flag would be treated as not eligible."""

    async def seed(db):
        return await _catalog(db)

    async def check(client, db, ctx):
        resp = await client.get(f"/api/products/{ctx['slug']}/city/{ctx['city'].lower()}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        seo = body.get("seo") or {}
        assert "indexEligible" in seo, sorted(seo.keys())
        assert isinstance(seo["indexEligible"], bool), seo["indexEligible"]

    asyncio.run(_with_app(seed, check))


def test_city_with_supply_and_price_is_index_eligible():
    async def seed(db):
        return await _catalog(db, city="Pune", price=750)

    async def check(client, db, ctx):
        resp = await client.get(f"/api/products/{ctx['slug']}/city/pune")
        assert resp.status_code == 200, resp.text
        seo = resp.json()["seo"]
        assert seo["indexEligible"] is True, seo
        # and the canonical the backend declares is still the product page
        assert seo["canonicalUrl"].endswith(f"/products/{ctx['slug']}"), seo["canonicalUrl"]

    asyncio.run(_with_app(seed, check))


def test_intent_page_requires_a_price_anchor():
    """An intent page without any price cannot answer the question it targets,
    so it is not index-eligible even though the city has supply."""

    async def seed(db):
        info = await _catalog(db, city="Pune", price=None)
        return info

    async def check(client, db, ctx):
        resp = await client.get(f"/api/products/{ctx['slug']}/city/pune?intent=price")
        assert resp.status_code == 200, resp.text
        seo = resp.json()["seo"]
        assert seo["indexEligible"] is False, seo

    asyncio.run(_with_app(seed, check))


# ----------------------------------------------------- advisory, not controlling
def test_not_index_eligible_page_remains_fully_usable():
    """A noindex verdict must never degenerate into a broken or empty page."""

    async def seed(db):
        return await _catalog(db, city="Pune", price=None)

    async def check(client, db, ctx):
        resp = await client.get(f"/api/products/{ctx['slug']}/city/pune?intent=price")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # the product is still there, with its sellers
        assert body.get("product", {}).get("name") == "ACDB Panel", body.get("product")
        assert body.get("sellers"), "sellers must still be listed"

    asyncio.run(_with_app(seed, check))


def test_indexability_does_not_change_product_visibility():
    """Same catalogue, before/after the flag: /api/products must return the
    same single product. This is the guard against SEO leaking into visibility."""

    async def seed(db):
        return await _catalog(db, city="Pune", price=500)

    async def check(client, db, ctx):
        products = (await client.get("/api/products")).json()
        items = products if isinstance(products, list) else products.get("products", [])
        assert len(items) == 1, items
        assert items[0].get("slug") == ctx["slug"]

        # a second call after a city page rendered the flag must be identical
        await client.get(f"/api/products/{ctx['slug']}/city/pune")
        again = (await client.get("/api/products")).json()
        items2 = again if isinstance(again, list) else again.get("products", [])
        assert len(items2) == 1, items2

    asyncio.run(_with_app(seed, check))


# ------------------------------------- sitemap parity (added 2026-12-19)
#
# The verdict must not be a second, drifting rule. A page is indexable ONLY if
# the sitemap submits it: an indexable page the sitemap never lists is as much
# a defect as a sitemap entry that carries `noindex`. These tests pin the three
# intent shapes to the sitemap's own eligibility flags
# (services/city_eligibility_service.fetch_eligible_pairs).


def test_suppliers_intent_needs_two_distinct_sellers_like_the_sitemap():
    """`suppliersEligible` in the sitemap is `supplierCount >= 2`. A page that
    indexes with a single seller would be an indexable URL the sitemap never
    submits."""

    async def seed(db):
        info = await _catalog(db, city="Pune", price=500)
        # second eligible seller in the same city
        sid2 = ObjectId()
        await db.users.insert_one({"_id": sid2, **NINE_CONDITIONS,
                                   "profile": {"businessName": "Second Co", "city": "Pune"}})
        await db.sellerListings.insert_one({
            "_id": ObjectId(), "productId": info["pid"], "sellerId": sid2,
            "categoryId": info["cid"], "status": "active", "isActive": True,
            "productName": "ACDB Panel", "city": "Pune", "pricePerUnit": 600,
            "pricingTiers": [{"minQty": 1, "pricePerUnit": 600}],
        })
        return info

    async def check(client, db, ctx):
        seo = (await client.get(f"/api/products/{ctx['slug']}/city/pune?intent=suppliers")).json()["seo"]
        assert seo["indexEligible"] is True, seo

    asyncio.run(_with_app(seed, check))


def test_single_seller_suppliers_intent_is_not_index_eligible():
    async def seed(db):
        return await _catalog(db, city="Pune", price=500)

    async def check(client, db, ctx):
        seo = (await client.get(f"/api/products/{ctx['slug']}/city/pune?intent=suppliers")).json()["seo"]
        assert seo["indexEligible"] is False, seo

    asyncio.run(_with_app(seed, check))


def test_doorway_intent_variants_are_never_index_eligible():
    """buy / wholesale / cheap are the same body with a different title word and
    are never submitted by the sitemap, so they must never self-canonicalise."""

    async def seed(db):
        return await _catalog(db, city="Pune", price=500)

    async def check(client, db, ctx):
        for intent in ("buy", "wholesale", "cheap"):
            resp = await client.get(f"/api/products/{ctx['slug']}/city/pune?intent={intent}")
            assert resp.status_code == 200, (intent, resp.text)
            seo = resp.json()["seo"]
            assert seo["indexEligible"] is False, (intent, seo["indexEligible"])
            # still a complete, usable page
            assert resp.json().get("sellers"), intent

    asyncio.run(_with_app(seed, check))


def test_price_intent_with_supply_and_price_is_index_eligible():
    async def seed(db):
        return await _catalog(db, city="Pune", price=450)

    async def check(client, db, ctx):
        seo = (await client.get(f"/api/products/{ctx['slug']}/city/pune?intent=price")).json()["seo"]
        assert seo["indexEligible"] is True, seo

    asyncio.run(_with_app(seed, check))
