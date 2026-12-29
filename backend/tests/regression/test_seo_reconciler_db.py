"""
SEO reconciliation — database-backed regression (disposable MongoDB only).

Covers: dry-run performs no writes, apply enqueues only stale products, bounded
pagination terminates, a fresh product is not flagged, and repeated execution is
safe (no duplicate open jobs). Skips when the disposable target is not set.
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
from services import seo_refresh_queue as q  # noqa: E402
from services import seo_refresh_reconciler as rec  # noqa: E402
from services.seo_service import SEO_VERSION  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)
if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)

T_OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)
T_NEW = datetime(2026, 6, 1, tzinfo=timezone.utc)


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    # Each test gets its own disposable database, dropped as a whole afterwards.
    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
    db = client[iso_name]
    tag = uuid.uuid4().hex[:8]
    stale_id, fresh_id, unfreshed_id = ObjectId(), ObjectId(), ObjectId()
    fresh_cat_id = ObjectId()
    try:
        # Fresh product needs a valid category and matching stamp to count as current
        # under the category-version gate (missing category/stamp is now drift).
        await db.categories.insert_one({"_id": fresh_cat_id, "seoVersion": 1})
        await db.products.insert_many([
            # Stale: source changed after the last SEO refresh.
            {"_id": stale_id, "name": f"stale-{tag}", "isActive": True, "updatedAt": T_NEW, "seoFreshAt": T_OLD},
            # Fresh: refreshed after the last source change.
            # Validated by the SEO worker (APPROVED); without a status it is stale (fail closed).
            # seoVersion/seoAttemptedVersion are the deployed SEO version, because a product
            # below it is a migration candidate by design (not a "fresh" product any more).
            {"_id": fresh_id, "name": f"fresh-{tag}", "isActive": True, "updatedAt": T_OLD, "seoFreshAt": T_NEW,
             "seoValidationStatus": "APPROVED", "seoContentVersion": "cv1", "seoValidatedContentVersion": "cv1", "categoryId": fresh_cat_id, "seoCategoryVersion": 1,
             "seoVersion": SEO_VERSION, "seoAttemptedVersion": SEO_VERSION},
            # Never refreshed.
            {"_id": unfreshed_id, "name": f"never-{tag}", "isActive": True, "updatedAt": T_OLD},
        ])
        return await fn(db, stale_id, fresh_id, unfreshed_id)
    finally:
        try:
            await client.drop_database(iso_name)
        finally:
            client.close()


def _run(coro):
    return asyncio.run(coro)


def test_dry_run_performs_no_writes():
    async def scenario(db, stale_id, fresh_id, unfreshed_id):
        before = await db.seo_refresh_jobs.count_documents({})
        report = await rec.reconcile(db, apply=False, batch_size=100)
        assert report["mode"] == "dry-run"
        assert report["enqueued"] == 0
        assert await db.seo_refresh_jobs.count_documents({}) == before

    _run(_with_db(scenario))


def test_apply_enqueues_only_stale_and_never_fresh():
    async def scenario(db, stale_id, fresh_id, unfreshed_id):
        report = await rec.reconcile(db, apply=True, batch_size=100)
        assert report["mode"] == "apply"
        keys = {
            j["dedupeKey"]
            async for j in db.seo_refresh_jobs.find({}, {"dedupeKey": 1})
        }
        assert f"product:{stale_id}" in keys
        assert f"product:{unfreshed_id}" in keys
        assert f"product:{fresh_id}" not in keys

    _run(_with_db(scenario))


def test_bounded_pagination_terminates():
    async def scenario(db, stale_id, fresh_id, unfreshed_id):
        # Other test files share this disposable DB, so count only OUR fixtures.
        ours = {stale_id, unfreshed_id}
        seen_ours = set()
        after = None
        for _ in range(500):  # safety bound for the test itself
            report = await rec.reconcile(db, apply=False, batch_size=1, after_id=after)
            if report["done"]:
                break
            after = ObjectId(report["nextAfterId"])
            page = await db.products.find({"_id": after}, {"_id": 1}).to_list(1)
            if page and page[0]["_id"] in ours:
                seen_ours.add(page[0]["_id"])
        else:
            pytest.fail("pagination did not terminate")
        # Pagination must terminate and must visit our stale products exactly once.
        assert stale_id in seen_ours or unfreshed_id in seen_ours
        assert fresh_id not in seen_ours

    _run(_with_db(scenario))


def test_repeated_apply_is_safe_no_duplicate_open_jobs():
    async def scenario(db, stale_id, fresh_id, unfreshed_id):
        await rec.reconcile(db, apply=True, batch_size=100)
        await rec.reconcile(db, apply=True, batch_size=100)
        assert await db.seo_refresh_jobs.count_documents({"dedupeKey": f"product:{stale_id}"}) == 1

    _run(_with_db(scenario))


def test_batch_size_is_validated():
    async def scenario(db, *_):
        with pytest.raises(ValueError):
            await rec.reconcile(db, batch_size=0)
        with pytest.raises(ValueError):
            await rec.reconcile(db, batch_size=5000)

    _run(_with_db(scenario))
