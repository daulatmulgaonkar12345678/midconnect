"""
PR #1 publication-policy coverage gaps (disposable MongoDB only, 127.0.0.1:27117).

Covers, through the real GET /api/products route:
  1. GST authority: only gst.verified === true authorizes; the legacy
gst.status == "verified" text is descriptive and never authorizes
     (publication_eligibility.seller_gst_is_verified; Phase-1 audit).
  2. Missing sellerStatus does NOT fail closed: sellerStatus is governance, not
     public visibility, so the seller's product, supplier count and price are kept.
  3. A stale seoCategoryVersion does NOT exclude a product: the category SEO
     version is reported, never enforced on the public product list.

Nothing here re-implements policy: expected outcomes are derived from the rule
text in publication_eligibility.py and seo_category_events.py.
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

SLUG = "gap-closure-pump-supplier-india"


def _run(coro):
    return asyncio.run(coro)


async def _seed_seller(db, gst, seller_status=None, status="active"):
    sid = ObjectId()
    doc = {
        "_id": sid, "roles": ["seller"], "isSeller": True, "email": f"{sid}@test.local",
        "gst": gst, "profile": {"city": "pune"}, "status": status, "accountStatus": "active",
        "isActive": True,
        "canLogin": True, "deletedAt": None, "profileComplete": True, "isEmailVerified": True}
    if seller_status is not None:
        doc["sellerStatus"] = seller_status
    await db.users.insert_one(doc)
    return sid


async def _seed_category(db, seo_version=1):
    cat = ObjectId()
    await db.categories.insert_one({"_id": cat, "name": "Pumps", "seoVersion": seo_version})
    return cat


async def _seed_product(db, cat, slug, seo_category_version=1, name="Gap Pump"):
    pid = ObjectId()
    await db.products.insert_one({
        "_id": pid, "name": name, "slug": slug, "categoryId": cat,
        "family": "Pump", "variant": "Centrifugal", "active": True, "isActive": True,
        "status": "active", "description": "centrifugal pump", "unit": "pcs",
        "seoValidationStatus": "APPROVED", "seoContentVersion": "cv1", "seoValidatedContentVersion": "cv1", "seoCategoryVersion": seo_category_version,
    })
    return pid


async def _seed_listing(db, seller, product, cat, price):
    await db.sellerListings.insert_one({
        "status": "active", "isActive": True, "productId": product, "sellerId": seller,
        "categoryId": cat, "categoryName": "Pumps", "productName": "Gap Pump",
        "city": "pune", "pricingTiers": [{"minQty": 1, "pricePerUnit": price}],
        "images": [], "createdAt": None, "updatedAt": None,
    })


async def _with_app(seed_fn, check_fn):
    """Run check_fn(client, db, ids) against the real app with an isolated DB."""
    import httpx
    from bson import ObjectId as _OID  # noqa: F401
    from motor.motor_asyncio import AsyncIOMotorClient
    # Capture originals before any mutation so cleanup can restore them exactly.
    _ENV_KEYS = ("MONGO_URL", "DB_NAME", "ENVIRONMENT")
    _saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
    # Snapshot every server module entry present before this helper runs.
    saved_modules = {
        name: mod for name, mod in sys.modules.items()
        if name == "server" or name.startswith("server.")
    }
    mongo = None
    iso_name = None
    _UNSET = object()
    saved = _UNSET
    server = None
    try:
        os.environ["MONGO_URL"] = URL
        os.environ["DB_NAME"] = DB_NAME
        os.environ["ENVIRONMENT"] = "test"
        for _name in list(saved_modules):
            del sys.modules[_name]
        import server

        iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, iso_name)
        mongo = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        db = mongo[iso_name]
        saved = server.db
        server.db = db
        ids = await seed_fn(db)
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await check_fn(client, db, ids)
    finally:
        try:
            if server is not None and saved is not _UNSET:
                server.db = saved
            if mongo is not None:
                try:
                    if iso_name is not None:
                        await mongo.drop_database(iso_name)
                finally:
                    mongo.close()
        finally:
            # Keep the imported server tree in sys.modules so existing tests can read it
            # after the helper returns. Only the env is restored here; server.db was
            # restored above, including when its original value was None.
            for k, v in _saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def _items(resp):
    body = resp.json()
    return body if isinstance(body, list) else body.get("products", body.get("items", []))


def _card(items, pid):
    return next((p for p in items if str(p.get("_id") or p.get("id")) == str(pid)), None)


# ---------------- 1. GST authority: users.gst.verified is Boolean True ----------------

@pytest.mark.parametrize("gst, expect_visible", [
    ({"status": "verified"}, False),                     # legacy status alone: descriptive, never authorizes
    ({"status": "verified", "verified": False}, False),   # an explicit False always wins over the status text
    ({"status": "pending", "verified": False}, False),    # neither representation
    ({"verified": False}, False),                        # flag explicitly false, no status
    ({"verified": True}, False),                         # verified but no number/status
    ({"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True}, True),
])
def test_gst_fallback_matches_publication_predicate(gst, expect_visible):
    """/products must agree with seller_gst_is_verified: gst.verified Boolean True.

    `gst.status` is descriptive only (UdyogConnect_Architecture_Audit_Phase1,
    "status is descriptive only; code that tests gst.status would wrongly
    authorize"). A status text therefore neither authorizes publication nor
    overrides an explicit verified=False.
    """
    async def seed(db):
        cat = await _seed_category(db)
        seller = await _seed_seller(db, gst=gst, seller_status="approved")
        product = await _seed_product(db, cat, SLUG)
        await _seed_listing(db, seller, product, cat, price=42)
        return {"product": product}

    async def check(client, db, ids):
        resp = await client.get("/api/products")
        assert resp.status_code == 200
        card = _card(_items(resp), ids["product"])
        if expect_visible:
            assert card is not None, f"gst={gst} must be publishable"
            assert card["sellerCount"] == 1
            assert card["minPrice"] == 42
        else:
            assert card is None, f"gst={gst} must not be publishable"

    _run(_with_app(seed, check))


# ---------------- 2. Missing sellerStatus fails closed ----------------

def test_missing_seller_status_does_not_restrict_products_counts_or_prices():
    """Verified GST but no sellerStatus field: the seller publishes normally.

    ``sellerStatus`` is a governance field, not a public visibility condition, so a
    seller without it contributes its product, its supplier count and its price.
    """
    async def seed(db):
        cat = await _seed_category(db)
        approved = await _seed_seller(db, gst={"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True}, seller_status="approved")
        missing = await _seed_seller(db, gst={"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True}, seller_status=None)
        shared = await _seed_product(db, cat, SLUG, name="Shared Pump")
        await _seed_listing(db, approved, shared, cat, price=42)
        await _seed_listing(db, missing, shared, cat, price=1)
        only_missing = await _seed_product(db, cat, SLUG + "-solo", name="Solo Pump")
        await _seed_listing(db, missing, only_missing, cat, price=5)
        return {"shared": shared, "solo": only_missing}

    async def check(client, db, ids):
        resp = await client.get("/api/products")
        assert resp.status_code == 200
        items = _items(resp)
        card = _card(items, ids["shared"])
        assert card is not None, "approved seller's product must show"
        assert card["sellerCount"] == 2, "a seller without sellerStatus still counts as a supplier"
        assert card["minPrice"] == 1, "the sellerStatus-less seller's price still sets the minimum"
        solo = _card(items, ids["solo"])
        assert solo is not None, "a product published only by a sellerStatus-less seller is public"
        assert solo["minPrice"] == 5

    _run(_with_app(seed, check))


# ---------------- 3. Stale seoCategoryVersion ----------------

def test_stale_category_version_does_not_restrict_products():
    """Product stamped with seoCategoryVersion 1 while the category is now at 2.

    The category SEO version is a reporting field; both products must be public.
    """
    async def seed(db):
        cat = await _seed_category(db, seo_version=2)
        seller = await _seed_seller(db, gst={"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True}, seller_status="approved")
        stale = await _seed_product(db, cat, SLUG, seo_category_version=1, name="Stale Pump")
        current = await _seed_product(db, cat, SLUG + "-current", seo_category_version=2, name="Current Pump")
        await _seed_listing(db, seller, stale, cat, price=42)
        await _seed_listing(db, seller, current, cat, price=43)
        return {"stale": stale, "current": current}

    async def check(client, db, ids):
        resp = await client.get("/api/products")
        assert resp.status_code == 200
        items = _items(resp)
        assert _card(items, ids["stale"]) is not None, "a stale seoCategoryVersion must not hide a product"
        assert _card(items, ids["current"]) is not None, "current seoCategoryVersion stays public"

    _run(_with_app(seed, check))


# ---------------- 4. Cleanup and failure-path isolation ----------------

def _env_snapshot():
    return {k: os.environ.get(k) for k in ("MONGO_URL", "DB_NAME", "ENVIRONMENT")}


@pytest.mark.parametrize("preset_none", [False, True], ids=["original-as-imported", "original-none"])
def test_env_and_server_db_restored_when_seeding_raises(monkeypatch, preset_none):
    """A seed failure must restore MONGO_URL/DB_NAME/ENVIRONMENT exactly and put the
    original server.db back, including when the original value is None."""
    module = sys.modules[__name__]
    real_validate = module.validate_test_target
    seen = {}

    def capturing_validate(url, name):
        # Runs after server is imported and before the helper saves server.db.
        srv = sys.modules["server"]
        if preset_none:
            srv.db = None
        seen["original"] = srv.db
        real_validate(url, name)

    monkeypatch.setattr(module, "validate_test_target", capturing_validate)
    before = _env_snapshot()
    seen_during_seed = {}

    async def seed(db):
        seen_during_seed["db"] = sys.modules["server"].db
        raise RuntimeError("seed boom")

    async def check(client, db, ids):
        raise AssertionError("check must not run after a failed seed")

    with pytest.raises(RuntimeError, match="seed boom"):
        _run(_with_app(seed, check))

    assert seen_during_seed["db"] is not seen["original"], "seed must run against the isolated db"
    assert _env_snapshot() == before
    assert sys.modules["server"].db is seen["original"], "original server.db must be restored"


def test_env_and_server_db_restored_when_check_raises():
    before = _env_snapshot()
    captured = {}

    async def seed(db):
        captured["db"] = db
        return {}

    async def check(client, db, ids):
        raise AssertionError("check boom")

    with pytest.raises(AssertionError, match="check boom"):
        _run(_with_app(seed, check))
    assert _env_snapshot() == before
    server = sys.modules["server"]
    assert server.db is not captured["db"], "isolated database must not stay bound to server.db"


def test_client_closed_and_env_restored_when_database_drop_fails(monkeypatch):
    import motor.motor_asyncio as motor_aio

    real_client = motor_aio.AsyncIOMotorClient
    events = {"closed": False, "drop_attempted": False}

    class DropFailingClient:
        def __init__(self, *args, **kwargs):
            self._client = real_client(*args, **kwargs)

        def __getitem__(self, name):
            return self._client[name]

        async def drop_database(self, name):
            events["drop_attempted"] = True
            raise RuntimeError("drop boom")

        def close(self):
            events["closed"] = True
            self._client.close()

    monkeypatch.setattr(motor_aio, "AsyncIOMotorClient", DropFailingClient)
    before = _env_snapshot()

    async def seed(db):
        return {}

    async def check(client, db, ids):
        return None

    with pytest.raises(RuntimeError, match="drop boom"):
        _run(_with_app(seed, check))
    assert events["drop_attempted"] is True
    assert events["closed"] is True, "client must be closed even when drop_database fails"
    assert _env_snapshot() == before
