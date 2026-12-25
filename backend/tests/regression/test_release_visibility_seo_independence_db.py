"""Release-worktree regression: SEO fields must not gate public discovery.

Covers the route-level gaps closed in the release worktree:

* the autocomplete fallback aggregation must not require the category SEO
  version (a missing ``seoCategoryVersion`` hid published products);
* the public seller catalog must not require the category SEO version either;
* a seller whose ``sellerStatus`` is not an approved value is still publicly
  visible, because approval is authorization to publish - not visibility;
* draft / inactive listings and deleted products stay hidden;
* a seller failing any of the nine public conditions stays hidden;
* seller authorization (``seller_is_publishable``) still requires approval,
  so the visibility change did not weaken publishing rights.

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


# All nine public seller conditions true. No sellerStatus: approval is NOT a
# visibility condition, so its absence must not hide the seller.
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


def _run(coro):
    return asyncio.run(coro)


async def _with_app(seed_fn, check_fn):
    """Run check_fn(client, db, ctx) against the real app on an isolated DB."""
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


async def _category(db, *, seo_version=None):
    cid = ObjectId()
    doc = {"_id": cid, "name": "Release Cat", "slug": "rc-" + uuid.uuid4().hex[:6]}
    if seo_version is not None:
        doc["seoVersion"] = seo_version
    await db.categories.insert_one(doc)
    return cid


async def _product(db, *, name, cat, slug=None, **extra):
    pid = ObjectId()
    # No seoValidationStatus and no seoCategoryVersion: the production shape that
    # must remain publicly visible.
    doc = {
        "_id": pid, "name": name, "slug": slug or "p-" + uuid.uuid4().hex[:8],
        "categoryId": cat, "isActive": True, **extra,
    }
    await db.products.insert_one(doc)
    return pid


async def _seller(db, slug=None, **overrides):
    sid = ObjectId()
    doc = {"_id": sid, **NINE_CONDITIONS}
    doc.update(overrides)
    if slug:
        doc["sellerSlug"] = slug
        doc.setdefault("profile", {})["businessName"] = slug
        doc["profile"].setdefault("city", "Pune")
    await db.users.insert_one(doc)
    return sid


async def _listing(db, *, pid, sid, cat, status="active", is_active=True, product_name=None):
    await db.sellerListings.insert_one({
        "_id": ObjectId(), "productId": pid, "sellerId": sid, "categoryId": cat,
        "status": status, "isActive": is_active,
        "productName": product_name or "listing-name",
        "pricingTiers": [{"minQty": 1, "pricePerUnit": 100}],
    })


# ------------------------------------------------- autocomplete SEO independence
def test_autocomplete_fallback_does_not_require_category_seo_version():
    """A product with no seoCategoryVersion and a category with no seoVersion
    must still appear in the sellerListings fallback branch of autocomplete."""

    async def seed(db):
        cat = await _category(db, seo_version=None)   # no seoVersion at all
        sid = await _seller(db)
        pid = await _product(db, name="Hidden Pump Alpha", cat=cat)
        await _listing(db, pid=pid, sid=sid, cat=cat, product_name="Hidden Pump Alpha")
        return pid

    async def check(client, db, pid):
        r = await client.get("/api/search/autocomplete", params={"q": "Hidden Pump"})
        assert r.status_code == 200, r.text
        texts = [s.get("text") for s in r.json().get("suggestions", [])]
        assert "Hidden Pump Alpha" in texts, f"SEO-gated out of autocomplete: {texts}"
        return True

    assert _run(_with_app(seed, check))


def test_autocomplete_hides_draft_listing():
    async def seed(db):
        cat = await _category(db)
        sid = await _seller(db)
        pid = await _product(db, name="Draft Pump Beta", cat=cat)
        await _listing(db, pid=pid, sid=sid, cat=cat, status="draft", is_active=False,
                       product_name="Draft Pump Beta")
        return pid

    async def check(client, db, pid):
        r = await client.get("/api/search/autocomplete", params={"q": "Draft Pump"})
        assert r.status_code == 200, r.text
        texts = [s.get("text") for s in r.json().get("suggestions", [])]
        assert "Draft Pump Beta" not in texts, f"a draft listing was suggested: {texts}"
        return True

    assert _run(_with_app(seed, check))


# ------------------------------------------- seller catalog SEO independence
def test_seller_catalog_ignores_missing_category_seo_version():
    """The public catalog must show a published product even when the category
    carries no seoVersion and the product no seoCategoryVersion."""

    async def seed(db):
        cat = await _category(db, seo_version=None)
        slug = "rel-seller-" + uuid.uuid4().hex[:6]
        sid = await _seller(db, slug=slug)
        pid = await _product(db, name="Catalog Pump", cat=cat)
        await _listing(db, pid=pid, sid=sid, cat=cat)
        return slug, pid

    async def check(client, db, ctx):
        slug, pid = ctx
        r = await client.get(f"/api/seller-catalog/{slug}")
        assert r.status_code == 200, r.text
        body = r.json()
        ids = {p["productId"] for c in body["categories"] for p in c["products"]}
        assert str(pid) in ids, f"SEO-gated out of the catalog: {ids}"
        return True

    assert _run(_with_app(seed, check))


def test_seller_catalog_shows_unapproved_seller():
    """sellerStatus approval is authorization to publish, not visibility.

    A seller meeting all nine public conditions but with no approved
    ``sellerStatus`` must still have a public catalog.
    """

    async def seed(db):
        cat = await _category(db)
        slug = "unapproved-" + uuid.uuid4().hex[:6]
        # No sellerStatus at all, and explicitly a non-approved value.
        sid = await _seller(db, slug=slug, sellerStatus="pending")
        pid = await _product(db, name="Pending Seller Pump", cat=cat)
        await _listing(db, pid=pid, sid=sid, cat=cat)
        return slug, pid

    async def check(client, db, ctx):
        slug, pid = ctx
        r = await client.get(f"/api/seller-catalog/{slug}")
        assert r.status_code == 200, (
            f"sellerStatus approval wrongly gate the PUBLIC catalog: {r.status_code} {r.text[:200]}"
        )
        ids = {p["productId"] for c in r.json()["categories"] for p in c["products"]}
        assert str(pid) in ids, ids
        return True

    assert _run(_with_app(seed, check))


def test_seller_catalog_hides_seller_failing_gst_condition():
    async def seed(db):
        cat = await _category(db)
        slug = "nogst-" + uuid.uuid4().hex[:6]
        sid = await _seller(db, slug=slug, gst={"number": "", "status": "pending", "verified": False})
        pid = await _product(db, name="No GST Pump", cat=cat)
        await _listing(db, pid=pid, sid=sid, cat=cat)
        return slug

    async def check(client, db, slug):
        r = await client.get(f"/api/seller-catalog/{slug}")
        assert r.status_code == 404, r.text[:200]
        return True

    assert _run(_with_app(seed, check))


def test_seller_catalog_hides_deleted_product():
    async def seed(db):
        cat = await _category(db)
        slug = "delprod-" + uuid.uuid4().hex[:6]
        sid = await _seller(db, slug=slug)
        pid = await _product(db, name="Deleted Pump", cat=cat, isDeleted=True)
        await _listing(db, pid=pid, sid=sid, cat=cat)
        return slug

    async def check(client, db, slug):
        r = await client.get(f"/api/seller-catalog/{slug}")
        assert r.status_code == 200, r.text
        ids = {p["productId"] for c in r.json()["categories"] for p in c["products"]}
        assert not ids, f"a deleted product was published: {ids}"
        return True

    assert _run(_with_app(seed, check))


# ---------------------------------------------------- authorization preserved
def test_seller_is_publishable_still_requires_approval():
    """The visibility change must not have loosened authorization."""
    from services.publication_eligibility import seller_is_publishable, seller_is_publicly_visible

    eligible_but_unapproved = {
        **NINE_CONDITIONS, "sellerStatus": "pending",
    }
    # Publicly visible...
    assert seller_is_publicly_visible(eligible_but_unapproved) is True
    # ...but not authorized to publish new listings.
    assert seller_is_publishable(eligible_but_unapproved) is False

    approved = {**NINE_CONDITIONS, "sellerStatus": "active"}
    assert seller_is_publishable(approved) is True


def test_nine_conditions_each_hide_a_seller():
    from services.publication_eligibility import seller_is_publicly_visible

    assert seller_is_publicly_visible(dict(NINE_CONDITIONS)) is True
    failures = {
        "no role": {"roles": ["buyer"]},
        "gst not verified": {"gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": False}},
        "gst verified string": {"gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": "true"}},
        "gst number empty": {"gst": {"number": "", "status": "verified", "verified": True}},
        "gst number missing": {"gst": {"status": "verified", "verified": True}},
        "gst status revoked": {"gst": {"number": "27AAAAA0000A1Z5", "status": "revoked", "verified": True}},
        "status inactive": {"status": "inactive"},
        "accountStatus inactive": {"accountStatus": "inactive"},
        "isActive false": {"isActive": False},
        "isActive missing": {"isActive": None},
        "deleted": {"deletedAt": "2026-01-01T00:00:00Z"},
        "banned": {"isBanned": True},
        "suspended": {"isSuspended": True},
        "status banned": {"status": "banned"},
    }
    for label, override in failures.items():
        doc = {**NINE_CONDITIONS, **override}
        assert seller_is_publicly_visible(doc) is False, f"condition not enforced: {label}"



# =====================================================================
# A-I: the nine public conditions versus everything that must NOT gate them
# =====================================================================
# Each case seeds a seller that satisfies all nine public conditions and then varies one
# non-public field. The product must stay publicly served: the detail route by slug,
# discovery, and the enterprise endpoint.
#
# ``canLogin=False`` (D) is tested only in this combination and says nothing about
# authorization: server.py's ``require_auth`` rejects ``canLogin == False``, so such an
# account cannot log in or publish. The distinction is the point - a listing published
# while the account could log in stays publicly visible afterwards. Conditions E and F
# (a half-verified GST block) belong to the ineligible side and live below with them.

NON_PUBLIC_FIELDS = [
    ("sellerStatus-pending", {"sellerStatus": "pending"}),
    ("sellerStatus-rejected", {"sellerStatus": "rejected"}),
    ("sellerStatus-missing", {"sellerStatus": None}),
    ("sellerStatus-legacy-verified", {"sellerStatus": "verified"}),
    ("seo-approval-absent", {}),
    ("seo-approval-rejected", {}),
    ("seo-approval-stale", {}),
    ("profileComplete-false", {"profileComplete": False}),
    ("subscription-none", {"subscriptionStatus": "none", "plan": None}),
    ("canLogin-false", {"canLogin": False}),
    ("email-unverified", {"isEmailVerified": False, "emailVerified": False}),
    ("email-verification-missing", {}),
]

SEO_STATES = {
    "seo-approval-absent": {},
    "seo-approval-rejected": {"seoValidationStatus": "REJECTED"},
    "seo-approval-stale": {"seoValidationStatus": "APPROVED", "seoContentVersion": "cv2",
                           "seoValidatedContentVersion": "cv1"},
}


@pytest.mark.parametrize("label,overrides", NON_PUBLIC_FIELDS, ids=[c[0] for c in NON_PUBLIC_FIELDS])
def test_non_public_field_never_hides_an_eligible_sellers_product(label, overrides):
    """A, B, C, D: approval, SEO, email verification and canLogin must not gate visibility."""
    from services.publication_eligibility import seller_is_publicly_visible

    async def seed(db):
        cat = await _category(db)
        seller_fields = {**NINE_CONDITIONS, **overrides}
        # A missing value must be MISSING, not stored as null under that key.
        seller = {k: v for k, v in seller_fields.items() if v is not None}
        slug = f"nonpublic-{uuid.uuid4().hex[:6]}"
        sid = await _seller(db, **seller)
        pid = await _product(db, name="Non Public Pump", cat=cat, slug=slug,
                             **SEO_STATES.get(label, {}))
        await _listing(db, pid=pid, sid=sid, cat=cat)
        stored = await db.users.find_one({"_id": sid})
        return slug, pid, seller_is_publicly_visible(stored)

    async def check(client, db, ctx):
        slug, pid, eligible = ctx
        assert eligible is True, f"the fixture must be publicly eligible; {slug} was not"
        detail = await client.get(f"/api/products/detail/{slug}")
        assert detail.status_code == 200, (
            f"{label} wrongly hid the product: {detail.status_code} {detail.text[:200]}"
        )
        search = (await client.get("/api/products/search", params={"q": "Non Public"})).json()
        assert any(r.get("slug") == slug for r in search), f"{label} hid it from discovery"
        return True

    assert _run(_with_app(seed, check)) is True


@pytest.mark.parametrize("label,overrides", [
    ("gst-status-verified-flag-false",
     {"gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": False}}),
    ("gst-status-verified-flag-missing",
     {"gst": {"number": "27AAAAA0000A1Z5", "status": "verified"}}),
    ("gst-flag-true-number-missing",
     {"gst": {"status": "verified", "verified": True}}),
    ("gst-flag-true-number-empty",
     {"gst": {"number": "", "status": "verified", "verified": True}}),
    ("gst-flag-true-status-missing",
     {"gst": {"number": "27AAAAA0000A1Z5", "verified": True}}),
    ("gst-flag-true-status-pending",
     {"gst": {"number": "27AAAAA0000A1Z5", "status": "pending", "verified": True}}),
], ids=["e-flag-false", "e-flag-missing", "f-number-missing", "f-number-empty",
        "f-status-missing", "f-status-pending"])
def test_half_verified_gst_is_not_publicly_eligible(label, overrides):
    """E and F: the two GST representations do not substitute for one another.

    A verified status without the Boolean flag (E), or the flag without a number or a
    verified status (F), leaves the seller publicly ineligible - and the product is
    then not served at all.
    """
    from services.publication_eligibility import seller_is_publicly_visible

    async def seed(db):
        cat = await _category(db)
        slug = f"halfgst-{uuid.uuid4().hex[:6]}"
        sid = await _seller(db, **{**NINE_CONDITIONS, **overrides})
        pid = await _product(db, name="Half GST Pump", cat=cat, slug=slug)
        await _listing(db, pid=pid, sid=sid, cat=cat)
        stored = await db.users.find_one({"_id": sid})
        return slug, seller_is_publicly_visible(stored)

    async def check(client, db, ctx):
        slug, eligible = ctx
        assert eligible is False, "a half-verified GST block must not be publicly eligible"
        detail = await client.get(f"/api/products/detail/{slug}")
        assert detail.status_code == 404, (
            f"{label} published an ineligible seller's product: {detail.status_code}"
        )
        search = (await client.get("/api/products/search", params={"q": "Half GST"})).json()
        assert not any(r.get("slug") == slug for r in search), label
        return True

    assert _run(_with_app(seed, check)) is True


def test_authorization_still_refuses_every_non_publishable_state():
    """I: none of the above loosened who may publish."""
    from services.publication_eligibility import seller_is_publishable

    base = {**NINE_CONDITIONS, "sellerStatus": "approved"}
    assert seller_is_publishable(base) is True
    for label, override in {
        "pending approval": {"sellerStatus": "pending"},
        "no approval": {"sellerStatus": None},
        "suspended": {"status": "suspended"},
        "banned flag": {"isBanned": True},
        "deleted account": {"accountStatus": "deleted"},
        "inactive": {"isActive": False},
        "gst unverified": {"gst": {"number": "27AAAAA0000A1Z5", "status": "pending",
                                   "verified": False}},
        "no seller role": {"roles": ["buyer"]},
    }.items():
        doc = {k: v for k, v in {**base, **override}.items() if v is not None}
        assert seller_is_publishable(doc) is False, f"{label} must not be able to publish"
