"""
Public seller-catalog publication policy (disposable MongoDB only).

/api/seller-catalog/* is PUBLIC (no auth). Every product it shows must pass the
central publication policy: product SEO APPROVED, not deleted/deactivated; listing
active (status + isActive); seller GST verified and not suspended/banned.
Totals and pagination must count only eligible products.

Seller draft/paused listings are never returned by the public routes. Authenticated
seller draft management lives under other routers and is untouched.

Runs the real FastAPI app against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME.
"""
import os
import sys
import uuid

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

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


@pytest.fixture(scope="module")
def app_module():
    validate_test_target(URL, DB_NAME)
    os.environ["MONGO_URL"] = URL
    os.environ["DB_NAME"] = DB_NAME
    os.environ.setdefault("ENVIRONMENT", "test")
    for name in [m for m in sys.modules if m == "server" or m.startswith("server.")]:
        del sys.modules[name]
    import server  # noqa: WPS433
    return server


@pytest.fixture(scope="module")
def client(app_module):
    with TestClient(app_module.app, raise_server_exceptions=False) as c:
        yield c


def _seed(client, docs_by_coll):
    async def insert():
        from motor.motor_asyncio import AsyncIOMotorClient
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            for coll, rows in docs_by_coll.items():
                if rows:
                    await c[DB_NAME][coll].insert_many(rows)
        finally:
            c.close()

    async def cleanup():
        from motor.motor_asyncio import AsyncIOMotorClient
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            for coll, rows in docs_by_coll.items():
                ids = [r["_id"] for r in rows]
                if ids:
                    await c[DB_NAME][coll].delete_many({"_id": {"$in": ids}})
        finally:
            c.close()

    return insert, cleanup


def _product(pid, *, status="APPROVED", active=True, deleted=False):
    return {
        "_id": pid, "name": f"P-{pid}", "slug": f"p-{pid}", "seoValidationStatus": status,
        "isActive": active, "isDeleted": deleted, "deletedAt": None,
        "categoryId": CAT_ID, "seoCategoryVersion": 1,
        "description": "desc", "specifications": {},
    }


CAT_ID = ObjectId()


def _category():
    # Category document with an integer seoVersion; products are stamped to match (publishable).
    return {"_id": CAT_ID, "name": "Seller Catalog Test", "seoVersion": 1}


def _listing(lid, pid, sid, *, status="active", is_active=True):
    return {
        "_id": lid, "productId": pid, "sellerId": sid, "status": status,
        "isActive": is_active, "pricingTiers": [{"minQty": 1, "pricePerUnit": 100}],
    }


def _seller(sid, slug, *, gst=True, status="active"):
    return {
        "_id": sid, "email": f"{sid}@test.invalid", "roles": ["seller"], "accountStatus": "active",
        "sellerSlug": slug, "profile": {"businessName": slug, "city": "Pune"},
        "gst": {"verified": gst, "status": "verified" if gst else "revoked"},
        "sellerStatus": status,
        "status": status,
    }


@pytest.fixture
def scenario(app_module, client):
    """Seller with 1 eligible + 5 ineligible products, plus a second seller with a draft."""
    sid = ObjectId()
    slug = f"catalog-{str(sid)[-10:]}"
    ok, bad_seo, bad_active, bad_del, bad_list, draft = (ObjectId() for _ in range(6))
    products = [
        _product(ok),
        _product(bad_seo, status="PENDING"),
        _product(bad_active, active=False),
        _product(bad_del, deleted=True),
        _product(bad_list),
        _product(draft, status="PENDING"),
    ]
    listings = [
        _listing(ObjectId(), ok, sid),
        _listing(ObjectId(), bad_seo, sid),
        _listing(ObjectId(), bad_active, sid),
        _listing(ObjectId(), bad_del, sid),
        _listing(ObjectId(), bad_list, sid, status="inactive", is_active=False),
        _listing(ObjectId(), draft, sid, status="draft", is_active=False),
    ]
    seller = _seller(sid, slug)
    cat_slug = f"cat-{CAT_ID}"
    category = {"_id": CAT_ID, "name": "Catalog Test", "slug": cat_slug, "seoVersion": 1}
    insert, cleanup = _seed(client, {"products": products, "sellerListings": listings,
                                     "users": [seller], "categories": [category]})
    client.portal.call(insert)
    try:
        yield {"slug": slug, "sid": sid, "ok": ok, "cat_slug": cat_slug}
    finally:
        client.portal.call(cleanup)


def test_public_catalog_lists_only_eligible_products(scenario, client):
    resp = client.get(f"/api/seller-catalog/{scenario['slug']}")
    assert resp.status_code == 200, resp.text[:300]
    body = resp.json()
    names = [p["productId"] for cat in body["categories"] for p in cat["products"]]
    assert names == [str(scenario["ok"])]
    assert body["totalProducts"] == 1


def test_public_category_pagination_total_excludes_ineligible(scenario, client):
    resp = client.get(f"/api/seller-catalog/{scenario['slug']}/category/{scenario['cat_slug']}")
    assert resp.status_code == 200, resp.text[:300]
    body = resp.json()
    assert body["pagination"]["total"] == 1
    assert body["pagination"]["hasMore"] is False
    assert [p["productId"] for p in body["products"]] == [str(scenario["ok"])]


def test_unpublishable_seller_is_not_public(app_module, client):
    sid = ObjectId()
    slug = f"revoked-{str(sid)[-10:]}"
    pid, lid = ObjectId(), ObjectId()
    insert, cleanup = _seed(client, {
        "products": [_product(pid)],
        "sellerListings": [_listing(lid, pid, sid)],
        "users": [_seller(sid, slug, gst=False)],
    })
    client.portal.call(insert)
    try:
        resp = client.get(f"/api/seller-catalog/{slug}")
        assert resp.status_code == 404, resp.text[:200]
    finally:
        client.portal.call(cleanup)


def test_suspended_seller_is_not_public(app_module, client):
    sid = ObjectId()
    slug = f"susp-{str(sid)[-10:]}"
    pid, lid = ObjectId(), ObjectId()
    insert, cleanup = _seed(client, {
        "products": [_product(pid)],
        "sellerListings": [_listing(lid, pid, sid)],
        "users": [_seller(sid, slug, status="suspended")],
    })
    client.portal.call(insert)
    try:
        resp = client.get(f"/api/seller-catalog/{slug}")
        assert resp.status_code == 404, resp.text[:200]
    finally:
        client.portal.call(cleanup)


# ------------------------------------------- remediation: fallback + read-only (19)


def _run_seed(fn):
    import asyncio
    return asyncio.run(fn())

def _rem_docs(slug, seller_fields):
    sid, pid, cat = ObjectId(), ObjectId(), ObjectId()
    user = {"_id": sid, "roles": "seller", "accountStatus": "active", "isSeller": True,
            "sellerSlug": slug, "profile": {"city": "pune", "businessName": slug},
            **seller_fields}
    docs = {
        "users": [user],
        "categories": [{"_id": cat, "name": "Item " + slug, "seoVersion": 1}],
        "products": [{"_id": pid, "name": "Item " + slug, "slug": slug + "-item",
                      "categoryId": cat, "seoCategoryVersion": 1,
                      "family": "Item", "variant": "V",
                      "active": True, "isActive": True, "status": "active",
                      "seoValidationStatus": "APPROVED", "description": "d", "unit": "pcs"}],
        "sellerListings": [{"_id": ObjectId(), "productId": pid, "sellerId": sid,
                            "status": "active", "isActive": True,
                            "pricingTiers": [{"minQty": 1, "pricePerUnit": 10}]}],
    }
    return sid, user, docs


def test_seller_catalog_fallback_cannot_expose_unverified_seller(client):
    slug = "unverified-shop-" + uuid.uuid4().hex[:8]
    _sid, _user, docs = _rem_docs(slug, {"gst": {"status": "pending", "verified": False}})
    insert, cleanup = _seed(client, docs)
    _run_seed(insert)
    try:
        r = client.get("/api/seller-catalog/" + slug)
        assert r.status_code == 404, r.text
        assert slug not in r.text
    finally:
        _run_seed(cleanup)


def test_seller_catalog_by_slug_is_read_only(client):
    slug = "readonly-shop-" + uuid.uuid4().hex[:8]
    sid, user, docs = _rem_docs(slug, {"sellerStatus": "active", "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True}})
    insert, cleanup = _seed(client, docs)
    _run_seed(insert)
    try:
        r = client.get("/api/seller-catalog/" + slug)
        assert r.status_code == 200, r.text
        from motor.motor_asyncio import AsyncIOMotorClient

        async def after():
            c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
            try:
                return await c[DB_NAME]["users"].find_one({"_id": sid})
            finally:
                c.close()
        assert _run_seed(after) == user, "public GET mutated the seller document"
    finally:
        _run_seed(cleanup)
