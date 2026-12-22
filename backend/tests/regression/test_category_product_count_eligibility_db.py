"""productCount must count only products the category actually shows.

Found by the 2026-12-19 read-only audit, then fixed in /api/categories.

THE DEFECT
----------
``productCount`` was derived from the same ``$match`` as ``listingCount``:
listings of publicly visible products, grouped by the listing's ``categoryId``.
The product set (``visible_ids``) is GLOBAL - a product qualifies if ANY of its
listings is public. So a category whose own listing comes from an INELIGIBLE
seller still counted the product, because the product was public through a
different category. ``/api/products?categoryId=<here>`` returned nothing, yet
``productCount`` was 1 and the category page was told ``index, follow``.

THE FIX (this test pins it)
---------------------------
``listingCount`` is UNCHANGED from d878cd0 (listings of publicly visible
products). ``productCount`` is now computed in its own aggregation that also
requires THIS listing's own seller to satisfy the public publication policy,
using the canonical ``publishable_seller_match`` predicate.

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

# A seller that satisfies every public publication condition.
ELIGIBLE_SELLER = {
    "roles": ["seller"],
    "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
    "status": "active",
    "accountStatus": "active",
    "isActive": True,
    "deletedAt": None,
    "isBanned": False,
    "isSuspended": False,
}

# Fails an EXISTING publication condition: gst.verified is not the Boolean true.
INELIGIBLE_SELLER = {
    **ELIGIBLE_SELLER,
    "gst": {"number": "", "status": "pending", "verified": False},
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


async def _seller(db, shape):
    sid = ObjectId()
    await db.users.insert_one({"_id": sid, **shape})
    return sid


async def _category(db, name, slug):
    cid = ObjectId()
    await db.categories.insert_one({"_id": cid, "name": name, "slug": slug, "isActive": True})
    return cid


async def _product(db, name, category_id, deleted=False):
    pid = ObjectId()
    await db.products.insert_one({
        "_id": pid, "name": name, "slug": "p-" + uuid.uuid4().hex[:8],
        "categoryId": category_id, "isActive": True,
        "isDeleted": deleted, "deletedAt": None,
    })
    return pid


async def _listing(db, product_id, seller_id, category_id, name):
    await db.sellerListings.insert_one({
        "_id": ObjectId(), "productId": product_id, "sellerId": seller_id,
        "categoryId": category_id, "status": "active", "isActive": True,
        "productName": name,
    })


async def _categories(client):
    resp = await client.get("/api/categories")
    assert resp.status_code == 200, resp.text
    return {row["name"]: row for row in resp.json()}


# ---------------------------------------------------------------------------
# The adversarial fixture the review asked for.
# ---------------------------------------------------------------------------
def test_product_public_through_another_category_does_not_count():
    async def seed(db):
        good = await _seller(db, ELIGIBLE_SELLER)
        bad = await _seller(db, INELIGIBLE_SELLER)
        cat_a = await _category(db, "Category A", "category-a")
        cat_b = await _category(db, "Category B", "category-b")
        # ONE product, listed in BOTH categories.
        product = await _product(db, "Shared Product", cat_a)
        await _listing(db, product, good, cat_a, "Shared Product")   # eligible seller
        await _listing(db, product, bad, cat_b, "Shared Product")    # ineligible seller
        return cat_a, cat_b

    async def check(client, db, ctx):
        cat_a, cat_b = ctx
        cats = await _categories(client)

        assert cats["Category A"]["productCount"] == 1
        assert cats["Category B"]["productCount"] == 0, (
            "Category B's only listing is from an ineligible seller; its page "
            "shows nothing, so it must not count the product as public"
        )

        # THE CONTRACT: productCount equals what the category page really shows.
        a_products = (await client.get(f"/api/products?categoryId={cat_a}")).json()
        b_products = (await client.get(f"/api/products?categoryId={cat_b}")).json()
        assert len(a_products) == cats["Category A"]["productCount"] == 1
        assert len(b_products) == cats["Category B"]["productCount"] == 0

        # listingCount keeps the ORIGINAL d878cd0 semantics (wider: product is
        # publicly visible, regardless of this listing's seller).
        assert cats["Category A"]["listingCount"] == 1
        assert cats["Category B"]["listingCount"] == 1, (
            "listingCount must remain unchanged by this correction"
        )

        # Indexability decision: A indexable, B excluded.
        for row in (cats["Category A"], cats["Category B"]):
            assert isinstance(row["slug"], str) and row["slug"]
        assert cats["Category A"]["productCount"] > 0
        assert cats["Category B"]["productCount"] == 0

    asyncio.run(_with_app(seed, check))


def _not_indexable(cats, name):
    """A category with no publicly eligible product must not be indexable.

    /api/categories only lists categories that have at least one publicly
    visible product, so such a category is normally ABSENT from the response.
    If it is present it must report productCount 0. Either way the SEO gate
    must refuse it, so both shapes are accepted and anything else fails.
    """
    if name not in cats:
        return 0
    return cats[name]["productCount"]


# ---------------------------------------------------------------------------
# The remaining shapes requested by the review.
# ---------------------------------------------------------------------------
def test_deleted_products_are_not_counted():
    async def seed(db):
        s = await _seller(db, ELIGIBLE_SELLER)
        cat = await _category(db, "Deleted Only", "deleted-only")
        p = await _product(db, "Gone", cat, deleted=True)
        await _listing(db, p, s, cat, "Gone")
        return cat

    async def check(client, db, ctx):
        cats = await _categories(client)
        assert _not_indexable(cats, "Deleted Only") == 0

    asyncio.run(_with_app(seed, check))


def test_missing_product_reference_is_not_counted():
    async def seed(db):
        s = await _seller(db, ELIGIBLE_SELLER)
        cat = await _category(db, "Missing Ref", "missing-ref")
        await _listing(db, ObjectId(), s, cat, "Phantom")   # no product document
        return cat

    async def check(client, db, ctx):
        cats = await _categories(client)
        assert _not_indexable(cats, "Missing Ref") == 0

    asyncio.run(_with_app(seed, check))


def test_null_product_reference_is_not_counted():
    async def seed(db):
        s = await _seller(db, ELIGIBLE_SELLER)
        cat = await _category(db, "Null Ref", "null-ref")
        await _listing(db, None, s, cat, "No Product")
        return cat

    async def check(client, db, ctx):
        cats = await _categories(client)
        assert _not_indexable(cats, "Null Ref") == 0

    asyncio.run(_with_app(seed, check))


def test_duplicate_product_ids_count_once():
    async def seed(db):
        s = await _seller(db, ELIGIBLE_SELLER)
        cat = await _category(db, "Dupes", "dupes")
        p = await _product(db, "One Product", cat)
        await _listing(db, p, s, cat, "One Product")
        await _listing(db, p, s, cat, "One Product")
        return cat

    async def check(client, db, ctx):
        cats = await _categories(client)
        assert cats["Dupes"]["productCount"] == 1, "distinct products, not listings"
        assert cats["Dupes"]["listingCount"] == 2, "listingCount still counts listings"

    asyncio.run(_with_app(seed, check))


def test_multiple_eligible_sellers_count_one_distinct_product():
    async def seed(db):
        s1 = await _seller(db, ELIGIBLE_SELLER)
        s2 = await _seller(db, ELIGIBLE_SELLER)
        cat = await _category(db, "Two Sellers", "two-sellers")
        p = await _product(db, "Shared", cat)
        await _listing(db, p, s1, cat, "Shared")
        await _listing(db, p, s2, cat, "Shared")
        return cat

    async def check(client, db, ctx):
        cats = await _categories(client)
        assert cats["Two Sellers"]["productCount"] == 1
        assert cats["Two Sellers"]["listingCount"] == 2

    asyncio.run(_with_app(seed, check))
