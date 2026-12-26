"""
Reconciler category-version drift — missing values must never look current.

Pure tests cover the helper directly. DB-backed tests run the real
``reconcile()`` in DRY-RUN mode against the disposable MongoDB, so they also prove
that no product is changed or enqueued. Skips when PHASE1_TEST_MONGO_URL /
PHASE1_TEST_DB_NAME are unset.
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

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")
T = datetime(2026, 6, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------- pure helper cases

def test_both_versions_present_and_matching_is_current():
    # Case 1: legitimate match must NOT be flagged.
    assert rec.category_version_drifted(3, 3) is False


def test_product_version_missing_is_drift():
    # Case 2: unstamped product is never current, even if the category has a version.
    assert rec.category_version_drifted(None, 3) is True


def test_category_version_missing_is_drift():
    # Case 3: a category without a seoVersion is never current.
    assert rec.category_version_drifted(3, None) is True


def test_both_missing_is_drift_not_none_equals_none():
    # The original defect: None == None made this look current.
    assert rec.category_version_drifted(None, None) is True


def test_versions_different_is_drift():
    # Case 5: mismatch.
    assert rec.category_version_drifted(2, 3) is True


def test_non_numeric_or_boolean_versions_are_drift():
    # The publication gate rejects these; the reconciler must agree.
    assert rec.category_version_drifted(True, True) is True
    assert rec.category_version_drifted("3", "3") is True


# ------------------------------------------------------------ disposable DB

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _run_reconcile_with(products, categories):
    """Seed an isolated DB, run reconcile in dry-run, return (report, product ids)."""
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)

    async def run():
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso]
        try:
            if categories:
                await db.categories.insert_many(categories)
            if products:
                await db.products.insert_many(products)
            report = await rec.reconcile(db, apply=False)
            jobs = await db.seo_refresh_jobs.count_documents({})
            return report, jobs
        finally:
            await client.drop_database(iso)
            client.close()

    return asyncio.run(run())


def _approved_product(cat_id, **extra):
    from services.seo_service import SEO_VERSION
    base = {
        "_id": ObjectId(), "name": f"p-{uuid.uuid4().hex[:6]}", "isActive": True,
        "updatedAt": T, "seoFreshAt": T, "seoValidationStatus": "APPROVED",
        "categoryId": cat_id,
        # At the deployed SEO version, so category-version drift is the ONLY reason
        # under test (a product below the deployed version is stale by design).
        "seoVersion": SEO_VERSION, "seoAttemptedVersion": SEO_VERSION,
    }
    base.update(extra)
    return base


@pytest.mark.skipif(not (URL and DB_NAME), reason="disposable DB not set")
def test_matching_versions_not_flagged_as_drift():
    cat = ObjectId()
    prod = _approved_product(cat, seoCategoryVersion=2)
    report, _ = _run_reconcile_with([prod], [{"_id": cat, "seoVersion": 2}])
    assert report["stale"] == 0


@pytest.mark.skipif(not (URL and DB_NAME), reason="disposable DB not set")
def test_product_version_missing_is_flagged_and_still_non_publishable():
    cat = ObjectId()
    prod = _approved_product(cat)  # no seoCategoryVersion stamp
    report, _ = _run_reconcile_with([prod], [{"_id": cat, "seoVersion": 2}])
    assert report["stale"] == 1


@pytest.mark.skipif(not (URL and DB_NAME), reason="disposable DB not set")
def test_category_version_missing_is_flagged():
    cat = ObjectId()
    prod = _approved_product(cat, seoCategoryVersion=2)
    report, _ = _run_reconcile_with([prod], [{"_id": cat}])  # category has no seoVersion
    assert report["stale"] == 1


@pytest.mark.skipif(not (URL and DB_NAME), reason="disposable DB not set")
def test_missing_category_document_is_flagged():
    prod = _approved_product(ObjectId(), seoCategoryVersion=2)  # category does not exist
    report, _ = _run_reconcile_with([prod], [])
    assert report["stale"] == 1


@pytest.mark.skipif(not (URL and DB_NAME), reason="disposable DB not set")
def test_different_versions_are_flagged():
    cat = ObjectId()
    prod = _approved_product(cat, seoCategoryVersion=1)
    report, _ = _run_reconcile_with([prod], [{"_id": cat, "seoVersion": 2}])
    assert report["stale"] == 1


@pytest.mark.skipif(not (URL and DB_NAME), reason="disposable DB not set")
def test_approved_product_with_missing_versions_is_not_approved_or_enqueued_in_dry_run():
    """Dry-run must never approve a product or enqueue anything, even when it is drifted."""
    from motor.motor_asyncio import AsyncIOMotorClient

    cat = ObjectId()
    prod = _approved_product(cat)
    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)

    async def run():
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso]
        try:
            await db.categories.insert_one({"_id": cat, "seoVersion": 2})
            await db.products.insert_one(dict(prod))
            await rec.reconcile(db, apply=False)
            after = await db.products.find_one({"_id": prod["_id"]})
            jobs = await db.seo_refresh_jobs.count_documents({})
            return after, jobs
        finally:
            await client.drop_database(iso)
            client.close()

    after, jobs = asyncio.run(run())
    assert after["seoValidationStatus"] == "APPROVED"   # never auto-approved or altered
    assert "seoCategoryVersion" not in after            # never stamped by the reconciler
    assert jobs == 0                                    # dry-run enqueues nothing
