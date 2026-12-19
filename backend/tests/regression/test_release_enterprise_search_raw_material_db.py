"""Release regression: enterprise search, raw-material discovery, health report.

Closes the remaining route-level visibility gaps of the public release:

* enterprise search (main, standard geo, geo-near and therefore the city, state
  and Pan-India fallbacks) must apply the SHARED policy - the product deletion
  filter and the nine public seller conditions - and must apply it BEFORE
  sorting and pagination, so ``hasMore`` and the total describe eligible
  results;
* raw-material discovery must exclude soft-deleted products, products with no
  eligible active listing, and ineligible sellers, while the raw-material
  category endpoint keeps its existing contract;
* ``publication_decision.health_report`` must describe the full policy and must
  not write.

Every case here also asserts SEO independence implicitly: the seeded products
carry no ``seoValidationStatus`` and no ``seoCategoryVersion`` at all, which is
the production shape that must stay visible.

Disposable MongoDB only (PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME).
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timezone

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


@pytest.fixture(autouse=True)
def _clear_search_cache():
    """The search result cache is process-global and keyed by query+filters only.

    Without this, a result cached by one test's throwaway database is served to
    the next test that issues the same query, which hides a real regression
    behind a stale hit.
    """
    from services.enterprise_search_service import _search_cache

    _search_cache.clear()
    yield
    _search_cache.clear()


def _run(coro):
    return asyncio.run(coro)


def _iso_name():
    # The guard allows only a 4-12 char lowercase alphanumeric suffix.
    return DB_NAME + "_" + uuid.uuid4().hex[:8]


class _Db:
    """Isolated throwaway database for one test, dropped on exit."""

    def __init__(self):
        from motor.motor_asyncio import AsyncIOMotorClient
        self.name = _iso_name()
        validate_test_target(URL, self.name)
        self._client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        self.db = self._client[self.name]

    async def aclose(self):
        try:
            await self._client.drop_database(self.name)
        finally:
            self._client.close()


# --------------------------------------------------------------- seeding

async def _seller(db, **overrides):
    sid = ObjectId()
    doc = {"_id": sid, **NINE_CONDITIONS, "businessName": "Seller " + uuid.uuid4().hex[:4]}
    doc.update(overrides)
    await db.users.insert_one(doc)
    return sid


async def _product(db, name, **extra):
    pid = ObjectId()
    # No SEO fields at all: the shape that must remain publicly visible.
    doc = {"_id": pid, "name": name, "slug": "p-" + uuid.uuid4().hex[:8], "isActive": True}
    doc.update(extra)
    await db.products.insert_one(doc)
    return pid


async def _listing(db, pid, sid, *, status="active", is_active=True, **extra):
    lid = ObjectId()
    doc = {"_id": lid, "productId": pid, "sellerId": sid, "status": status,
           "isActive": is_active, "minPrice": 10}
    doc.update(extra)
    await db.sellerListings.insert_one(doc)
    return lid


def _names(result):
    return sorted(x.get("productName") or x.get("name") or "" for x in result["listings"])


# =========================================================== enterprise search

def test_search_returns_only_eligible_products():
    async def scenario():
        h = _Db()
        try:
            db = h.db
            good = await _seller(db)
            bad_gst = await _seller(db, gst={"number": "27AAAAA0000A1Z5", "status": "pending", "verified": False})

            live = await _product(db, "Live")
            is_deleted = await _product(db, "SoftDeleted", isDeleted=True)
            has_deleted_at = await _product(db, "DeletedAt", deletedAt=datetime.now(timezone.utc))

            await _listing(db, live, good)
            await _listing(db, is_deleted, good)          # deleted product, eligible seller
            await _listing(db, has_deleted_at, good)      # deletedAt product
            await _listing(db, live, bad_gst)             # ineligible seller
            await _listing(db, live, good, status="inactive", is_active=False)  # draft

            from services.enterprise_search_service import EnterpriseSearchService
            result = await EnterpriseSearchService(db).search("", limit=20, page=1)
            assert _names(result) == ["Live"], _names(result)
        finally:
            await h.aclose()
    _run(scenario())


def test_search_keeps_product_visible_on_second_eligible_seller():
    """One eligible seller among several is sufficient (multi-seller rule)."""
    async def scenario():
        h = _Db()
        try:
            db = h.db
            good = await _seller(db)
            bad = await _seller(db, gst={"number": "27AAAAA0000A1Z5", "status": "rejected", "verified": False})
            pid = await _product(db, "Shared")
            await _listing(db, pid, bad)
            await _listing(db, pid, good)

            from services.enterprise_search_service import EnterpriseSearchService
            result = await EnterpriseSearchService(db).search("", limit=20, page=1)
            assert _names(result) == ["Shared"], _names(result)
        finally:
            await h.aclose()
    _run(scenario())


def test_search_paginates_after_eligibility():
    """Pagination must not starve a page with listings that cannot be shown."""
    async def scenario():
        h = _Db()
        try:
            db = h.db
            good = await _seller(db)
            bad = await _seller(db, gst={"number": "27AAAAA0000A1Z5", "status": "pending", "verified": False})

            # Ten ineligible listings sort first (higher price), then two eligible.
            for i in range(10):
                pid = await _product(db, f"Ineligible {i}")
                await _listing(db, pid, bad, minPrice=100 + i)
            for i in range(2):
                pid = await _product(db, f"Eligible {i}")
                await _listing(db, pid, good, minPrice=1 + i)

            from services.enterprise_search_service import EnterpriseSearchService
            svc = EnterpriseSearchService(db)
            page1 = await svc.search("", limit=2, page=1, sort_by="price_asc")
            page2 = await svc.search("", limit=2, page=2, sort_by="price_asc")
            assert _names(page1) == ["Eligible 0", "Eligible 1"], _names(page1)
            assert page1["hasMore"] is False, page1
            assert page2["listings"] == [], page2
        finally:
            await h.aclose()
    _run(scenario())


def test_geo_and_geo_near_apply_the_same_policy():
    async def scenario():
        h = _Db()
        try:
            db = h.db
            good = await _seller(db)
            bad = await _seller(db, gst={"number": "27AAAAA0000A1Z5", "status": "pending", "verified": False})
            coords = {"type": "Point", "coordinates": [73.85, 18.52]}

            live = await _product(db, "Live")
            dead = await _product(db, "Dead", isDeleted=True)
            await _listing(db, live, good, city="Pune", state="Maharashtra", coordinates=coords)
            await _listing(db, dead, good, city="Pune", state="Maharashtra", coordinates=coords)
            await _listing(db, live, bad, city="Pune", state="Maharashtra", coordinates=coords)

            try:
                await db.sellerListings.create_index([("coordinates", "2dsphere")])
            except Exception:
                pass

            from services.enterprise_search_service import EnterpriseSearchService
            svc = EnterpriseSearchService(db)

            # Fallback 1 - city exact match (standard geo path).
            city = await svc.geo_search(query="", city="Pune", limit=20)
            assert city["fallbackUsed"] is None, city["fallbackUsed"]
            assert _names(city) == ["Live"], _names(city)

            # Fallback 3 - state.
            state = await svc.geo_search(query="", state="Maharashtra", limit=20)
            assert state["fallbackUsed"] == "state", state["fallbackUsed"]
            assert _names(state) == ["Live"], _names(state)

            # Fallback 4 - Pan India.
            pan = await svc.geo_search(query="", limit=20)
            assert pan["fallbackUsed"] == "pan_india", pan["fallbackUsed"]
            assert _names(pan) == ["Live"], _names(pan)

            # Fallback 2 - radius / geo-near.
            near = await svc.geo_search(query="", lat=18.52, lng=73.85, radius_km=50, limit=20)
            assert near["fallbackUsed"] == "radius", near["fallbackUsed"]
            assert _names(near) == ["Live"], _names(near)
        finally:
            await h.aclose()
    _run(scenario())


def test_legacy_search_routes_apply_the_product_half():
    """POST /api/search and POST /api/search/products must not serve deleted products.

    Both are public discovery surfaces in server.py and both previously applied
    only the seller half, so a soft-deleted product with an eligible seller and
    an active listing still came back. Driven through the real ASGI app.
    """
    async def scenario():
        h = _Db()
        try:
            db = h.db
            good = await _seller(db, businessName="Live Co", city="Pune", state="Maharashtra")
            live = await _product(db, "Live Pump")
            dead = await _product(db, "Deleted Pump", isDeleted=True)
            gone = await _product(db, "Gone Pump", deletedAt=datetime.now(timezone.utc))
            # The text filter of these two routes matches the listing's own
            # description, so every listing must carry the searched word.
            for pid in (live, dead, gone):
                await _listing(db, pid, good, description="industrial pump",
                               pricingTiers=[{"price": 100}])

            import httpx
            from services.enterprise_search_service import _search_cache
            _search_cache.clear()

            # server.py reads these at import time; point them at the disposable
            # target before importing the app module.
            saved_env = {k: os.environ.get(k) for k in ("MONGO_URL", "DB_NAME", "ENVIRONMENT")}
            os.environ["MONGO_URL"] = URL
            os.environ["DB_NAME"] = h.name
            os.environ.setdefault("ENVIRONMENT", "test")
            for name in [m for m in sys.modules if m == "server" or m.startswith("server.")]:
                del sys.modules[name]

            import server
            saved = server.db
            server.db = db
            try:
                app = server.app.other_asgi_app
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    legacy = await client.post("/api/search", json={"query": "pump"})
                    assert legacy.status_code == 200, legacy.text
                    names = sorted(r["productName"] for r in legacy.json()["results"])
                    assert names == ["Live Pump"], names

                    dedup = await client.post("/api/search/products", json={"query": "pump"})
                    assert dedup.status_code == 200, dedup.text
                    names2 = sorted(x["productName"] for x in dedup.json()["products"])
                    assert names2 == ["Live Pump"], names2
            finally:
                server.db = saved
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        finally:
            await h.aclose()
    _run(scenario())


# ============================================================ raw material

async def _raw_product(db, name, **extra):
    return await _product(db, name, product_type="raw_material", **extra)


def _raw_router(db):
    from routers.raw_material_router import create_raw_material_router

    async def _require_admin():
        return {"roles": ["admin"]}

    return create_raw_material_router(db, _require_admin)


def _endpoint(router, path):
    for route in router.routes:
        if getattr(route, "path", None) == path:
            return route.endpoint
    raise AssertionError(f"route {path} not found")


def test_raw_material_products_require_deletion_and_eligible_listing():
    async def scenario():
        h = _Db()
        try:
            db = h.db
            good = await _seller(db)
            bad = await _seller(db, gst={"number": "27AAAAA0000A1Z5", "status": "pending", "verified": False})

            eligible = await _raw_product(db, "Eligible")
            await _listing(db, eligible, good)

            deleted = await _raw_product(db, "Deleted", isDeleted=True)
            await _listing(db, deleted, good)

            no_listing = await _raw_product(db, "NoListing")

            bad_seller = await _raw_product(db, "BadSeller")
            await _listing(db, bad_seller, bad)

            # Product lifecycle is not a visibility condition.
            inactive_flag = await _raw_product(db, "InactiveFlag", isActive=False)
            await _listing(db, inactive_flag, good)

            endpoint = _endpoint(_raw_router(db), "/raw-material-products")
            rows = await endpoint(category_id=None, limit=50)
            assert sorted(r["name"] for r in rows) == ["Eligible", "InactiveFlag"], rows
        finally:
            await h.aclose()
    _run(scenario())


def test_raw_material_products_respect_category_filter():
    async def scenario():
        h = _Db()
        try:
            db = h.db
            good = await _seller(db)
            cat_a, cat_b = ObjectId(), ObjectId()
            a = await _raw_product(db, "A", categoryId=cat_a)
            b = await _raw_product(db, "B", categoryId=cat_b)
            await _listing(db, a, good)
            await _listing(db, b, good)

            endpoint = _endpoint(_raw_router(db), "/raw-material-products")
            rows = await endpoint(category_id=str(cat_a), limit=50)
            assert [r["name"] for r in rows] == ["A"], rows
        finally:
            await h.aclose()
    _run(scenario())


def test_raw_material_sellers_exclude_ineligible_sellers_and_deleted_products():
    async def scenario():
        h = _Db()
        try:
            db = h.db
            good = await _seller(db)
            bad = await _seller(db, gst={"number": "27AAAAA0000A1Z5", "status": "pending", "verified": False})
            pid = await _raw_product(db, "Material")
            await _listing(db, pid, good, rate_per_kg=5)
            await _listing(db, pid, bad, rate_per_kg=5)

            endpoint = _endpoint(_raw_router(db), "/sellers/raw-material/{product_id}")
            rows = await endpoint(product_id=str(pid), material=None)
            assert [r["sellerId"] for r in rows] == [str(good)], rows
            assert rows[0]["gstVerified"] is True

            # A soft-deleted product must 404 rather than expose its sellers.
            deleted = await _raw_product(db, "Gone", isDeleted=True)
            await _listing(db, deleted, good, rate_per_kg=5)
            from fastapi import HTTPException
            with pytest.raises(HTTPException) as exc:
                await endpoint(product_id=str(deleted), material=None)
            assert exc.value.status_code == 404

            # A non-raw-material product keeps its existing 404 contract.
            plain = await _product(db, "Plain")
            with pytest.raises(HTTPException) as exc2:
                await endpoint(product_id=str(plain), material=None)
            assert exc2.value.status_code == 404
        finally:
            await h.aclose()
    _run(scenario())


def test_raw_material_categories_contract_unchanged():
    """The category endpoint is not a product discovery surface: no seller rule."""
    async def scenario():
        h = _Db()
        try:
            db = h.db
            await db.categories.insert_many([
                {"_id": ObjectId(), "name": "Metals", "slug": "metals", "category_type": "raw_material"},
                {"_id": ObjectId(), "name": "Off", "slug": "off", "category_type": "raw_material", "isActive": False},
                {"_id": ObjectId(), "name": "Other", "slug": "other", "category_type": "standard"},
            ])
            endpoint = _endpoint(_raw_router(db), "/raw-material-categories")
            rows = await endpoint()
            assert [r["name"] for r in rows] == ["Metals"], rows
        finally:
            await h.aclose()
    _run(scenario())


# ============================================================ health report

def test_health_report_describes_the_full_policy_and_writes_nothing():
    async def scenario():
        h = _Db()
        try:
            db = h.db
            from services.publication_decision import health_report

            collections = ("products", "sellerListings", "users", "categories", "seoJobs")
            before = {c: await db[c].count_documents({}) for c in collections}
            report = await health_report(db)
            after = {c: await db[c].count_documents({}) for c in collections}

            assert before == after, "health_report must be read-only"
            assert report["writes"] == 0
            assert report["mode"] == "read-only"

            policy = report["publicationPolicy"]
            assert len(policy["productConditions"]) == 3
            assert len(policy["listingConditions"]) == 2
            assert len(policy["sellerConditions"]) == 9

            text = " ".join(policy["sellerConditions"]).lower()
            for token in ("roles", "gst.verified", "gst.number", "gst.status",
                          "status", "accountstatus", "isactive", "deletedat",
                          "isbanned", "issuspended"):
                assert token in text, (token, text)

            # Retired gates must not appear as conditions.
            joined = " ".join(policy["conditions"]).lower()
            for retired in ("sellerstatus", "canlogin", "profilecomplete", "email"):
                assert retired not in joined, (retired, joined)
        finally:
            await h.aclose()
    _run(scenario())


# ============================================================ SEO independence

def test_seo_and_category_version_never_hide_a_search_result():
    async def scenario():
        h = _Db()
        try:
            db = h.db
            good = await _seller(db)
            cat = ObjectId()
            await db.categories.insert_one({"_id": cat, "name": "C", "slug": "c" + uuid.uuid4().hex[:6]})

            # Deliberately contradictory SEO state: pending approval, stale and
            # missing category versions. None may hide the product.
            pending = await _product(db, "Pending", categoryId=cat, seoValidationStatus="PENDING",
                                     seoCategoryVersion=99, seoContentVersion="cv9",
                                     seoValidatedContentVersion="cv1")
            missing = await _product(db, "Missing", categoryId=cat)
            approved = await _product(db, "Approved", categoryId=cat, seoValidationStatus="APPROVED",
                                      seoCategoryVersion=1)
            for pid in (pending, missing, approved):
                await _listing(db, pid, good)

            from services.enterprise_search_service import EnterpriseSearchService
            result = await EnterpriseSearchService(db).search("", limit=20, page=1)
            assert _names(result) == ["Approved", "Missing", "Pending"], _names(result)
        finally:
            await h.aclose()
    _run(scenario())
