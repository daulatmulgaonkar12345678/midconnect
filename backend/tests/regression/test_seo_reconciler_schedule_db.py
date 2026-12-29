"""
SEO reconciler scheduling (disposable MongoDB only, 127.0.0.1:27117).

Covers the scheduled path: one bounded tick per call, durable cursor resume after
a simulated restart, no skipped products across ticks, idempotent reruns, the
fail-closed stale check for missing validation status, and clean scheduler stop.
Drives the production run_scheduled_tick / SEOReconcilerScheduler.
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
from services import seo_refresh_queue as q  # noqa: E402
from services import seo_refresh_reconciler as rec  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

T_OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _run(coro):
    return asyncio.run(coro)


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
    db = client[iso_name]
    try:
        return await fn(db)
    finally:
        try:
            await client.drop_database(iso_name)
        finally:
            client.close()


async def _seed_stale(db, n):
    """n products that all need a refresh (no seoFreshAt). Returns their ids in _id order.

    Each product has a valid category (numeric seoVersion) and a matching stamp, so the
    only reason to refresh them is staleness. An APPROVED product with a missing or
    structurally invalid category is manual review, not a refresh, and is tested separately.
    """
    cat_id = ObjectId()
    await db.categories.insert_one({"_id": cat_id, "name": "Stale", "seoVersion": 1})
    ids = sorted(ObjectId() for _ in range(n))
    await db.products.insert_many([
        {"_id": i, "name": f"p{k}", "updatedAt": T_OLD, "isActive": True,
         "seoValidationStatus": "APPROVED", "categoryId": cat_id, "seoCategoryVersion": 1}
        for k, i in enumerate(ids)
    ])
    return ids


def test_scheduled_ticks_cover_every_product_without_skipping():
    async def scenario(db):
        ids = await _seed_stale(db, 7)
        seen = []
        ticks = 0
        while True:
            report = await rec.run_scheduled_tick(db, batch_size=3, max_enqueue=3)
            ticks += 1
            assert ticks < 20, "scheduler did not terminate"
            # Each tick's enqueues are the products in this tick's batch.
            jobs = await db.seo_refresh_jobs.find({}, {"entityId": 1}).to_list(None)
            seen = sorted({j["entityId"] for j in jobs})
            if report["done"]:
                break
        return ids, seen, ticks

    ids, seen, ticks = _run(_with_db(scenario))
    assert seen == sorted(str(i) for i in ids), "a product was skipped"
    assert ticks >= 3  # 7 products, batch 3 -> multiple bounded ticks


def test_cursor_resumes_after_simulated_restart():
    async def scenario(db):
        await _seed_stale(db, 5)
        first = await rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2)
        saved = await rec.load_cursor(db)
        # Simulate restart: a brand-new call with no in-memory state.
        second = await rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2)
        return first, saved, second

    first, saved, second = _run(_with_db(scenario))
    assert first["nextAfterId"] is not None
    assert str(saved) == first["nextAfterId"]
    assert second["resumedFrom"] == first["nextAfterId"]


def test_rerun_after_completion_is_idempotent():
    async def scenario(db):
        await _seed_stale(db, 3)
        while not (await rec.run_scheduled_tick(db, batch_size=10, max_enqueue=10))["done"]:
            pass
        before = await db.seo_refresh_jobs.count_documents({})
        await rec.run_scheduled_tick(db, batch_size=10, max_enqueue=10)
        await rec.run_scheduled_tick(db, batch_size=10, max_enqueue=10)
        after = await db.seo_refresh_jobs.count_documents({})
        return before, after

    before, after = _run(_with_db(scenario))
    assert after == before, "re-running a completed pass created duplicate jobs"


def test_missing_or_unknown_validation_status_is_stale_fail_closed():
    async def scenario(db):
        fresh = ObjectId()
        missing = ObjectId()
        unknown = ObjectId()
        # A product is only "fresh" when it is also at the deployed SEO version:
        # one below it is a migration candidate by design.
        from services.seo_service import SEO_VERSION
        await db.products.insert_many([
            {"_id": fresh, "name": "fresh", "updatedAt": T_OLD, "seoFreshAt": T_OLD + (datetime(2026, 2, 1, tzinfo=timezone.utc) - T_OLD),
             "isActive": True, "seoValidationStatus": "APPROVED",
             "seoVersion": SEO_VERSION, "seoAttemptedVersion": SEO_VERSION},
            {"_id": missing, "name": "nostatus", "updatedAt": T_OLD, "seoFreshAt": T_OLD + (datetime(2026, 2, 1, tzinfo=timezone.utc) - T_OLD),
             "isActive": True},
            {"_id": unknown, "name": "weird", "updatedAt": T_OLD, "seoFreshAt": T_OLD + (datetime(2026, 2, 1, tzinfo=timezone.utc) - T_OLD),
             "isActive": True, "seoValidationStatus": "MAYBE"},
        ])
        found = await db.products.find(rec._stale_filter(), {"_id": 1}).to_list(None)
        return {str(d["_id"]) for d in found}, fresh, missing, unknown

    stale, fresh, missing, unknown = _run(_with_db(scenario))
    assert str(missing) in stale
    assert str(unknown) in stale
    assert str(fresh) not in stale


def test_scheduler_starts_ticks_and_stops_cleanly():
    async def scenario(db):
        await _seed_stale(db, 2)
        sched = rec.SEOReconcilerScheduler(db, interval=0.05, batch_size=10, max_enqueue=10)
        await sched.start()
        await asyncio.sleep(0.3)
        was_running = sched.running
        await sched.stop(timeout=5)
        return was_running, sched.running, await db.seo_refresh_jobs.count_documents({})

    was_running, still_running, jobs = _run(_with_db(scenario))
    assert was_running is True
    assert still_running is False
    assert jobs >= 1
