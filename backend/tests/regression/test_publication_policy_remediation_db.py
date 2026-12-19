"""
Publication policy remediation (disposable MongoDB only, 127.0.0.1:27117).

Exercises the REAL route handlers in server.py through httpx against an isolated
throwaway database. Covers the mandatory publication rules: GST-verified eligible
sellers only, SEO APPROVED products only, and at least one eligible active listing
before anything is publicly visible. Fail closed everywhere.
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

# Nominally eligible sellers must explicitly carry the canonical account fields
# (accountStatus == "active", isActive True); the policy fails closed without them.
# The public eligibility baseline: a seller satisfying all NINE public conditions.
# canLogin / profileComplete / email verification are deliberately NOT among them:
# they must never hide an already published product.
# VERIFIED differs only in its GST block; every other condition holds for both, so
# a test that seeds VERIFIED gets a publicly eligible seller.
_ELIGIBLE_ACCOUNT = {
    "accountStatus": "active", "isActive": True, "sellerStatus": "active",
    "status": "active", "canLogin": True, "deletedAt": None,
    "profileComplete": True, "isEmailVerified": True,
}
VERIFIED = {**_ELIGIBLE_ACCOUNT,
            "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True}}
UNVERIFIED = {**_ELIGIBLE_ACCOUNT,
              "gst": {"number": "27AAAAA0000A1Z5", "status": "pending", "verified": False}}
ACTIVE = {"status": "active", "isActive": True}


def _run(coro):
    return asyncio.run(coro)


async def _with_app(seed_fn, check_fn):
    """Run check_fn(client, ctx) against the real app on an isolated DB."""
    import httpx
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    # server.py builds its routers from `db` at import time, so the app must be
    # imported with MONGO_URL pointing at the disposable instance (not after).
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


async def _product(db, *, name, slug, seo="APPROVED", category=None, **extra):
    pid = ObjectId()
    # Publishable by default: a real category (integer seoVersion 1) and a stamp that matches.
    cat = category or ObjectId()
    if category is None:
        await db.categories.insert_one({"_id": cat, "name": name, "seoVersion": 1})
    doc = {
        "_id": pid, "name": name, "slug": slug, "categoryId": cat, "seoCategoryVersion": 1,
        "family": name, "variant": "V", "active": True, "isActive": True,
        # Genuinely approved by default: the approval names the stored SEO text,
        # so the publication gate is decided by seller/listing/category state only.
        "status": "active", "seoValidationStatus": seo, "description": name + " desc",
        "seoContentVersion": "cv1", "seoValidatedContentVersion": "cv1",
        "unit": "pcs", "categoryName": "Pumps", **extra,
    }
    await db.products.insert_one(doc)
    return pid, doc


async def _seller(db, **fields):
    sid = ObjectId()
    await db.users.insert_one({"_id": sid, "roles": ["seller"], "isSeller": True,
                               "profile": {"city": "pune", "businessName": "Acme"}, **fields})
    return sid


async def _listing(db, pid, sid, *, price=10, **extra):
    await db.sellerListings.insert_one({
        "productId": pid, "sellerId": sid, "status": "active", "isActive": True,
        "categoryName": "Pumps", "productName": "x", "city": "pune",
        "pricingTiers": [{"minQty": 1, "pricePerUnit": price}], "images": [],
        "createdAt": None, "updatedAt": None, **extra,
    })


# ---------------------------------------------------------- product-by-ID (17)

def test_product_by_id_rejects_product_without_eligible_seller_supply():
    slug = "orphan-" + uuid.uuid4().hex[:6]

    async def seed(db):
        pid, _ = await _product(db, name="Orphan Item", slug=slug)  # APPROVED, no listing
        return pid

    async def check(client, db, pid):
        r = await client.get(f"/api/products/{pid}")
        assert r.status_code == 404, r.text

    _run(_with_app(seed, check))


def test_product_by_id_serves_approved_product_with_eligible_listing():
    async def seed(db):
        sid = await _seller(db, **VERIFIED)
        pid, _ = await _product(db, name="Eligible Item", slug="eligible-item-x")
        await _listing(db, pid, sid)
        return pid

    async def check(client, db, pid):
        r = await client.get(f"/api/products/{pid}")
        assert r.status_code == 200, r.text

    _run(_with_app(seed, check))


def test_product_by_id_rejects_listing_from_unverified_seller():
    async def seed(db):
        sid = await _seller(db, **UNVERIFIED)  # active listing, unverified seller
        pid, _ = await _product(db, name="Unverified Supply", slug="unverified-supply-x")
        await _listing(db, pid, sid)
        return pid

    async def check(client, db, pid):
        r = await client.get(f"/api/products/{pid}")
        assert r.status_code == 404, r.text

    _run(_with_app(seed, check))


# ---------------------------------------------------- publication lifecycle (1-11)

@pytest.mark.parametrize("seller_fields,seo,product_active,expect_visible", [
    (UNVERIFIED, "APPROVED", True, False),                       # 2/3 unverified seller
    (VERIFIED, "APPROVED", True, True),                          # 4 eligible seller
    # A deleted product is hidden (productDeleted), an inactive one is not.
    (dict(VERIFIED, status="suspended"), "APPROVED", True, False),    # 5 suspended
    (dict(VERIFIED, isBanned=True), "APPROVED", True, False),         # 6 banned
    # SEO state is retired: PENDING/REJECTED must NOT hide a published product.
    (VERIFIED, "PENDING", True, True),                           # 7 PENDING SEO
    (VERIFIED, "REJECTED", True, True),                          # 8 REJECTED SEO
    # Product lifecycle is retired: an inactive product record still serves.
    (VERIFIED, "APPROVED", False, True),                         # 9 inactive product
])
def test_publication_matrix_on_product_by_id(seller_fields, seo, product_active, expect_visible):
    slug = "matrix-" + uuid.uuid4().hex[:6]

    async def seed(db):
        sid = await _seller(db, **seller_fields)
        pid, _ = await _product(db, name="Matrix Item", slug=slug, seo=seo, isActive=product_active,
                                active=product_active)
        await _listing(db, pid, sid)
        return pid

    async def check(client, db, pid):
        r = await client.get(f"/api/products/{pid}")
        assert (r.status_code == 200) is expect_visible, r.text[:200]

    _run(_with_app(seed, check))


def test_product_lifecycle_flags_only_deletion_hides_a_published_product():
    """isDeleted / deletedAt hide the product; isActive does not.

    Public visibility is the nine-condition seller rule plus an active listing,
    and the product record must not be deleted. A product that is merely inactive
    still serves.
    """
    async def seed(db):
        sid = await _seller(db, **VERIFIED)
        deleted, _ = await _product(db, name="Deleted Item", slug="deleted-item-x", isDeleted=True)
        await _listing(db, deleted, sid)
        soft, _ = await _product(db, name="Soft Deleted Item", slug="soft-deleted-item-x")
        await db.products.update_one({"_id": soft}, {"$set": {"deletedAt": "2026-01-01T00:00:00Z"}})
        await _listing(db, soft, sid)
        inactive, _ = await _product(db, name="Inactive Item", slug="inactive-item-x",
                                     isActive=False, active=False)
        await _listing(db, inactive, sid)
        return deleted, soft, inactive

    async def check(client, db, ctx):
        # A deleted product record is not public; the other lifecycle flags are not gates.
        for label, pid, expected in zip(("isDeleted", "deletedAt", "isActive"), ctx,
                                        (404, 404, 200)):
            r = await client.get(f"/api/products/{pid}")
            assert r.status_code == expected, f"{label}: {r.text[:200]}"

    _run(_with_app(seed, check))


# ------------------------------------------------------------- search (12, 14)

def test_search_excludes_products_without_eligible_seller():
    async def seed(db):
        good_seller = await _seller(db, **VERIFIED)
        bad_seller = await _seller(db, **UNVERIFIED)
        good, _ = await _product(db, name="Search Good", slug="search-good-x")
        bad, _ = await _product(db, name="Search Bad", slug="search-bad-x")
        await _listing(db, good, good_seller, price=12)
        await _listing(db, bad, bad_seller, price=1)
        return good, bad

    async def check(client, db, ctx):
        good, bad = ctx
        body = (await client.get("/api/products/search", params={"q": "Search"})).json()
        slugs = {x.get("slug") for x in body}
        assert "search-good-x" in slugs
        assert "search-bad-x" not in slugs

    _run(_with_app(seed, check))


def test_enterprise_search_engine_counts_only_eligible_sellers_and_prices():
    async def seed(db):
        eligible_a = await _seller(db, **VERIFIED)
        eligible_b = await _seller(db, **VERIFIED)
        unverified = await _seller(db, **UNVERIFIED)
        pid, _ = await _product(db, name="Count Widget", slug="count-widget-x")
        await _listing(db, pid, eligible_a, price=20)
        await _listing(db, pid, eligible_b, price=15)
        await _listing(db, pid, unverified, price=1)  # cheaper but ineligible
        return pid

    async def check(client, db, pid):
        from services.enterprise_search_engine import create_enterprise_search_engine
        engine = create_enterprise_search_engine(db)
        result = await engine.search_products("Count Widget")
        hit = next(p for p in result["products"] if p["slug"] == "count-widget-x")
        assert hit["sellerCount"] == 2, hit
        assert hit["minPrice"] == 15, hit

        listed = await engine._get_all_products(None, None, 50, 1)
        row = next(p for p in listed["products"] if p["slug"] == "count-widget-x")
        assert row["sellerCount"] == 2, row

    _run(_with_app(seed, check))


# ------------------------------------------------------------- autocomplete (13)

def test_autocomplete_suggestions_enforce_seller_eligibility():
    async def seed(db):
        good_seller = await _seller(db, **VERIFIED)
        bad_seller = await _seller(db, **UNVERIFIED)
        good, _ = await _product(db, name="Autocomplete Good", slug="autocomplete-good-x")
        bad, _ = await _product(db, name="Autocomplete Bad", slug="autocomplete-bad-x")
        await _listing(db, good, good_seller, productName="Autocomplete Good")
        await _listing(db, bad, bad_seller, productName="Autocomplete Bad")
        return good, bad

    async def check(client, db, ctx):
        # The module-level router is bound to the import-time DB, so build the same
        # router on the isolated test DB and call its real /autocomplete handler.
        import httpx
        from fastapi import FastAPI
        from routers.enterprise_search_router import create_enterprise_search_router
        app = FastAPI()
        app.include_router(create_enterprise_search_router(db), prefix="/api")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            r = await c.get("/api/search/autocomplete", params={"q": "Autocomplete"})
        assert r.status_code == 200, r.text
        texts = [s.get("text") for s in r.json().get("suggestions", [])]
        # Product suggestions only: the fixture also creates a category named after each
        # product, so a category suggestion matching the same word is correct behaviour.
        product_texts = [s.get("text") for s in r.json().get("suggestions", [])
                         if s.get("type") == "product"]
        assert "Autocomplete Good" in product_texts, texts
        assert "Autocomplete Bad" not in product_texts, texts

    _run(_with_app(seed, check))


# --------------------------------------------------------- similar products (16)

def test_similar_products_exclude_ineligible_products():
    async def seed(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "Similar Pumps", "seoVersion": 1})
        sid = await _seller(db, **VERIFIED)
        bad_sid = await _seller(db, **UNVERIFIED)
        anchor, _ = await _product(db, name="Anchor Pump", slug="anchor-pump-x", category=cat)
        ok, _ = await _product(db, name="Similar Ok", slug="similar-ok-x", category=cat)
        unverified, _ = await _product(db, name="Similar Unverified", slug="similar-unverified-x",
                                       category=cat)
        pending, _ = await _product(db, name="Similar Pending", slug="similar-pending-x",
                                    category=cat, seo="PENDING")
        await _listing(db, anchor, sid)
        await _listing(db, ok, sid)
        await _listing(db, unverified, bad_sid)
        await _listing(db, pending, sid)
        return anchor

    async def check(client, db, anchor):
        r = await client.get("/api/products/anchor-pump-x/seo")
        assert r.status_code == 200, r.text
        urls = [x.get("url", "") for x in r.json().get("internalLinks", {}).get("similarProducts", [])]
        slugs = {u.rsplit("/products/", 1)[-1] for u in urls}
        assert "similar-ok-x" in slugs
        # Unverified GST still excludes (condition 1) ...
        assert "similar-unverified-x" not in slugs
        # ... but a PENDING SEO status no longer does.
        assert "similar-pending-x" in slugs

    _run(_with_app(seed, check))


# -------------------------------------------------------------- JSON-LD (18)

def test_product_seo_jsonld_excludes_unverified_sellers():
    async def seed(db):
        good = await _seller(db, **VERIFIED)
        bad = await _seller(db, **UNVERIFIED)
        bad_suspended = await _seller(db, **dict(VERIFIED, status="suspended"))
        pid, _ = await _product(db, name="Jsonld Pump", slug="jsonld-pump-x")
        await _listing(db, pid, good, price=30)
        await _listing(db, pid, bad, price=1)
        await _listing(db, pid, bad_suspended, price=2)
        return pid

    async def check(client, db, pid):
        r = await client.get("/api/products/jsonld-pump-x/seo")
        assert r.status_code == 200, r.text
        body = r.json()
        # Two GST-verified sellers are seeded, but only one is publicly eligible: the
        # suspended seller fails condition 9. The unverified seller fails 2-4.
        assert body.get("sellerCount") == 1, body.get("sellerCount")
        flat = r.text
        assert '"price": 1' not in flat and '"price":1' not in flat
        assert '"price": 2' not in flat and '"price":2' not in flat, "the blocked seller's offer must be absent"
        assert '"price": 30' in flat or '"price":30' in flat

    _run(_with_app(seed, check))


# --------------------------------------------------------- admin update race (20)

def test_admin_update_to_seo_relevant_field_sets_pending_before_enqueue():
    from services import seo_refresh_queue as q
    from unittest.mock import patch

    async def seed(db):
        sid = await _seller(db, **VERIFIED)
        pid, _ = await _product(db, name="Race Pump", slug="race-pump-x")
        await _listing(db, pid, sid)
        return pid

    async def check(client, db, pid):
        seen_at_enqueue = {}
        orig = q.SEORefreshQueue.enqueue

        async def spy(self, entity_type, entity_id, event_type, **kw):
            doc = await db.products.find_one({"_id": ObjectId(entity_id)})
            seen_at_enqueue["status"] = doc.get("seoValidationStatus")
            return await orig(self, entity_type, entity_id, event_type, **kw)

        from services import seo_refresh_queue as qq
        with patch.object(qq.SEORefreshQueue, "enqueue", spy):
            # Admin auth is overridden in the app dependency tests; call the handler directly.
            import server
            from fastapi import FastAPI
            overrides = server._fastapi_app.dependency_overrides
            admin_dep = server.require_admin
            overrides[admin_dep] = lambda: {"_id": ObjectId(), "email": "a@x"}
            try:
                r = await client.patch(f"/api/admin/products/{pid}", json={"description": "changed text"})
            finally:
                overrides.pop(admin_dep, None)
        assert r.status_code == 200, r.text
        assert seen_at_enqueue.get("status") == "PENDING", seen_at_enqueue
        doc = await db.products.find_one({"_id": pid})
        assert doc["seoValidationStatus"] == "PENDING"

    _run(_with_app(seed, check))


def test_manual_seo_is_not_regenerated_by_admin_update():
    async def seed(db):
        sid = await _seller(db, **VERIFIED)
        pid, _ = await _product(db, name="Manual Pump", slug="manual-pump-x",
                                seoManuallyEdited=True, seoTitle="MY CUSTOM TITLE")
        await _listing(db, pid, sid)
        return pid

    async def check(client, db, pid):
        import server
        admin_dep = server.require_admin
        server._fastapi_app.dependency_overrides[admin_dep] = lambda: {"_id": ObjectId(), "email": "a@x"}
        try:
            r = await client.patch(f"/api/admin/products/{pid}", json={"name": "Manual Pump Renamed"})
        finally:
            server._fastapi_app.dependency_overrides.pop(admin_dep, None)
        assert r.status_code == 200, r.text
        doc = await db.products.find_one({"_id": pid})
        assert doc["seoTitle"] == "MY CUSTOM TITLE", "manual SEO was overwritten"

    _run(_with_app(seed, check))


# --------------------------------------------------- SEO content vs validator (21)

def test_generated_seo_satisfies_current_validation_rules():
    from services.seo_service import seo_service
    from services.seo_content_validation import validate_product_seo

    cases = [
        ("VFD", "VFD, PLC, HMI & Control Equipments"),
        ("Safety Hand Gloves", "Safety Products"),
        ("Steel Pipe", "Pipes & Fittings"),
        ("ABB Contactor", "Electrical Equipment & Supplies"),
        ("PLC", "Cleaning products"),
        ("Gate Valve 2 inch", None),
    ]
    for name, category in cases:
        title = seo_service.generate_seo_title(name, category)
        description = seo_service.generate_seo_description(name, category, 0)
        content = seo_service.generate_seo_content(
            name, category, {"power": "1.5kW"}, f"{name} for industrial use.", 0, []
        )
        status, errors = validate_product_seo(
            {"name": name}, seo_title=title, seo_description=description, seo_content=content
        )
        assert status == "APPROVED", (name, category, errors)


# ------------------------------------------------- GST parity, Python vs Mongo (21)

_GST_CASES = [
    # The full public seller eligibility rule, one condition at a time. Every row
    # starts from VERIFIED (all nine conditions hold) and breaks exactly one.
    (VERIFIED, True),                                              # baseline
    (dict(VERIFIED, roles=[]), False),                             # 1 role
    (dict(VERIFIED, gst={"number": "27AAAAA0000A1Z5", "status": "verified", "verified": False}), False),   # 2 gst.verified
    (dict(VERIFIED, gst={"status": "verified", "verified": True}), False),                                  # 3 gst.number missing
    (dict(VERIFIED, gst={"number": 27, "status": "verified", "verified": True}), False),                  # 3 gst.number not a string
    (dict(VERIFIED, gst={"number": "27AAAAA0000A1Z5", "status": "pending", "verified": True}), False),     # 4 gst.status
    (dict(VERIFIED, gst={"number": "27AAAAA0000A1Z5", "verified": True}), False),                          # 4 gst.status missing
    (dict(VERIFIED, gst={"number": "27AAAAA0000A1Z5", "status": "verified", "verified": "true"}), False),  # 2 string never authorises
    (dict(VERIFIED, status="pending"), False),                    # 5 status
    (dict(VERIFIED, accountStatus="inactive"), False),            # 6 accountStatus
    (dict(VERIFIED, isActive=False), False),                       # 7 isActive
    (dict(VERIFIED, deletedAt="2026-01-01T00:00:00Z"), False),     # 8 deletedAt
    (dict(VERIFIED, isBanned=True), False),                        # 9 isBanned
    (dict(VERIFIED, isSuspended=True), False),                     # 9 isSuspended
    (dict(VERIFIED, status="suspended"), False),                   # 9 suspended
    (dict(VERIFIED, status="banned"), False),                      # 9 banned
    # sellerStatus is deliberately NOT read by the public rule.
    (dict(VERIFIED, sellerStatus="pending"), True),
    (dict(VERIFIED, sellerStatus=None), True),
    # Neither is email verification: the older email spelling is irrelevant too.
    (dict(VERIFIED, isEmailVerified=None, emailVerified=True), True),
    (dict(VERIFIED, isEmailVerified=True), True),
]


# Fields that must NOT hide an otherwise eligible seller. Asserted separately so
# the parity table above stays about conditions that do.
_NON_GATING_CASES = [
    (dict(VERIFIED, isEmailVerified=False, emailVerified=False), True),   # email never hides
    (dict(VERIFIED, canLogin=False), True),                               # canLogin
    (dict(VERIFIED, canLogin=None), True),                                # canLogin missing
    (dict(VERIFIED, profileComplete=False), True),                        # profile
    (dict(VERIFIED, profileComplete=None), True),                         # profile missing
]


@pytest.mark.parametrize("seller_fields,expected", _NON_GATING_CASES)
def test_non_gating_fields_do_not_hide_python_or_mongo(seller_fields, expected):
    """Email, canLogin and profile state never hide an eligible seller.

    Both the Python predicate and the Mongo twin must agree that these are not
    visibility conditions.
    """
    from services.publication_eligibility import publishable_seller_match, seller_is_publicly_visible

    async def seed(db):
        return await _seller(db, **seller_fields)

    async def check(client, db, sid):
        doc = await db.users.find_one({"_id": sid})
        assert seller_is_publicly_visible(doc) is expected
        wrapped = await db.users.aggregate([
            {"$match": {"_id": sid}},
            {"$project": {"_id": 0, "seller": "$$ROOT"}},
            {"$match": publishable_seller_match("seller")},
        ]).to_list(None)
        assert (len(wrapped) == 1) is expected, wrapped

    _run(_with_app(seed, check))


@pytest.mark.parametrize("seller_fields,expected", _GST_CASES)
def test_gst_parity_python_and_mongo_agree(seller_fields, expected):
    """The public Python predicate and the Mongo twin agree on every condition."""
    from services.publication_eligibility import publishable_seller_match, seller_is_publicly_visible

    async def seed(db):
        return await _seller(db, **seller_fields)

    async def check(client, db, sid):
        doc = await db.users.find_one({"_id": sid})
        assert seller_is_publicly_visible(doc) is expected
        # Evaluate the real Mongo helper: wrap the seller under "seller" and match.
        wrapped = await db.users.aggregate([
            {"$match": {"_id": sid}},
            {"$project": {"_id": 0, "seller": "$$ROOT"}},
            {"$match": publishable_seller_match("seller")},
        ]).to_list(None)
        assert (len(wrapped) == 1) is expected, wrapped

    _run(_with_app(seed, check))


def test_governance_flags_deny_visibility_and_authorization_alike():
    """The public and authorization predicates both reject a blocked account.

    They remain separate predicates with separate reasons, but a blocked seller
    is excluded from both.
    """
    from services.publication_eligibility import seller_is_publishable, seller_is_publicly_visible

    async def seed(db):
        return await _seller(db, **dict(VERIFIED, status="suspended", isBanned=True))

    async def check(client, db, sid):
        doc = await db.users.find_one({"_id": sid})
        # Public visibility: condition 9 (no governance block) fails.
        assert seller_is_publicly_visible(doc) is False
        # Authorization: the governance flags still deny seller privileges.
        assert seller_is_publishable(doc) is False

    _run(_with_app(seed, check))


# ------------------------------------------- SEO listing aggregation (22)

def test_seo_aggregation_counts_only_eligible_active_listings():
    async def seed(db):
        good = await _seller(db, **VERIFIED)
        unverified = await _seller(db, **UNVERIFIED)
        suspended = await _seller(db, **dict(VERIFIED, status="suspended"))
        pid, _ = await _product(db, name="Agg Pump", slug="agg-pump-x")
        await _listing(db, pid, good, price=40, moq=5, city="pune")
        await _listing(db, pid, good, price=1, isActive=False, city="pune")     # inactive listing
        await _listing(db, pid, unverified, price=2, city="delhi")
        await _listing(db, pid, suspended, price=3, city="pune")
        return pid

    async def check(client, db, pid):
        r = await client.get("/api/products/agg-pump-x/seo")
        assert r.status_code == 200, r.text
        body = r.json()
        # Only the healthy seller is publicly eligible: the suspended one fails
        # condition 9, the unverified one fails 2-4. One listing counts.
        assert body["sellerCount"] == 1, body
        # listingCount is the public ELIGIBLE active listing count (1: the healthy
        # seller's). The isActive False listing, the unverified seller's and the
        # blocked seller's listing are all excluded.
        assert body["listingCount"] == 1, body
        # totalActiveListingCount (which would be 3 here: every active listing
        # regardless of seller GST) is internal diagnostic data and is no longer
        # part of the public SEO payload.
        assert "totalActiveListingCount" not in body, body
        assert body["minPrice"] == 40 and body["maxPrice"] == 40, body
        assert body["minMoq"] == 5, body
        # Only the eligible seller's listing is in pune.
        assert body["availableCities"] == ["pune"], body
        assert set(body["sellersByCity"].keys()) == {"pune"}, body["sellersByCity"]
        assert body["sellersByCity"]["pune"] and len(body["sellersByCity"]["pune"]) == 1, body["sellersByCity"]
        assert {s["lowestPrice"] for s in body["sellersByCity"]["pune"]} == {40}
        # The unverified seller's city must not reach structured public fields.
        assert "delhi" not in body["availableCities"]
        assert "delhi" not in body["sellersByCity"]
        assert body["minPrice"] != 2, body["minPrice"]
        # JSON-LD offers carry the eligible seller's price, never a blocked or
        # unverified seller's.
        offers = str(body.get("jsonLd", {}))
        assert "40" in offers, offers[:200]
        assert "'price': 2" not in offers and "'price':2" not in offers, offers[:300]
        assert "'price': 3" not in offers and "'price':3" not in offers, offers[:300]

    _run(_with_app(seed, check))


# ------------------------------------------------ product visibility matrix (23)

@pytest.mark.parametrize("seo,seller_fields,product_extra,visible", [
    ("APPROVED", VERIFIED, {}, True),
    ("PENDING", VERIFIED, {}, True),                               # SEO state is retired
    ("REJECTED", VERIFIED, {}, True),
    (None, VERIFIED, {}, True),                                    # missing SEO status
    ("APPROVED", UNVERIFIED, {}, False),                           # condition 1 fails
    ("APPROVED", VERIFIED, {"isDeleted": True}, False),           # deleted products are hidden
    ("APPROVED", VERIFIED, {"deletedAt": "2026-01-01"}, False),
    ("APPROVED", VERIFIED, {"isActive": False}, True),
])
def test_product_visibility_matrix_public_detail(seo, seller_fields, product_extra, visible):
    slug = "vis-" + uuid.uuid4().hex[:6]

    async def seed(db):
        sid = await _seller(db, **seller_fields)
        extra = dict(product_extra)
        kwargs = {"seo": seo} if seo is not None else {}
        pid, doc = await _product(db, name="Vis Pump", slug=slug, **kwargs, **extra)
        if seo is None:
            await db.products.update_one({"_id": pid}, {"$unset": {"seoValidationStatus": ""}})
        await _listing(db, pid, sid)
        return pid

    async def check(client, db, pid):
        r = await client.get(f"/api/products/{pid}")
        assert (r.status_code == 200) is visible, (r.status_code, r.text[:200])

    _run(_with_app(seed, check))
