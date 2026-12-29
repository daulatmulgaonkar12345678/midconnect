"""
SEO version / status must never hide a publicly eligible product.

Requirement: SEO is an independently versioned subsystem. A product's public
visibility is decided by the existing policy only -
  * the product exists and is not deleted, and
  * a seller listing is active and its seller meets the existing nine public
    conditions,
and by NOTHING about SEO: not seoVersion, not seoAttemptedVersion, not
seoValidationStatus (pending / rejected), not a missing fingerprint, not a
non-empty job backlog.

For every SEO state below, the same eligible product must stay visible through
the real public routes, and a product from an INELIGIBLE seller must stay hidden
no matter what its SEO looks like.

Disposable MongoDB only. Drives the REAL routes through httpx.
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

# Fails an existing publication condition (GST not verified).
INELIGIBLE_SELLER = {
    **ELIGIBLE_SELLER,
    "gst": {"number": "", "status": "pending", "verified": False},
}

# The seven SEO states the review requires, as overrides on an otherwise
# SEO-healthy product.
SEO_STATES = {
    "current_version": {"seoVersion": 8, "seoAttemptedVersion": 8,
                        "seoValidationStatus": "APPROVED"},
    "outdated_version": {"seoVersion": 1, "seoValidationStatus": "APPROVED"},
    "seo_pending": {"seoVersion": 1, "seoValidationStatus": "PENDING"},
    "seo_processing": {"seoVersion": 1, "seoValidationStatus": None},
    "seo_validation_failed": {"seoVersion": 1, "seoAttemptedVersion": 8,
                              "seoValidationStatus": "REJECTED",
                              "seoValidationErrors": ["titleTooShort"]},
    "seo_approval_rejected": {"seoVersion": 1, "seoValidationStatus": "REJECTED",
                              "seoValidatedContentVersion": None},
    "missing_fingerprint": {"seoVersion": 1, "seoValidationStatus": "APPROVED",
                            "seoSourceFingerprint": None},
}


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


async def _seed_catalog(db):
    """One eligible product per SEO state, plus one from an ineligible seller."""
    cat_id = ObjectId()
    await db.categories.insert_one({"_id": cat_id, "name": "Pumps", "slug": "pumps",
                                    "isActive": True, "seoVersion": 1})
    good = ObjectId()
    bad = ObjectId()
    await db.users.insert_one({"_id": good, **ELIGIBLE_SELLER})
    await db.users.insert_one({"_id": bad, **INELIGIBLE_SELLER})

    made = {}
    for state, overrides in SEO_STATES.items():
        pid = ObjectId()
        doc = {
            "_id": pid, "name": f"Industrial Pump {state}", "slug": f"pump-{state}",
            "categoryId": cat_id, "isActive": True, "isDeleted": False, "deletedAt": None,
            "updatedAt": T, "seoFreshAt": T, "seoCategoryVersion": 1,
            "seoTitle": f"Industrial Pump {state} | Supplier India",
            "seoDescription": "Reliable industrial pump supplied by a verified manufacturer "
                              "for demanding process, utility and OEM applications.",
            "seoContent": "Content. " * 60,
        }
        doc.update(overrides)
        await db.products.insert_one(doc)
        await db.sellerListings.insert_one({
            "_id": ObjectId(), "productId": pid, "sellerId": good, "categoryId": cat_id,
            "status": "active", "isActive": True,
            "productName": f"Industrial Pump {state}",
        })
        made[state] = pid

    # Same catalogue, but the seller fails an existing publication condition.
    hidden = ObjectId()
    await db.products.insert_one({
        "_id": hidden, "name": "Industrial Pump ineligible", "slug": "pump-ineligible",
        "categoryId": cat_id, "isActive": True, "isDeleted": False, "deletedAt": None,
        "updatedAt": T, "seoFreshAt": T, "seoVersion": 8, "seoAttemptedVersion": 8,
        "seoValidationStatus": "APPROVED", "seoCategoryVersion": 1,
        "seoTitle": "Industrial Pump | Supplier India",
        "seoDescription": "Reliable industrial pump supplied by a verified manufacturer "
                          "for demanding process, utility and OEM applications.",
        "seoContent": "Content. " * 60,
    })
    await db.sellerListings.insert_one({
        "_id": ObjectId(), "productId": hidden, "sellerId": bad, "categoryId": cat_id,
        "status": "active", "isActive": True, "productName": "Industrial Pump ineligible",
    })
    return cat_id, made, hidden


def _public_ids(products):
    return {p["_id"] if isinstance(p, dict) else p for p in products}


def test_every_seo_state_keeps_an_eligible_product_publicly_visible():
    async def seed(db):
        return await _seed_catalog(db)

    async def check(client, db, ctx):
        _, made, hidden = ctx
        resp = await client.get("/api/products")
        assert resp.status_code == 200
        listed = _public_ids(resp.json())

        for state, pid in made.items():
            assert str(pid) in {str(x) for x in listed}, (
                f"product in SEO state {state!r} was hidden from /api/products"
            )
        assert str(hidden) not in {str(x) for x in listed}, (
            "a product from an ineligible seller must stay hidden regardless of SEO"
        )

    asyncio.run(_with_app(seed, check))


def test_every_seo_state_is_reachable_by_detail_route():
    async def seed(db):
        return await _seed_catalog(db)

    async def check(client, db, ctx):
        _, made, hidden = ctx
        # /api/products/{product_id} takes the product id; the slug-addressed
        # public page is served by the frontend.
        for state, pid in made.items():
            resp = await client.get(f"/api/products/{pid}")
            assert resp.status_code == 200, (
                f"product in SEO state {state!r} returned {resp.status_code} on detail"
            )
        resp = await client.get(f"/api/products/{hidden}")
        assert resp.status_code != 200, "ineligible seller's product must not resolve publicly"

    asyncio.run(_with_app(seed, check))


def test_seo_job_backlog_does_not_hide_products():
    """A full queue (reconciliation backlog) must not affect visibility."""
    async def seed(db):
        ctx = await _seed_catalog(db)
        # Simulate a large pending regeneration backlog for every product.
        for pid in list(ctx[1].values()) + [ctx[2]]:
            await db.seo_refresh_jobs.insert_one({
                "dedupeKey": f"product:{pid}", "entityType": "product",
                "entityId": str(pid), "status": "PENDING", "sourceVersion": 1,
            })
        return ctx

    async def check(client, db, ctx):
        _, made, hidden = ctx
        listed = {str(x) for x in _public_ids((await client.get("/api/products")).json())}
        for state, pid in made.items():
            assert str(pid) in listed, f"{state!r} hidden while its SEO job was pending"
        assert str(hidden) not in listed

    asyncio.run(_with_app(seed, check))


def test_seo_category_version_absence_does_not_hide_products():
    """The category's own SEO version stays out of the visibility decision."""
    async def seed(db):
        cat_id, made, hidden = await _seed_catalog(db)
        # Category missing seoVersion entirely; products keep a None stamp.
        await db.categories.update_one({"_id": cat_id}, {"$unset": {"seoVersion": ""}})
        await db.products.update_many({}, {"$unset": {"seoCategoryVersion": ""}})
        return cat_id, made, hidden

    async def check(client, db, ctx):
        _, made, _hidden = ctx
        listed = {str(x) for x in _public_ids((await client.get("/api/products")).json())}
        for state, pid in made.items():
            assert str(pid) in listed, (
                f"{state!r} hidden because the category had no seoVersion"
            )

    asyncio.run(_with_app(seed, check))


def test_queue_unavailable_does_not_hide_products():
    """A broken SEO queue is an SEO problem, never a visibility problem.

    With the unique dedupe index unbuildable (duplicate open jobs) the queue reports
    itself unavailable and the worker stops claiming. That degraded SEO subsystem must
    not remove a single eligible product from the public catalogue: visibility is
    decided by listing/seller eligibility only.
    """
    from services import seo_refresh_queue as q

    async def seed(db):
        ctx = await _seed_catalog(db)
        # Make the queue genuinely unavailable: a pre-existing non-unique index plus
        # two open jobs for one entity, so the unique partial index cannot be built.
        coll = db[q.COLLECTION_NAME]
        await coll.create_index([("dedupeKey", 1)], name="legacy_dedupe", unique=False)
        now = datetime.now(timezone.utc)
        base = {
            "entityType": "product", "eventType": "product_updated", "priority": 5,
            "attempts": 0, "maxAttempts": 5, "sourceVersion": 1, "sourceUpdatedAt": now,
            "createdAt": now, "updatedAt": now, "nextAttemptAt": now,
            "lockedAt": None, "lockedBy": None,
        }
        await coll.insert_many([
            {**base, "dedupeKey": f"product:{ctx[1]['seo_pending']}",
             "entityId": str(ctx[1]["seo_pending"]), "status": q.STATUS_PENDING},
            {**base, "dedupeKey": f"product:{ctx[1]['seo_pending']}",
             "entityId": str(ctx[1]["seo_pending"]), "status": q.STATUS_RETRY},
        ])
        state = await q.verify_indexes(db, force=True)
        return ctx, state

    async def check(client, db, ctx):
        (_, made, hidden), state = ctx
        assert state["available"] is False, "the scenario must actually block the queue"
        listed = {str(x) for x in _public_ids((await client.get("/api/products")).json())}
        for seo_state, pid in made.items():
            assert str(pid) in listed, (
                f"product in SEO state {seo_state!r} was hidden while the SEO queue "
                f"was unavailable ({state['state']})"
            )
        assert str(hidden) not in listed, (
            "an ineligible seller's product must stay hidden regardless of SEO"
        )

    asyncio.run(_with_app(seed, check))
