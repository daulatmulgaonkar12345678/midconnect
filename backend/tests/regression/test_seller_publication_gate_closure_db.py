"""
Seller publication gate closure (disposable MongoDB only).

Phase 3.1 verification pass. Two focused groups:

1. City-SEO consumer: the product SEO route (`GET /api/products/{slug}/seo`,
   server.py `get_product_seo_data`) aggregates sellers with
   `sellerData.sellerStatus $in PUBLISHABLE_SELLER_STATUSES` plus
   `publishable_seller_match`. Each sellerStatus case is seeded and the public
   `sellerCount` / `listingCount` output is checked over HTTP. The Mongo
   aggregation is also evaluated directly so Python and Mongo agree.
2. Become-seller route: `POST /api/users/become-seller` is exercised through the
   real HTTP route with `require_auth` overridden to a stored user. The stored
   seller must have sellerStatus == "pending" and must not be publishable.

Runs only against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME. Skips when unset.
Each module drops only its own isolated database.
"""
import asyncio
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
from services import publication_eligibility as pe  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

GST_OK = {"verified": True, "status": "verified"}

# sellerStatus values the consumer must treat as publishable (exact allowlist).
PUBLISHABLE = {"active", "approved"}
# Every other value must fail closed: missing, null, pending, suspended, banned,
# rejected, blocked, and unknown/garbage strings.
FAIL_CLOSED = [
    ("missing", "__missing__"),
    ("null", None),
    ("pending", "pending"),
    ("suspended", "suspended"),
    ("banned", "banned"),
    ("rejected", "rejected"),
    ("unknown", "mystery"),
    ("empty_string", ""),
]


def _load_app(mongo_url: str, db_name: str):
    """Import a fresh copy of server.py bound to the given Mongo target."""
    os.environ["MONGO_URL"] = mongo_url
    os.environ["DB_NAME"] = db_name
    os.environ.setdefault("ENVIRONMENT", "test")
    for name in [m for m in sys.modules if m == "server" or m.startswith("server.")]:
        del sys.modules[name]
    import server  # noqa: WPS433 - deliberate import after env is set
    return server


def _drop_db(iso_name):
    from pymongo import MongoClient

    client = MongoClient(URL, serverSelectionTimeoutMS=5000)
    try:
        client.drop_database(iso_name)
    finally:
        client.close()


@pytest.fixture(scope="module")
def app_module():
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
        _drop_db(iso_name)


@pytest.fixture(scope="module")
def shared_client(app_module):
    with TestClient(app_module.app, raise_server_exceptions=False) as client:
        yield client


def _fastapi(app_module):
    from fastapi import FastAPI

    inner = app_module.app
    for _ in range(10):
        if isinstance(inner, FastAPI):
            return inner
        inner = getattr(inner, "app", None) or getattr(inner, "other_asgi_app", None)
    raise RuntimeError("FastAPI instance not found behind server.app")


# ---------------------------------------------------------------- consumer


def _seller_doc(tag, label, seller_status):
    doc = {
        "_id": ObjectId(), "tag": tag, "roles": ["seller"], "isSeller": True,
        "accountStatus": "active", "isActive": True, "gst": dict(GST_OK),
        "profile": {"city": "pune", "businessName": f"Co {label}"},
    }
    if seller_status != "__missing__":
        doc["sellerStatus"] = seller_status
    return doc


def _seed_product(tag, sellers):
    """One APPROVED, category-current product with one active listing per seller.
    Returns (product_id, slug, category_id, seller_ids)."""
    cat = ObjectId()
    pid = ObjectId()
    slug = f"gate-{tag}"
    return {
        "category": {"_id": cat, "tag": tag, "name": "Gate Cat", "seoVersion": 1},
        "product": {
            "_id": pid, "tag": tag, "name": "Gate Widget", "slug": slug, "isActive": True,
            "seoValidationStatus": "APPROVED", "categoryId": cat, "seoCategoryVersion": 1,
        },
        "listings": [
            {"_id": ObjectId(), "tag": tag, "productId": pid, "sellerId": s["_id"],
             "status": "active", "isActive": True, "pricingTiers": [], "moq": 1}
            for s in sellers
        ],
        "users": sellers,
        "product_id": pid,
        "slug": slug,
    }


async def _insert_seed(db, seed):
    await db.users.insert_many(seed["users"])
    await db.categories.insert_one(seed["category"])
    await db.products.insert_one(seed["product"])
    await db.sellerListings.insert_many(seed["listings"])


async def _cleanup_tag(db, tag):
    await db.users.delete_many({"tag": tag})
    await db.categories.delete_many({"tag": tag})
    await db.products.delete_many({"tag": tag})
    await db.sellerListings.delete_many({"tag": tag})


def _mongo_publishable_ids(db, seller_ids):
    """Evaluate the same consumer predicate the route uses, directly in Mongo."""
    async def go():
        rows = await db.users.aggregate([
            {"$match": {"_id": {"$in": seller_ids}}},
            {"$project": {"_id": 0, "seller": "$$ROOT"}},
            {"$match": {
                "seller.accountStatus": {"$ne": "deleted"},
                "seller.isActive": {"$ne": False},
                "seller.sellerStatus": {"$in": list(pe.PUBLISHABLE_SELLER_STATUSES)},
                **pe.publishable_seller_match("seller"),
            }},
            {"$project": {"id": "$seller._id"}},
        ]).to_list(None)
        return {r["id"] for r in rows}

    return go()


@pytest.fixture
def consumer_seed(app_module, shared_client):
    """Yields a factory that seeds one product whose sellers have the given statuses."""
    from motor.motor_asyncio import AsyncIOMotorClient

    made = []
    db_name = app_module.DB_NAME

    def make(status_values):
        tag = "gate-" + uuid.uuid4().hex[:8]
        sellers = [
            _seller_doc(tag, f"s{i}", status) for i, (_, status) in enumerate(status_values)
        ]
        seed = _seed_product(tag, sellers)

        async def insert():
            c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
            try:
                await _insert_seed(c[db_name], seed)
            finally:
                c.close()

        shared_client.portal.call(insert)
        made.append(tag)
        return seed

    yield make

    async def cleanup():
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            for tag in made:
                await _cleanup_tag(c[db_name], tag)
        finally:
            c.close()

    shared_client.portal.call(cleanup)


def _seo_payload(client, slug):
    resp = client.get(f"/api/products/{slug}/seo")
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.parametrize("label,status", [(l, s) for l, s in FAIL_CLOSED])
def test_consumer_fails_closed_for_non_publishable_status(consumer_seed, shared_client, label, status):
    seed = consumer_seed([(label, status)])
    # A product with no eligible seller must not expose SEO metadata (404), per the route.
    resp = shared_client.get(f"/api/products/{seed['slug']}/seo")
    assert resp.status_code == 404, f"{label}: expected fail-closed 404, got {resp.status_code}"


@pytest.mark.parametrize("status", sorted(PUBLISHABLE))
def test_consumer_admits_only_publishable_status(consumer_seed, shared_client, status):
    seed = consumer_seed([("publishable", status)])
    data = _seo_payload(shared_client, seed["slug"])
    assert data["sellerCount"] == 1, status
    assert data["listingCount"] == 1, status


def test_consumer_mixed_sellers_publishable_set_is_exact(app_module, consumer_seed, shared_client):
    """Hard check: the allowlist consumer admits exactly the two intended sellers out of
    the mixed set, evaluated by Mongo on the seeded seller documents."""
    from motor.motor_asyncio import AsyncIOMotorClient

    cases = [("ok_active", "active"), ("ok_approved", "approved")] + [
        (f"bad_{label}", status) for label, status in FAIL_CLOSED
    ]
    seed = consumer_seed(cases)
    sids = [s["_id"] for s in seed["users"]]
    db_name = app_module.DB_NAME

    async def go():
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            return await _mongo_publishable_ids(c[db_name], sids)
        finally:
            c.close()

    got = shared_client.portal.call(go)
    assert len(got) == 2, f"expected exactly 2 publishable sellers, got {len(got)}"
    admitted = {s["_id"]: s["sellerStatus"] for s in seed["users"] if s["_id"] in got}
    assert set(admitted.values()) == PUBLISHABLE


def test_public_seller_count_matches_publishable_sellers(consumer_seed, shared_client):
    cases = [("ok_active", "active"), ("ok_approved", "approved")] + [
        (f"bad_{label}", status) for label, status in FAIL_CLOSED
    ]
    seed = consumer_seed(cases)
    data = _seo_payload(shared_client, seed["slug"])
    assert data["sellerCount"] == 2
    assert data["listingCount"] == 2


def test_mongo_aggregation_agrees_with_python_predicate(app_module, shared_client):
    """Same match the route uses, evaluated by Mongo, must agree with the Python policy."""
    from motor.motor_asyncio import AsyncIOMotorClient

    tag = "gate-parity-" + uuid.uuid4().hex[:8]
    cases = [("publishable_" + s, s) for s in sorted(PUBLISHABLE)] + list(FAIL_CLOSED)
    sellers = [_seller_doc(tag, label, status) for label, status in cases]
    expected = {s["_id"]: pe.seller_is_publishable(s) for s in sellers}
    db_name = app_module.DB_NAME

    async def go():
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            db = c[db_name]
            await db.users.insert_many(sellers)
            return await _mongo_publishable_ids(db, [s["_id"] for s in sellers])
        finally:
            try:
                await db.users.delete_many({"tag": tag})
            finally:
                c.close()

    got = shared_client.portal.call(go)
    for sid, py in expected.items():
        assert (sid in got) is py, f"python/mongo disagree for seller {sid}: python={py}"
    # Positive set is exactly the intended publishable statuses.
    assert {s["_id"] for s in sellers if s.get("sellerStatus") in PUBLISHABLE} == got


# ---------------------------------------------------------------- become-seller


def test_become_seller_route_creates_pending_non_publishable_seller(app_module, shared_client):
    """POST /api/users/become-seller through HTTP, with auth overridden to a stored buyer."""
    from motor.motor_asyncio import AsyncIOMotorClient

    tag = "become-" + uuid.uuid4().hex[:8]
    user_id = ObjectId()
    buyer = {
        "_id": user_id, "tag": tag, "email": f"{tag}@example.invalid", "roles": ["buyer"],
        "isSeller": False, "accountStatus": "active", "isActive": True,
        "profile": {"city": "pune", "businessName": None},
    }
    db_name = app_module.DB_NAME

    async def seed():
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            await c[db_name].users.insert_one(dict(buyer))
        finally:
            c.close()

    async def read_back():
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            db = c[db_name]
            stored = await db.users.find_one({"_id": user_id})
            publishable = await _mongo_publishable_ids(db, [user_id])
            return stored, publishable
        finally:
            c.close()

    async def cleanup():
        c = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            await c[db_name].users.delete_many({"tag": tag})
        finally:
            c.close()

    shared_client.portal.call(seed)
    fastapi_app = _fastapi(app_module)
    dep = app_module.require_auth

    async def _override():
        return dict(buyer)

    fastapi_app.dependency_overrides[dep] = _override
    try:
        resp = shared_client.post(
            "/api/users/become-seller",
            json={
                "businessName": "Gate Traders",
                "gstNumber": "27AAAAA0000A1Z5",
                "state": "Maharashtra",
                "city": "Pune",
                "pincode": "411001",
            },
        )
        stored, publishable = shared_client.portal.call(read_back)
    finally:
        fastapi_app.dependency_overrides.pop(dep, None)
        shared_client.portal.call(cleanup)

    assert resp.status_code == 200, resp.text
    assert stored is not None
    assert stored["isSeller"] is True
    assert stored["sellerStatus"] == "pending"
    assert stored["gst"]["verified"] is False
    assert pe.seller_is_publishable(stored) is False
    assert publishable == set(), "a freshly created pending seller must not be publishable in Mongo"
