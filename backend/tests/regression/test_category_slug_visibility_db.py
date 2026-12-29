"""P1 regression: categories get a derived slug without any DB write.

Before this change, a category document with no persisted ``slug`` produced:
  * ``/api/categories`` rows with ``slug: None`` — the sitemap builder refuses
    slug-less categories, so production shipped ZERO indexable category URLs;
  * ``/api/categories/public`` rows with ``slug: None`` — the category page fell
    back to an ObjectId address and served a "Redirecting..." soft-404.

The fix derives the slug at READ time (``services/category_slug_service.py``).
These tests pin the two properties that matter:

  1. the derivation is additive and deterministic — a persisted slug is never
     replaced, and the same category always yields the same address;
  2. the route output carries a slug the frontend contract accepts, while
     product visibility (which categories are returned at all) is unchanged.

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

CATEGORY_SLUG_RE = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"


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


async def _seeded_category(db, name, slug=None):
    cid = ObjectId()
    doc = {"_id": cid, "name": name}
    if slug is not None:
        doc["slug"] = slug
    await db.categories.insert_one(doc)
    return cid


async def _seed_catalog(db, categories, *, with_listing=True):
    """One publicly visible product per category, behind a fully eligible seller."""
    sid = ObjectId()
    await db.users.insert_one({"_id": sid, **NINE_CONDITIONS})
    made = []
    for name, slug in categories:
        cid = await _seeded_category(db, name, slug)
        pid = ObjectId()
        await db.products.insert_one({
            "_id": pid, "name": f"{name} item", "slug": "p-" + uuid.uuid4().hex[:8],
            "categoryId": cid, "isActive": True,
        })
        if with_listing:
            await db.sellerListings.insert_one({
                "_id": ObjectId(), "productId": pid, "sellerId": sid, "categoryId": cid,
                "status": "active", "isActive": True, "productName": f"{name} item",
                "pricingTiers": [{"minQty": 1, "pricePerUnit": 100}],
            })
        made.append(cid)
    return made


# --------------------------------------------------------------- derivation unit
def test_derivation_is_pure_and_meets_the_frontend_contract():
    import re
    from services.category_slug_service import slugify_category_name

    assert slugify_category_name("Cleaning products") == "cleaning-products"
    assert slugify_category_name("Electrical Equipment & Supplies") == "electrical-equipment-supplies"
    assert slugify_category_name("Electronics, IT & Industrial Automation") == "electronics-it-industrial-automation"
    for name in [
        "Cleaning products",
        "Electrical Equipment & Supplies",
        "Electronics, IT & Industrial Automation",
        "Lights & Lighting Accessories",
        "Metals & Industrial Raw Materials",
    ]:
        derived = slugify_category_name(name)
        assert re.match(CATEGORY_SLUG_RE, derived), derived
        # deterministic: identical input always yields identical output
        assert slugify_category_name(name) == derived


def test_persisted_slug_is_never_replaced_and_collisions_are_separated():
    from services.category_slug_service import assign_category_slugs

    rows = assign_category_slugs([
        {"_id": "a", "name": "Keep Me", "slug": "already-set"},
        {"_id": "b", "name": "Same Name"},
        {"_id": "c", "name": "Same Name"},
    ])
    by_id = {r["_id"]: r for r in rows}
    assert by_id["a"]["slug"] == "already-set"
    assert by_id["b"]["slug"] == "same-name"
    assert by_id["c"]["slug"] == "same-name-2"
    # stable across calls with the same input set
    again = {r["_id"]: r for r in assign_category_slugs([
        {"_id": "a", "name": "Keep Me", "slug": "already-set"},
        {"_id": "b", "name": "Same Name"},
        {"_id": "c", "name": "Same Name"},
    ])}
    assert {k: v["slug"] for k, v in by_id.items()} == {k: v["slug"] for k, v in again.items()}


# ------------------------------------------------------------------ route truth
def test_categories_route_returns_a_usable_slug_and_writes_nothing():
    """The route must hand every category a slug the frontend accepts."""

    async def seed(db):
        ids = await _seed_catalog(db, [
            ("Electrical Equipment & Supplies", None),   # no persisted slug
            ("Cleaning products", None),                  # no persisted slug
            ("Preset Category", "preset-category"),       # persisted slug
        ])
        return ids

    async def check(client, db, ctx):
        resp = await client.get("/api/categories")
        assert resp.status_code == 200, resp.text
        rows = resp.json()
        assert len(rows) == 3, rows

        import re
        for row in rows:
            assert isinstance(row.get("slug"), str) and row["slug"], row
            assert re.match(CATEGORY_SLUG_RE, row["slug"]), row["slug"]

        by_name = {r["name"]: r for r in rows}
        assert by_name["Electrical Equipment & Supplies"]["slug"] == "electrical-equipment-supplies"
        assert by_name["Cleaning products"]["slug"] == "cleaning-products"
        # persisted slug wins
        assert by_name["Preset Category"]["slug"] == "preset-category"

        # Nothing was written back to the category documents.
        stored = {c["_id"]: c async for c in db.categories.find({})}
        assert stored[ctx[0]].get("slug") is None
        assert stored[ctx[1]].get("slug") is None

    asyncio.run(_with_app(seed, check))


def test_public_categories_route_agrees_with_the_sitemap_route():
    """Both endpoints must publish the SAME address for the same category,
    otherwise the sitemap would advertise a URL the page does not serve."""

    async def seed(db):
        return await _seed_catalog(db, [
            ("Lights & Lighting Accessories", None),
            ("Metals & Industrial Raw Materials", None),
        ])

    async def check(client, db, ctx):
        listed = (await client.get("/api/categories")).json()
        public = (await client.get("/api/categories/public")).json()
        listed_slugs = sorted(r["slug"] for r in listed)
        public_slugs = sorted(r["slug"] for r in public)
        assert listed_slugs == public_slugs, (listed_slugs, public_slugs)
        assert public_slugs == ["lights-lighting-accessories", "metals-industrial-raw-materials"]

    asyncio.run(_with_app(seed, check))


def test_category_indexability_does_not_change_which_products_are_visible():
    """Categories are returned only for publicly visible products, exactly as
    before. Deriving a slug must not add or remove a single product."""

    async def seed(db):
        visible = await _seed_catalog(db, [("Visible Cat", None)], with_listing=True)
        # A product with no active listing: must stay invisible, and its
        # category must not appear.
        hidden_cat = await _seeded_category(db, "Hidden Cat", None)
        await db.products.insert_one({
            "_id": ObjectId(), "name": "no listing", "slug": "p-" + uuid.uuid4().hex[:8],
            "categoryId": hidden_cat, "isActive": True,
        })
        return visible

    async def check(client, db, ctx):
        rows = (await client.get("/api/categories")).json()
        names = {r["name"] for r in rows}
        assert names == {"Visible Cat"}, names

        products = (await client.get("/api/products")).json()
        items = products if isinstance(products, list) else products.get("products", [])
        assert len(items) == 1, items

    asyncio.run(_with_app(seed, check))


# ------------------------------------------- /categories/all: same guarantees
def test_all_categories_route_derives_a_slug_and_preserves_a_persisted_one():

    """``/api/categories/all`` feeds the category pickers, not the sitemap, but a
    call site that builds a link from the row it was handed must still get a
    canonical slug. The route therefore applies the same read-time derivation as
    ``/api/categories``: a persisted value wins, a missing/invalid one is derived,
    and nothing is written back.

    Unlike ``/api/categories`` this route is NOT product-derived, so it also
    returns categories with no products and carries no count fields.
    """

    async def seed(db):
        # All four slug states the derivation has to handle.
        return [
            await _seeded_category(db, "No Slug Category"),
            await _seeded_category(db, "Null Slug Category", None),
            await _seeded_category(db, "Invalid Slug Category", "Not A Slug"),
            await _seeded_category(db, "Kept Slug Category", "kept-slug"),
        ]

    async def check(client, db, ctx):
        resp = await client.get("/api/categories/all")
        assert resp.status_code == 200, resp.text
        rows = resp.json()
        assert len(rows) == 4, rows

        import re
        for row in rows:
            assert isinstance(row.get('slug'), str) and row['slug'], row
            assert re.match(CATEGORY_SLUG_RE, row['slug']), row['slug']

        by_name = {r["name"]: r for r in rows}
        # Derived from the name when nothing usable is persisted.
        assert by_name["No Slug Category"]["slug"] == "no-slug-category"
        assert by_name["Null Slug Category"]["slug"] == "null-slug-category"
        assert by_name["Invalid Slug Category"]["slug"] == "invalid-slug-category"
        # A valid persisted slug is never replaced.
        assert by_name["Kept Slug Category"]["slug"] == "kept-slug"

        # Read-only: the derivation must not be persisted.
        stored = {c["_id"]: c async for c in db.categories.find({})}
        for cid in ctx:
            assert stored[cid].get("slug") in (None, "Not A Slug", "kept-slug"), stored[cid]

    asyncio.run(_with_app(seed, check))


def test_all_three_category_routes_agree_on_one_slug_per_category():

    """The three category routes must never publish two different addresses for
    the same category. ``/categories/all`` and ``/categories/public`` cover
    different row sets (all vs product-backed), so the check is per shared row.
    """

    async def seed(db):
        return await _seed_catalog(db, [
            ("Electrical Equipment & Supplies", None),
            ("Cleaning products", None),
            ("Pumps", "pumps-persisted"),
        ])

    async def check(client, db, ctx):
        listed = (await client.get("/api/categories")).json()
        every = (await client.get("/api/categories/all")).json()
        public = (await client.get("/api/categories/public")).json()

        def by_name(rows):
            return {r["name"]: r["slug"] for r in rows}

        listed_slugs, every_slugs, public_slugs = (
            by_name(listed), by_name(every), by_name(public),
        )

        assert set(listed_slugs) == set(public_slugs), (listed_slugs, public_slugs)
        assert listed_slugs == public_slugs
        # Every product-backed row is also present in the all-rows route, so the
        # address must be identical there too.
        for name, slug in listed_slugs.items():
            assert every_slugs[name] == slug, (name, slug, every_slugs.get(name))

        assert listed_slugs == {
            "Electrical Equipment & Supplies": "electrical-equipment-supplies",
            "Cleaning products": "cleaning-products",
            "Pumps": "pumps-persisted",
        }

    asyncio.run(_with_app(seed, check))
