"""Regression tests for /api/products public visibility restoration.

Covers the production incident: /api/products returned [] for every buyer while
48 products had an eligible active listing. Root cause was SEO lifecycle fields
(seoValidationStatus, seoCategoryVersion) acting as publication gates.

Also covers two latent defects in the response projection:
  * a duplicate dict key ``{"$ne": None, "$ne": ""}`` silently dropped the null
    check, letting products with no usable name into the response;
  * ``$ifNull`` on ``product_info.name`` did not fall back when the stored name
    was the empty string.

Disposable MongoDB only (PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME). Drives the
REAL route handlers through httpx against an isolated throwaway database.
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

# All nine public seller conditions true.
ELIGIBLE_SELLER = {
    "roles": ["seller"],
    "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
    "status": "active",
    "accountStatus": "active",
    "isActive": True,
    "isBanned": False,
    "isSuspended": False,
}


async def _with_app(seed_fn, check_fn):
    """Drive the real app against a throwaway database, then drop it."""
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
        saved_db = server.db
        server.db = db
        try:
            ctx = await seed_fn(db)
            transport = httpx.ASGITransport(app=server.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await check_fn(client, db, ctx)
        finally:
            server.db = saved_db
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


def _run(coro):
    return asyncio.run(coro)


async def _seed_seller(db, **overrides):
    sid = ObjectId()
    doc = {"_id": sid, **ELIGIBLE_SELLER}
    doc.update(overrides)
    await db.users.insert_one(doc)
    return sid


async def _seed_category(db):
    cid = ObjectId()
    await db.categories.insert_one(
        {"_id": cid, "name": "Cat", "slug": "cat-" + uuid.uuid4().hex[:6], "isActive": True, "seoVersion": 1}
    )
    return cid


async def _seed_product(db, *, name="Widget", cat, extra=None):
    pid = ObjectId()
    doc = {"_id": pid, "name": name, "slug": "p-" + uuid.uuid4().hex[:8], "categoryId": cat, "isActive": True}
    if extra:
        doc.update(extra)
    await db.products.insert_one(doc)
    return pid


async def _seed_listing(db, *, sid, pid, cat, status="active", is_active=True, extra=None):
    doc = {
        "_id": ObjectId(), "sellerId": sid, "productId": pid, "categoryId": cat,
        "status": status, "isActive": is_active, "pricingTiers": [{"pricePerUnit": 100}],
    }
    if extra:
        doc.update(extra)
    await db.sellerListings.insert_one(doc)


def _names(body):
    return [p.get("name") for p in body]


# --------------------------------------------------------------- SEO lifecycle
def test_products_without_seo_validation_status_are_visible():
    """The production incident: 47/48 products had no seoValidationStatus."""

    async def seed(db):
        sid = await _seed_seller(db)
        cat = await _seed_category(db)
        ids = []
        for i in range(3):
            pid = await _seed_product(db, name=f"P{i}", cat=cat)  # no seoValidationStatus
            await _seed_listing(db, sid=sid, pid=pid, cat=cat)
            ids.append(pid)
        return ids

    async def check(client, db, ids):
        r = await client.get("/api/products")
        assert r.status_code == 200
        body = r.json()
        assert len(body) == 3, f"expected all 3 SEO-unvalidated products, got {_names(body)}"
        assert {p["name"] for p in body} == {"P0", "P1", "P2"}
        return True

    assert _run(_with_app(seed, check))


def test_stale_seo_category_version_does_not_hide_product():
    """seoCategoryVersion missing/stale must not gate public availability."""

    async def seed(db):
        sid = await _seed_seller(db)
        cat = await _seed_category(db)
        # seoCategoryVersion 0 vs category seoVersion 1: a mismatch, if gated.
        pid = await _seed_product(db, name="Stale", cat=cat, extra={"seoCategoryVersion": 0})
        await _seed_listing(db, sid=sid, pid=pid, cat=cat)
        return pid

    async def check(client, db, pid):
        r = await client.get("/api/products")
        assert r.status_code == 200
        assert _names(r.json()) == ["Stale"]
        return True

    assert _run(_with_app(seed, check))


def test_seo_approved_product_is_visible():
    async def seed(db):
        sid = await _seed_seller(db)
        cat = await _seed_category(db)
        pid = await _seed_product(
            db, name="Approved", cat=cat,
            extra={"seoValidationStatus": "APPROVED", "seoCategoryVersion": 1},
        )
        await _seed_listing(db, sid=sid, pid=pid, cat=cat)
        return pid

    async def check(client, db, pid):
        r = await client.get("/api/products")
        assert r.status_code == 200
        assert _names(r.json()) == ["Approved"]
        return True

    assert _run(_with_app(seed, check))


def test_seo_rejected_product_stays_visible():
    """SEO quality is managed separately from marketplace availability."""

    async def seed(db):
        sid = await _seed_seller(db)
        cat = await _seed_category(db)
        pid = await _seed_product(db, name="Rejected", cat=cat, extra={"seoValidationStatus": "REJECTED"})
        await _seed_listing(db, sid=sid, pid=pid, cat=cat)
        return pid

    async def check(client, db, pid):
        r = await client.get("/api/products")
        assert _names(r.json()) == ["Rejected"]
        return True

    assert _run(_with_app(seed, check))


# ------------------------------------------------------------ product lifecycle
def test_soft_deleted_product_stays_hidden():
    async def seed(db):
        sid = await _seed_seller(db)
        cat = await _seed_category(db)
        ok = await _seed_product(db, name="Visible", cat=cat)
        await _seed_listing(db, sid=sid, pid=ok, cat=cat)
        gone = await _seed_product(db, name="Deleted", cat=cat, extra={"isDeleted": True})
        await _seed_listing(db, sid=sid, pid=gone, cat=cat)
        return ok, gone

    async def check(client, db, ids):
        assert _names((await client.get("/api/products")).json()) == ["Visible"]
        return True

    assert _run(_with_app(seed, check))


def test_missing_product_document_is_hidden():
    async def seed(db):
        sid = await _seed_seller(db)
        cat = await _seed_category(db)
        pid = await _seed_product(db, name="Real", cat=cat)
        await _seed_listing(db, sid=sid, pid=pid, cat=cat)
        # A listing pointing at a product that does not exist.
        await _seed_listing(db, sid=sid, pid=ObjectId(), cat=cat)
        return pid

    async def check(client, db, pid):
        assert _names((await client.get("/api/products")).json()) == ["Real"]
        return True

    assert _run(_with_app(seed, check))


# ----------------------------------------------------------------- name defects
def test_product_with_null_name_and_no_fallback_is_excluded():
    """Duplicate-dict-key defect: {'$ne': None, '$ne': ''} let null through."""

    async def seed(db):
        sid = await _seed_seller(db)
        cat = await _seed_category(db)
        good = await _seed_product(db, name="Good", cat=cat)
        await _seed_listing(db, sid=sid, pid=good, cat=cat)
        nameless = ObjectId()
        await db.products.insert_one({"_id": nameless, "slug": "nameless", "categoryId": cat, "isActive": True})
        await _seed_listing(db, sid=sid, pid=nameless, cat=cat)
        return good

    async def check(client, db, good):
        body = (await client.get("/api/products")).json()
        assert _names(body) == ["Good"], f"nameless product leaked: {_names(body)}"
        assert all(p.get("name") not in (None, "") for p in body)
        return True

    assert _run(_with_app(seed, check))


def test_empty_string_product_name_falls_back_to_listing_name():
    """$ifNull must treat '' as absent, not as a usable value."""

    async def seed(db):
        sid = await _seed_seller(db)
        cat = await _seed_category(db)
        pid = await _seed_product(db, name="", cat=cat)
        await _seed_listing(db, sid=sid, pid=pid, cat=cat, extra={"productName": "Listed Name"})
        return pid

    async def check(client, db, pid):
        body = (await client.get("/api/products")).json()
        assert len(body) == 1, f"empty-name product dropped entirely: {body}"
        assert body[0]["name"] == "Listed Name", body[0]["name"]
        return True

    assert _run(_with_app(seed, check))


# ------------------------------------------------------------- listing / seller
@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": "draft"},
        {"status": "paused"},
        {"is_active": False},
        {"is_active": None},
    ],
    ids=["draft", "paused", "isActive-false", "isActive-null"],
)
def test_ineligible_listing_is_hidden(kwargs):
    async def seed(db):
        sid = await _seed_seller(db)
        cat = await _seed_category(db)
        pid = await _seed_product(db, name="Hidden", cat=cat)
        await _seed_listing(db, sid=sid, pid=pid, cat=cat, **kwargs)
        return pid

    async def check(client, db, pid):
        assert (await client.get("/api/products")).json() == []
        return True

    assert _run(_with_app(seed, check))


@pytest.mark.parametrize(
    "seller_patch",
    [
        {"roles": ["buyer"]},
        {"gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": False}},
        {"gst": {"number": "", "status": "verified", "verified": True}},
        {"gst": {"number": "27AAAAA0000A1Z5", "status": "pending", "verified": True}},
        {"status": "suspended"},
        {"accountStatus": "inactive"},
        {"isActive": False},
        {"isBanned": True},
        {"isSuspended": True},
        {"deletedAt": "2026-01-01T00:00:00Z"},
    ],
    ids=[
        "not-seller", "gst-unverified", "gst-no-number", "gst-status-pending",
        "status-suspended", "account-inactive", "isActive-false", "banned",
        "suspended", "deleted",
    ],
)
def test_ineligible_seller_hides_product(seller_patch):
    async def seed(db):
        sid = await _seed_seller(db, **seller_patch)
        cat = await _seed_category(db)
        pid = await _seed_product(db, name="Hidden", cat=cat)
        await _seed_listing(db, sid=sid, pid=pid, cat=cat)
        return pid

    async def check(client, db, pid):
        assert (await client.get("/api/products")).json() == []
        return True

    assert _run(_with_app(seed, check))


def test_one_eligible_seller_keeps_product_visible():
    """Multi-seller product: one eligible seller is sufficient."""

    async def seed(db):
        good = await _seed_seller(db)
        bad = await _seed_seller(db, gst={"number": "27AAAAA0000A1Z5", "status": "pending", "verified": False})
        cat = await _seed_category(db)
        pid = await _seed_product(db, name="Shared", cat=cat)
        await _seed_listing(db, sid=bad, pid=pid, cat=cat)
        await _seed_listing(db, sid=good, pid=pid, cat=cat)
        return pid

    async def check(client, db, pid):
        body = (await client.get("/api/products")).json()
        assert len(body) == 1, "product must appear exactly once (no duplicate cards)"
        assert body[0]["name"] == "Shared"
        assert body[0]["sellerCount"] == 1, "only the eligible seller may be counted"
        return True

    assert _run(_with_app(seed, check))


def test_duplicate_sellers_do_not_duplicate_product_cards():
    async def seed(db):
        s1 = await _seed_seller(db)
        s2 = await _seed_seller(db)
        cat = await _seed_category(db)
        pid = await _seed_product(db, name="Twice", cat=cat)
        await _seed_listing(db, sid=s1, pid=pid, cat=cat)
        await _seed_listing(db, sid=s2, pid=pid, cat=cat)
        return pid

    async def check(client, db, pid):
        body = (await client.get("/api/products")).json()
        assert len(body) == 1, f"expected one card, got {len(body)}"
        assert body[0]["sellerCount"] == 2
        return True

    assert _run(_with_app(seed, check))


# ------------------------------------------------------- production-shaped data
def test_forty_eight_eligible_products_all_returned():
    """Mirror the production dataset: 48 products, no SEO fields, all returned."""

    async def seed(db):
        sid = await _seed_seller(db)
        cat = await _seed_category(db)
        for i in range(48):
            pid = await _seed_product(db, name=f"Product {i:02d}", cat=cat)
            await _seed_listing(db, sid=sid, pid=pid, cat=cat)
        return 48

    async def check(client, db, expected):
        r = await client.get("/api/products")
        assert r.status_code == 200
        body = r.json()
        assert len(body) == expected, f"expected {expected}, got {len(body)}"
        ids = [p["_id"] for p in body]
        assert len(set(ids)) == len(ids), "duplicate product cards returned"
        return True

    assert _run(_with_app(seed, check))


# ------------------------------------------------------------------ API parity
def test_products_by_category_matches_products_route():
    async def seed(db):
        sid = await _seed_seller(db)
        cat = await _seed_category(db)
        other = await _seed_category(db)
        for i in range(3):
            pid = await _seed_product(db, name=f"In {i}", cat=cat)
            await _seed_listing(db, sid=sid, pid=pid, cat=cat)
        pid = await _seed_product(db, name="Elsewhere", cat=other)
        await _seed_listing(db, sid=sid, pid=pid, cat=other)
        return cat

    async def check(client, db, cat):
        all_body = (await client.get("/api/products")).json()
        cat_body = (await client.get(f"/api/products?categoryId={cat}")).json()
        assert len(all_body) == 4
        assert len(cat_body) == 3, f"category route disagreed: {_names(cat_body)}"
        assert "Elsewhere" not in _names(cat_body)
        return True

    assert _run(_with_app(seed, check))


# ------------------------------------------------- sitemap URL integrity guards
def test_sitemap_city_pages_excludes_null_and_empty_slug_and_city():
    """A null/empty seller city or product slug must not become a sitemap URL.

    ``{"$ne": None, "$ne": ""}`` is a duplicate dict key: Python keeps only the
    last one, so the null check vanished and ``/in/null`` or ``/products/null``
    URLs were emitted. ``$nin`` keeps both exclusions.
    """

    async def seed(db):
        cat = await _seed_category(db)
        # A seller with a REAL city: its products must survive. The null-city and
        # empty-city sellers below list their own products, which must NOT: a
        # listing whose seller has no usable city is not a valid (product, city) pair.
        good_sid = await _seed_seller(db, profile={"city": "Pune"})
        keep = []
        for i in range(2):
            slug = f"real-{i}-{uuid.uuid4().hex[:6]}"
            pid = await _seed_product(db, name=f"S{i}", cat=cat, extra={"slug": slug})
            await _seed_listing(db, sid=good_sid, pid=pid, cat=cat)
            keep.append(slug)
        # Sellers with a null / empty city, each listing a real-slug product: the
        # pair is unusable and must be excluded, not emitted as /in/null or /in/.
        for bad_city in (None, ""):
            sid = await _seed_seller(db, profile={"city": bad_city})
            pid = await _seed_product(db, name="BadCity", cat=cat)
            await _seed_listing(db, sid=sid, pid=pid, cat=cat)
        # Product with a null slug and one with an empty slug, both with a real city.
        for bad_slug in (None, ""):
            pid = ObjectId()
            await db.products.insert_one(
                {"_id": pid, "name": "BadSlug", "slug": bad_slug, "categoryId": cat, "isActive": True}
            )
            await _seed_listing(db, sid=good_sid, pid=pid, cat=cat)
        return keep

    async def check(client, db, real_slugs):
        r = await client.get("/api/seo/sitemap-city-pages?mode=seller-backed&max_cities=20")
        assert r.status_code == 200, r.text
        body = r.json()
        slugs = {p["productSlug"] for p in body["pairs"]}
        cities = {p["citySlug"] for p in body["pairs"]}
        assert "null" not in cities, f"null city leaked into sitemap: {sorted(cities)}"
        assert "null" not in slugs, f"null slug leaked into sitemap: {sorted(slugs)}"
        assert None not in slugs, "null slug leaked into sitemap"
        assert "" not in cities and "" not in slugs, "empty slug/city leaked into sitemap"
        assert cities == {"pune"}, f"expected only the real city, got {sorted(cities)}"
        # Both real-slug products of the real-city seller are present.
        assert set(real_slugs) <= slugs, f"real pairs dropped: {sorted(set(real_slugs) - slugs)}"
        return True

    assert _run(_with_app(seed, check))
