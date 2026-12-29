"""
Claim bookkeeping fields must never reach a public payload.

``seoOwnerToken``, ``seoOwnerDeadline`` and ``seoClaimSeq`` are written on the
product document so the SEO worker can fence its own writes. They name a live
worker claim: the token identifies the claim that may write, the deadline says
when that claim lapses, and the generation says which claim is newest. None of
that is public information.

Several public routes build their response from a WHOLE product document rather
than an explicit projection, so a product that carries those fields used to
return them:

  * ``GET /api/products/{product_id}``                     (serialize_mongo_doc)
  * ``GET /api/products/by-category/{category_id}``        (serialize_mongo_doc)
  * ``GET /api/products/variants/{category_id}/{family}``  (serialize_doc)

This test seeds a publicly eligible product that IS owned by a live claim
(exactly the state a running worker leaves behind) and asserts, through the real
routes, that:
  * every one of those routes still serves the product (the strip must not hide
    or break a publicly visible product),
  * no response contains any of the three fields, at any nesting depth,
  * the fields are in fact present in the database, so the assertions are
    meaningful rather than vacuous.

Disposable MongoDB only. Drives the REAL routes through httpx.
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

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

T = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

# Every existing public seller condition true.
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

# The three fields under test, spelled out literally (not imported) so the test
# fails if a rename ever drops one from the strip list.
INTERNAL_FIELDS = ("seoOwnerToken", "seoOwnerDeadline", "seoClaimSeq")

# A token shaped exactly like the one claim_next() mints.
CLAIM_TOKEN = uuid.uuid4().hex
CLAIM_GENERATION = 4242


def _all_keys(node, acc=None):
    """Every dict key at every depth of a decoded JSON payload."""
    acc = set() if acc is None else acc
    if isinstance(node, dict):
        for key, value in node.items():
            acc.add(key)
            _all_keys(value, acc)
    elif isinstance(node, list):
        for item in node:
            _all_keys(item, acc)
    return acc


async def _with_app(seed_fn, check_fn):
    import httpx
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    saved_env = {k: os.environ.get(k) for k in ("MONGO_URL", "DB_NAME", "ENVIRONMENT")}
    os.environ["MONGO_URL"] = URL
    os.environ["DB_NAME"] = iso
    os.environ.setdefault("ENVIRONMENT", "test")
    for name in [m for m in sys.modules if m == "server" or m.startswith("server.")]:
        del sys.modules[name]
    mongo = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
    db = mongo[iso]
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
            await mongo.drop_database(iso)
        finally:
            mongo.close()
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


async def _seed_owned_product(db):
    """One eligible, publicly listed product that a live claim currently owns."""
    cat_id = ObjectId()
    await db.categories.insert_one({
        "_id": cat_id, "name": "Pumps", "slug": "pumps",
        "isActive": True, "seoVersion": 1,
    })
    seller_id = ObjectId()
    await db.users.insert_one({"_id": seller_id, **ELIGIBLE_SELLER})

    pid = ObjectId()
    await db.products.insert_one({
        "_id": pid,
        "name": "Industrial Centrifugal Pump",
        "slug": "industrial-centrifugal-pump",
        "family": "Centrifugal Pump",
        "categoryId": cat_id,
        "categoryName": "Pumps",
        "description": "Cast iron centrifugal pump for process water transfer.",
        "isActive": True,
        "active": True,
        "isDeleted": False,
        "deletedAt": None,
        "updatedAt": T,
        "seoCategoryVersion": 1,
        "seoTitle": "Industrial Centrifugal Pump | Supplier India",
        "seoDescription": "Cast iron centrifugal pump supplied by a verified Indian "
                          "manufacturer for process, utility and OEM applications.",
        "seoContent": "Content. " * 60,
        # The claim that a running worker leaves on the product. Every value is a
        # valid, live ownership, so nothing below can pass merely because the
        # fields were absent.
        "seoOwnerToken": CLAIM_TOKEN,
        "seoOwnerDeadline": T + timedelta(minutes=10),
        "seoClaimSeq": CLAIM_GENERATION,
    })
    await db.sellerListings.insert_one({
        "_id": ObjectId(), "productId": pid, "sellerId": seller_id,
        "categoryId": cat_id, "productName": "Industrial Centrifugal Pump",
        "status": "active", "isActive": True,
        "pricingTiers": [{"minQty": 1, "maxQty": 10, "pricePerUnit": 18500}],
        "moq": 1, "stockStatus": "in_stock",
    })
    return cat_id, pid


def test_the_seeded_product_really_carries_the_ownership_fields():
    """Guard against a vacuous test: the fields must exist in the database."""
    async def seed(db):
        return await _seed_owned_product(db)

    async def check(client, db, ctx):
        _, pid = ctx
        doc = await db.products.find_one({"_id": pid})
        for field in INTERNAL_FIELDS:
            assert field in doc, f"fixture did not seed {field}; the payload test would pass vacuously"
        assert doc["seoOwnerToken"] == CLAIM_TOKEN
        assert doc["seoClaimSeq"] == CLAIM_GENERATION

    asyncio.run(_with_app(seed, check))


def test_product_detail_route_does_not_expose_claim_fields():
    async def seed(db):
        return await _seed_owned_product(db)

    async def check(client, db, ctx):
        _, pid = ctx
        resp = await client.get(f"/api/products/{pid}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body.get("name") == "Industrial Centrifugal Pump"
        leaked = _all_keys(body) & set(INTERNAL_FIELDS)
        assert not leaked, f"claim bookkeeping fields leaked from /api/products/{{id}}: {sorted(leaked)}"

    asyncio.run(_with_app(seed, check))


def test_by_category_route_does_not_expose_claim_fields():
    async def seed(db):
        return await _seed_owned_product(db)

    async def check(client, db, ctx):
        cat_id, pid = ctx
        resp = await client.get(f"/api/products/by-category/{cat_id}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert isinstance(body, list) and body, "the product must still be listed"
        assert str(pid) in {str(p.get("_id")) for p in body}
        leaked = _all_keys(body) & set(INTERNAL_FIELDS)
        assert not leaked, f"claim bookkeeping fields leaked from by-category: {sorted(leaked)}"

    asyncio.run(_with_app(seed, check))


def test_variants_route_does_not_expose_claim_fields():
    async def seed(db):
        return await _seed_owned_product(db)

    async def check(client, db, ctx):
        cat_id, pid = ctx
        family = "Centrifugal Pump"
        resp = await client.get(f"/api/products/variants/{cat_id}/{family}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        leaked = _all_keys(body) & set(INTERNAL_FIELDS)
        assert not leaked, f"claim bookkeeping fields leaked from variants: {sorted(leaked)}"

    asyncio.run(_with_app(seed, check))


def test_public_detail_and_seo_routes_expose_no_claim_fields():
    """The buyer-facing detail page and the public SEO payload as well."""
    async def seed(db):
        return await _seed_owned_product(db)

    async def check(client, db, ctx):
        for path in (
            "/api/products/detail/industrial-centrifugal-pump",
            f"/api/products/{ctx[1]}/seo",
        ):
            resp = await client.get(path)
            assert resp.status_code == 200, f"{path} returned {resp.status_code}: {resp.text}"
            leaked = _all_keys(resp.json()) & set(INTERNAL_FIELDS)
            assert not leaked, f"claim bookkeeping fields leaked from {path}: {sorted(leaked)}"

    asyncio.run(_with_app(seed, check))


def test_the_strip_helper_does_not_mutate_or_reorder_visible_fields():
    """The strip removes exactly the three fields and keeps everything else."""
    from services.seo_refresh_queue import (
        PRODUCT_INTERNAL_FIELDS,
        strip_product_internal_fields,
    )

    source = {
        "_id": ObjectId(),
        "name": "Pump",
        "seoTitle": "Pump | India",
        "seoOwnerToken": CLAIM_TOKEN,
        "seoOwnerDeadline": T,
        "seoClaimSeq": CLAIM_GENERATION,
    }
    original = dict(source)
    stripped = strip_product_internal_fields(source)

    assert set(PRODUCT_INTERNAL_FIELDS) == set(INTERNAL_FIELDS)
    assert source == original, "the strip must not mutate the caller's document"
    assert not (set(stripped) & set(INTERNAL_FIELDS))
    assert stripped["name"] == "Pump"
    assert stripped["seoTitle"] == "Pump | India", "SEO content stays public payload"
    assert list(stripped) == [k for k in original if k not in INTERNAL_FIELDS], (
        "remaining fields keep their order"
    )
