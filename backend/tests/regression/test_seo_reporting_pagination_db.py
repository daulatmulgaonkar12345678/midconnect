"""
M1-M4 reporting and pagination (disposable MongoDB only).

M1  manual-review and eligible products around the batch cap: manual-review rows are never
    enqueued and never starve valid drift across pages.
M2  migration classification counts sum to the number scanned.
M3  reconciler report keys keep their documented meaning (stale, manualReview, enqueued).
M4  an approval transition on a category-drifted product is picked up by the drift scan.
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
from services import seo_refresh_reconciler as rec  # noqa: E402
from services import seo_category_version_migration as mig  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")
NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _with_db(fn):
    async def go():
        from motor.motor_asyncio import AsyncIOMotorClient
        iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, iso)
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        try:
            return await fn(client[iso])
        finally:
            await client.drop_database(iso)
            client.close()
    return asyncio.run(go())


async def _manual_review_products(db, n):
    """APPROVED products whose category reference is structurally invalid (missing category)."""
    for _ in range(n):
        await db.products.insert_one({
            "_id": ObjectId(), "name": "orphan", "isActive": True, "seoValidationStatus": "APPROVED",
            "categoryId": ObjectId(), "seoCategoryVersion": 1, "seoFreshAt": NOW, "updatedAt": NOW})


async def _drift_products(db, n, cat_id):
    for _ in range(n):
        await db.products.insert_one({
            "_id": ObjectId(), "name": "drift", "isActive": True, "seoValidationStatus": "APPROVED",
            "categoryId": cat_id, "seoCategoryVersion": 1, "seoFreshAt": NOW, "updatedAt": NOW})


async def _drain(db, batch, max_enqueue=50):
    after, enqueued, manual_total, passes = None, 0, 0, 0
    while True:
        r = await rec.reconcile(db, apply=True, batch_size=batch, max_enqueue=max_enqueue, after_id=after)
        enqueued += r["enqueued"]
        manual_total += r["manualReview"]
        passes += 1
        if r["done"] or passes > 50:
            return enqueued, manual_total, passes, r
        after = ObjectId(r["nextAfterId"])


# ---------------------------------------------------------------- M1

def test_m1_manual_review_rows_are_never_enqueued():
    async def scenario(db):
        await _manual_review_products(db, 6)
        enqueued, manual, _, _ = await _drain(db, batch=3)
        assert enqueued == 0
        assert manual == 6
    _with_db(scenario)


def test_m1_manual_review_rows_do_not_starve_valid_drift_across_pages():
    async def scenario(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "C", "seoVersion": 2})
        await _manual_review_products(db, 6)  # low _ids, ahead of drift rows
        await _drift_products(db, 2, cat)
        enqueued, _, passes, final = await _drain(db, batch=3)
        assert enqueued == 2, (enqueued, passes)
        assert final["done"] is True
    _with_db(scenario)


def test_m1_repeated_apply_does_not_re_enqueue_manual_review_products():
    async def scenario(db):
        await _manual_review_products(db, 4)
        first, _, _, _ = await _drain(db, batch=2)
        second, _, _, _ = await _drain(db, batch=2)
        assert first == 0 and second == 0
    _with_db(scenario)


# ---------------------------------------------------------------- M2

def test_m2_migration_classification_counts_sum_to_scanned():
    async def scenario(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "C", "seoVersion": 2})
        await _drift_products(db, 3, cat)
        await _manual_review_products(db, 2)
        report = await mig.dry_run_report(db, batch_size=50)
        assert sum(report["counts"].values()) == report["scanned"] == 5
    _with_db(scenario)


# ---------------------------------------------------------------- M3

def test_m3_report_keys_keep_their_contract():
    async def scenario(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "C", "seoVersion": 2})
        await _drift_products(db, 2, cat)
        report = await rec.reconcile(db, apply=False, batch_size=10)
        for key in ("mode", "scanned", "stale", "manualReview", "enqueued", "nextAfterId", "done"):
            assert key in report, key
        assert report["enqueued"] == 0
        assert report["stale"] == 2
    _with_db(scenario)


def test_m3_dry_run_never_enqueues_but_reports_manual_review():
    async def scenario(db):
        await _manual_review_products(db, 3)
        report = await rec.reconcile(db, apply=False, batch_size=10)
        assert report["enqueued"] == 0
        assert report["manualReview"] == 3
        assert report["stale"] >= report["manualReview"]
    _with_db(scenario)


# ---------------------------------------------------------------- M4

def test_m4_approval_transition_on_drifted_product_is_detected_by_drift_scan():
    async def scenario(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "C", "seoVersion": 5})
        pid = ObjectId()
        # PENDING with a stale stamp (1 != 5). The base stale filter already refreshes it,
        # so it is enqueued once, and the drift scan does not count it a second time.
        await db.products.insert_one({
            "_id": pid, "name": "p", "isActive": True, "seoValidationStatus": "PENDING",
            "categoryId": cat, "seoCategoryVersion": 1, "seoFreshAt": NOW, "updatedAt": NOW})
        first = await rec.reconcile(db, apply=True, batch_size=10)
        assert first["enqueued"] == 1 and first["stale"] == 1, first
        # Approval transition while still drifted: the drift scan must still pick it up.
        await db.products.update_one({"_id": pid}, {"$set": {"seoValidationStatus": "APPROVED"}})
        second = await rec.reconcile(db, apply=True, batch_size=10)
        assert second["enqueued"] == 1 and second["stale"] == 1, second
    _with_db(scenario)
