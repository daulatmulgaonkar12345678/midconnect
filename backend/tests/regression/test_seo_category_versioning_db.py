"""
SEO category versioning: outbox, publication gate and worker stamping.

DB-backed regression. Runs ONLY against the disposable test MongoDB named by
PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME (guarded by validate_test_target).
Each test uses a fresh, uniquely named database that is dropped afterwards.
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
from services.seo_service import SEO_VERSION
from services import seo_category_events as ce  # noqa: E402
from services import seo_refresh_queue as q  # noqa: E402
from services import publication_eligibility as pe  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)
if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


async def _with_db(fn, gate=None):
    """Run ``fn(db)`` against a fresh database, dropped afterwards."""
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    prior = os.environ.get(ce.GATE_ENV)
    if gate is None:
        os.environ.pop(ce.GATE_ENV, None)
    else:
        os.environ[ce.GATE_ENV] = gate
    client = None
    try:
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso_name]
        await ce.ensure_indexes(db)
        return await fn(db)
    finally:
        if prior is None:
            os.environ.pop(ce.GATE_ENV, None)
        else:
            os.environ[ce.GATE_ENV] = prior
        try:
            if client is not None:
                await client.drop_database(iso_name)
        finally:
            if client is not None:
                client.close()


async def _seed_category(db, name="Pumps", version=None):
    cat_id = ObjectId()
    doc = {"_id": cat_id, "name": name, "slug": f"{name.lower()}-{uuid.uuid4().hex[:6]}"}
    if version is not None:
        doc["seoVersion"] = version
    await db.categories.insert_one(doc)
    return cat_id


async def _seed_product(db, category_id, *, stamped=None, approved=True, name="Pump A"):
    pid = ObjectId()
    doc = {
        "_id": pid,
        "name": name,
        "slug": f"{name.lower().replace(' ', '-')}-{uuid.uuid4().hex[:6]}",
        "categoryId": category_id,
        "isActive": True,
        "isDeleted": False,
        "deletedAt": None,
        "seoValidationStatus": "APPROVED", "seoContentVersion": "cv1", "seoValidatedContentVersion": "cv1" if approved else "PENDING",
        # At the deployed SEO version, so only the category-version drift under test can
        # make these products stale (the version-gap clause is satisfied). Fixture only:
        # no assertion is changed.
        "seoVersion": SEO_VERSION, "seoAttemptedVersion": SEO_VERSION,
    }
    if stamped is not None:
        doc["seoCategoryVersion"] = stamped
    await db.products.insert_one(doc)
    return pid


async def _seed_listing(db, product_id, *, gst_verified=True, seller_status="active"):
    seller_id = ObjectId()
    await db.users.insert_one({
        "_id": seller_id,
        "roles": ["seller"],
        # A genuinely publishable seller under the central policy: active account.
        "accountStatus": "active",
        "isActive": True,
        "gst": {"verified": gst_verified, "number": "27AAAAA0000A1Z5",
                "status": "verified" if gst_verified else "pending"},
        "sellerStatus": seller_status,
        "status": seller_status, "canLogin": True, "deletedAt": None, "profileComplete": True, "isEmailVerified": True})
    await db.sellerListings.insert_one({
        "_id": ObjectId(),
        "productId": product_id,
        "sellerId": seller_id,
        "status": "active",
        "isActive": True,
    })


# ----------------------------------------------------------- outbox workflow

def test_rename_bumps_version_records_event_and_enqueues_products():
    async def scenario(db):
        cat = await _seed_category(db, version=3)
        p1 = await _seed_product(db, cat, stamped=3, name="Pump One")
        p2 = await _seed_product(db, cat, stamped=3, name="Pump Two")
        event = await ce.apply_category_change(db, cat, {"name": "Centrifugal Pumps"})
        category = await db.categories.find_one({"_id": cat})
        assert category["seoVersion"] == 4
        assert category["name"] == "Centrifugal Pumps"
        assert event["status"] == ce.EVENT_COMPLETE
        assert event["productsEnqueued"] == 2
        stored = await db[ce.EVENTS_COLLECTION].find_one({"_id": event["_id"]})
        assert stored["status"] == ce.EVENT_COMPLETE and stored["completedAt"] is not None
        jobs = await db[q.COLLECTION_NAME].find({}, {"entityId": 1}).to_list(None)
        assert {j["entityId"] for j in jobs} == {str(p1), str(p2)}
    _run(_with_db(scenario))


def test_duplicate_event_for_same_target_is_idempotent():
    async def scenario(db):
        cat = await _seed_category(db, version=1)
        await _seed_product(db, cat)
        first = await ce.apply_category_change(db, cat, {"name": "Valves"})
        # A second writer that computed the same target (2) must not create or mutate
        # the event, and must not apply its change.
        event, created = await ce._record_event(db, cat, 1, 2, {"name": "Other"})
        assert created is False
        assert event["_id"] == first["_id"]
        count = await db[ce.EVENTS_COLLECTION].count_documents({"categoryId": cat, "targetVersion": 2})
        assert count == 1
        stored = await db[ce.EVENTS_COLLECTION].find_one({"_id": first["_id"]})
        assert stored["status"] == ce.EVENT_COMPLETE  # not overwritten by the duplicate
    _run(_with_db(scenario))


def test_concurrent_update_loses_optimistic_guard_and_is_not_silently_dropped():
    async def scenario(db):
        cat = await _seed_category(db, version=5)
        await _seed_product(db, cat)
        # Another writer bumps the version after our read and before our guarded apply.
        # Interpose on the apply's guarded update: make the version move first.
        coll = db.categories
        original_read = ce.apply_category_change
        raced = {"done": False}

        class RacingCategories:
            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            async def find_one(self, *a, **kw):
                doc = await self._inner.find_one(*a, **kw)
                if not raced["done"]:
                    raced["done"] = True
                    await self._inner.update_one({"_id": cat}, {"$set": {"seoVersion": 9}})
                return doc

        class RacingDb:
            def __init__(self, inner):
                self._inner = inner
                self.categories = RacingCategories(inner.categories)

            def __getitem__(self, name):
                return self._inner[name]

            def __getattr__(self, name):
                return getattr(self._inner, name)

        with pytest.raises(ce.CategoryVersionConflict):
            await original_read(RacingDb(db), cat, {"name": "Racing"})
        assert raced["done"] is True  # the race really happened
        events = await db[ce.EVENTS_COLLECTION].find({"categoryId": cat}).to_list(None)
        assert len(events) == 1
        assert events[0]["status"] == ce.EVENT_CONFLICT
        category = await db.categories.find_one({"_id": cat})
        assert category["name"] != "Racing"  # losing writer did not change the category
    _run(_with_db(scenario))


def test_interrupted_after_apply_is_resumed_by_recovery():
    async def scenario(db):
        cat = await _seed_category(db, version=1)
        p1 = await _seed_product(db, cat)
        p2 = await _seed_product(db, cat)
        # Simulate a crash after the category update and APPLIED record, before fan-out.
        event, _ = await ce._record_event(db, cat, 1, 2, {"name": "Resumed"})
        await db.categories.update_one({"_id": cat}, {"$set": {"name": "Resumed", "seoVersion": 2}})
        await ce._set_event(db, event["_id"], {"status": ce.EVENT_APPLIED})
        report = await ce.recover_events(db, older_than_seconds=0)
        assert report["resumed"] == 1
        stored = await db[ce.EVENTS_COLLECTION].find_one({"_id": event["_id"]})
        assert stored["status"] == ce.EVENT_COMPLETE
        jobs = await db[q.COLLECTION_NAME].find({}, {"entityId": 1}).to_list(None)
        assert {j["entityId"] for j in jobs} == {str(p1), str(p2)}
    _run(_with_db(scenario))


def test_crash_before_category_update_is_reported_not_applied_and_not_deleted():
    async def scenario(db):
        cat = await _seed_category(db, version=1)
        event, _ = await ce._record_event(db, cat, 1, 2, {"name": "Never"})
        await db[ce.EVENTS_COLLECTION].update_one(
            {"_id": event["_id"]},
            {"$set": {"createdAt": datetime.now(timezone.utc) - timedelta(hours=1)}},
        )
        report = await ce.recover_events(db, older_than_seconds=60)
        assert report["notApplied"] == 1
        stored = await db[ce.EVENTS_COLLECTION].find_one({"_id": event["_id"]})
        assert stored["status"] == ce.EVENT_NOT_APPLIED  # kept for review, never dropped
        category = await db.categories.find_one({"_id": cat})
        assert category.get("seoVersion") == 1  # category was never changed
    _run(_with_db(scenario))


def test_fanout_resumes_from_cursor_without_duplicating_enqueues():
    async def scenario(db):
        cat = await _seed_category(db, version=1)
        for i in range(3):
            await _seed_product(db, cat, name=f"Item {i}")
        event, _ = await ce._record_event(db, cat, 1, 2, {"name": "Paged"})
        await db.categories.update_one({"_id": cat}, {"$set": {"seoVersion": 2}})
        await ce._set_event(db, event["_id"], {"status": ce.EVENT_APPLIED})
        done = await ce.fan_out_event(db, await db[ce.EVENTS_COLLECTION].find_one({"_id": event["_id"]}))
        assert done["productsEnqueued"] == 3
        # Running fan-out again (retry after completion) must not add duplicate jobs.
        await ce.fan_out_event(db, await db[ce.EVENTS_COLLECTION].find_one({"_id": event["_id"]}))
        assert await db[q.COLLECTION_NAME].count_documents({}) == 3
    _run(_with_db(scenario))


# --------------------------------------------------- publication gate (DB)

def test_category_version_never_hides_a_published_product():
    """Matching, stale and missing category stamps are all public.

    The category SEO version is reported for the SEO pipeline; it is not a public
    visibility condition, so the env flag cannot change the outcome either.
    """
    async def scenario(db):
        cat = await _seed_category(db, version=2)
        matching = await _seed_product(db, cat, stamped=2, name="Matching")
        stale = await _seed_product(db, cat, stamped=1, name="Stale")
        missing = await _seed_product(db, cat, stamped=None, name="Missing")
        for pid in (matching, stale, missing):
            await _seed_listing(db, pid)
        listed = set(await pe.publicly_listed_product_ids(db))
        assert listed == {matching, stale, missing}
    _run(_with_db(scenario, gate="enforce"))


def test_default_gate_setting_does_not_affect_publication():
    async def scenario(db):
        cat = await _seed_category(db, version=2)
        stale = await _seed_product(db, cat, stamped=1, name="Stale")
        await _seed_listing(db, stale)
        assert await pe.publicly_listed_product_ids(db) == [stale]
    _run(_with_db(scenario, gate=None))


def test_disabled_gate_keeps_other_rules_and_ignores_category_version():
    async def scenario(db):
        cat = await _seed_category(db, version=2)
        ok = await _seed_product(db, cat, stamped=None, name="Unstamped but valid")
        await _seed_listing(db, ok)
        # Other rules still apply: unverified GST listing must stay hidden.
        bad_gst = await _seed_product(db, cat, stamped=None, name="Unverified GST")
        await _seed_listing(db, bad_gst, gst_verified=False)
        # Unapproved SEO is published too: SEO status is not a visibility condition.
        unapproved = await _seed_product(db, cat, stamped=None, approved=False, name="Pending SEO")
        await _seed_listing(db, unapproved)
        listed = set(await pe.publicly_listed_product_ids(db))
        assert listed == {ok, unapproved}
        scoped = await pe.public_product_query(db, {})
        visible = {d["_id"] for d in await db.products.find(scoped).to_list(None)}
        # The GST-unverified product is the only one hidden.
        assert visible == {ok, unapproved}


def test_missing_category_does_not_hide_a_published_product():
    async def scenario(db):
        orphan_cat = ObjectId()  # category document does not exist
        pid = await _seed_product(db, orphan_cat, stamped=1, name="Orphan")
        await _seed_listing(db, pid)
        assert await pe.publicly_listed_product_ids(db) == [pid]
    _run(_with_db(scenario, gate="enforce"))


def test_aggregation_stages_enforce_gate_in_pipeline():
    async def direct(db):
        cat = await _seed_category(db, version=2)
        ok = await _seed_product(db, cat, stamped=2, name="Ok")
        stale = await _seed_product(db, cat, stamped=1, name="Stale")
        await db.sellerListings.insert_many([
            {"_id": ObjectId(), "productId": ok, "status": "active"},
            {"_id": ObjectId(), "productId": stale, "status": "active"},
        ])
        rows = await db.sellerListings.aggregate([
            {"$match": {"productId": {"$in": [ok, stale]}}},
            {"$lookup": {"from": "products", "localField": "productId", "foreignField": "_id", "as": "product_info"}},
            {"$unwind": "$product_info"},
            *ce.category_version_lookup_stages("product_info"),
        ]).to_list(None)
        assert [r["productId"] for r in rows] == [ok]
    _run(_with_db(direct, gate="enforce"))


def test_reconciler_re_enqueues_approved_product_with_stale_category_stamp():
    """Drift sweep: an APPROVED product stamped with an old category version is re-enqueued,
    while a product whose stamp matches the current version is not."""
    from services import seo_refresh_reconciler as rec

    async def scenario(db):
        cat = await _seed_category(db, version=3)
        stale = await _seed_product(db, cat, stamped=2, name="Stale Pump")
        current = await _seed_product(db, cat, stamped=3, name="Current Pump")
        # Fresh on every legacy clause (source fresh, validated), so only drift can select it.
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        await db.products.update_one({"_id": current}, {"$set": {"seoFreshAt": now, "updatedAt": now}})
        await db.products.update_one({"_id": stale}, {"$set": {"seoFreshAt": now, "updatedAt": now}})
        report = await rec.reconcile(db, apply=True, batch_size=50, max_enqueue=50)
        jobs = await db[q.COLLECTION_NAME].find({}, {"entityId": 1}).to_list(None)
        enqueued = {str(j.get("entityId")) for j in jobs}
        assert str(stale) in enqueued, report
        assert str(current) not in enqueued, report

    _run(_with_db(scenario))


def test_in_memory_helper_fails_closed_on_missing_or_non_numeric_versions():
    os.environ.pop(ce.GATE_ENV, None)
    assert ce.product_category_version_matches({"seoCategoryVersion": 2}, {"seoVersion": 2})
    assert not ce.product_category_version_matches({"seoCategoryVersion": 1}, {"seoVersion": 2})
    assert not ce.product_category_version_matches({}, {"seoVersion": 2})
    assert not ce.product_category_version_matches({"seoCategoryVersion": 2}, {})
    assert not ce.product_category_version_matches({"seoCategoryVersion": "2"}, {"seoVersion": 2})
    assert not ce.product_category_version_matches({"seoCategoryVersion": True}, {"seoVersion": True})
    assert not ce.product_category_version_matches(None, {"seoVersion": 2})
