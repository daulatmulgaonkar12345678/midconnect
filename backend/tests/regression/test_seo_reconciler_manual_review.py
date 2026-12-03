"""
Reconciler manual-review classification for structurally unrepairable category drift.

A missing category document, or a category without a numeric seoVersion, cannot be fixed
by a refresh: the worker restamps the same None value. These products must be counted in
``manualReview``, never enqueued, and must not churn on every apply pass. Legitimate drift
(numeric version mismatch, or a missing product stamp with a valid category version) must
still be detected and enqueued.

DB-backed tests run the real ``reconcile()`` against the disposable MongoDB and skip when
PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME are unset.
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

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


# ---------------------------------------------------------- pure classification

def test_missing_category_document_needs_manual_review():
    assert rec.category_needs_manual_review(None) is True


def test_category_without_numeric_version_needs_manual_review():
    assert rec.category_needs_manual_review({"_id": 1}) is True
    assert rec.category_needs_manual_review({"seoVersion": None}) is True
    assert rec.category_needs_manual_review({"seoVersion": "3"}) is True
    assert rec.category_needs_manual_review({"seoVersion": True}) is True


def test_category_with_numeric_version_is_repairable_not_manual_review():
    assert rec.category_needs_manual_review({"seoVersion": 3}) is False


# ---------------------------------------------------------- disposable DB helpers

def _product(cat_id, **extra):
    base = {
        "_id": ObjectId(), "name": f"p-{uuid.uuid4().hex[:6]}", "isActive": True,
        "updatedAt": T, "seoFreshAt": T, "seoValidationStatus": "APPROVED",
        "categoryId": cat_id,
    }
    base.update(extra)
    return base


async def _snapshot_protected(db):
    """Business and SEO fields that the reconciler must never change."""
    out = {}
    async for p in db.products.find({}):
        out[str(p["_id"])] = {
            k: p.get(k) for k in (
                "seoValidationStatus", "seoCategoryVersion", "seoTitle", "seoDescription",
                "seoContent", "seoFreshAt", "updatedAt", "name", "price", "sellerStatus",
                "gst", "categoryId",
            )
        }
    return out


def _with_db(seed):
    """Run ``seed(db)`` then return an async runner bound to an isolated database."""
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)

    async def run(coro_fn):
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso]
        try:
            await seed(db)
            return await coro_fn(db)
        finally:
            await client.drop_database(iso)
            client.close()

    return run


# ---------------------------------------------------------- dry-run classification

def test_dry_run_counts_missing_category_as_stale_and_manual_review_not_enqueued():
    cat_missing = ObjectId()
    prod = _product(cat_missing, seoCategoryVersion=2)

    async def seed(db):
        await db.products.insert_one(dict(prod))

    async def go(db):
        return await rec.reconcile(db, apply=False)

    report = asyncio.run(_with_db(seed)(go))
    assert report["stale"] == 1
    assert report["manualReview"] == 1
    assert report["enqueued"] == 0


def test_dry_run_counts_category_without_version_as_stale_and_manual_review():
    cat = ObjectId()
    prod = _product(cat, seoCategoryVersion=2)

    async def seed(db):
        await db.categories.insert_one({"_id": cat})
        await db.products.insert_one(dict(prod))

    async def go(db):
        return await rec.reconcile(db, apply=False)

    report = asyncio.run(_with_db(seed)(go))
    assert report["stale"] == 1
    assert report["manualReview"] == 1
    assert report["enqueued"] == 0


# ---------------------------------------------------------- apply: repeated passes

def test_repeated_apply_never_enqueues_manual_review_products():
    cat_missing = ObjectId()
    cat_noversion = ObjectId()
    manual_a = _product(cat_missing, seoCategoryVersion=2)
    manual_b = _product(cat_noversion, seoCategoryVersion=2)

    async def seed(db):
        await db.categories.insert_one({"_id": cat_noversion})
        await db.products.insert_many([dict(manual_a), dict(manual_b)])

    async def go(db):
        reports = []
        for _ in range(3):
            reports.append(await rec.reconcile(db, apply=True, batch_size=50, max_enqueue=50))
        jobs = await db.seo_refresh_jobs.count_documents({})
        return reports, jobs

    reports, jobs = asyncio.run(_with_db(seed)(go))
    for r in reports:
        assert r["manualReview"] == 2, r
        assert r["enqueued"] == 0, r
    assert jobs == 0, "manual-review products must never be enqueued, however often reconciled"


# ---------------------------------------------------------- apply: legitimate drift

def test_valid_numeric_version_mismatch_is_still_enqueued():
    cat = ObjectId()
    drift = _product(cat, seoCategoryVersion=1)

    async def seed(db):
        await db.categories.insert_one({"_id": cat, "seoVersion": 2})
        await db.products.insert_one(dict(drift))

    async def go(db):
        report = await rec.reconcile(db, apply=True, batch_size=50, max_enqueue=50)
        ids = {str(j.get("entityId")) for j in await db.seo_refresh_jobs.find({}).to_list(100)}
        return report, ids

    report, ids = asyncio.run(_with_db(seed)(go))
    assert report["stale"] == 1
    assert report["manualReview"] == 0
    assert report["enqueued"] == 1
    assert str(drift["_id"]) in ids


def test_missing_product_stamp_with_valid_category_version_is_still_enqueued():
    cat = ObjectId()
    unstamped = _product(cat)  # no seoCategoryVersion

    async def seed(db):
        await db.categories.insert_one({"_id": cat, "seoVersion": 2})
        await db.products.insert_one(dict(unstamped))

    async def go(db):
        report = await rec.reconcile(db, apply=True, batch_size=50, max_enqueue=50)
        ids = {str(j.get("entityId")) for j in await db.seo_refresh_jobs.find({}).to_list(100)}
        return report, ids

    report, ids = asyncio.run(_with_db(seed)(go))
    assert report["manualReview"] == 0
    assert report["enqueued"] == 1
    assert str(unstamped["_id"]) in ids


# ---------------------------------------------------------- cursor and resume

def test_manual_review_does_not_stall_pagination_and_resume_reaches_valid_drift():
    """A batch of manual-review products must not hide valid drift further along the _id order."""
    cat_missing = ObjectId()
    cat_ok = ObjectId()
    manual = [_product(cat_missing, seoCategoryVersion=2) for _ in range(3)]
    valid = _product(cat_ok, seoCategoryVersion=1)
    # Ensure the valid drift product sorts after the manual-review ones.
    valid["_id"] = ObjectId()

    async def seed(db):
        await db.categories.insert_one({"_id": cat_ok, "seoVersion": 2})
        await db.products.insert_many([dict(p) for p in manual] + [dict(valid)])

    async def go(db):
        enqueued_ids = set()
        after = None
        passes = 0
        while True:
            report = await rec.reconcile(db, apply=True, batch_size=2, max_enqueue=10, after_id=after)
            passes += 1
            enqueued_ids |= {str(j.get("entityId")) for j in await db.seo_refresh_jobs.find({}).to_list(100)}
            if report["done"] or passes > 20:
                return report, enqueued_ids, passes
            after = ObjectId(report["nextAfterId"])

    report, enqueued_ids, passes = asyncio.run(_with_db(seed)(go))
    assert passes <= 20, "pagination must terminate"
    assert str(valid["_id"]) in enqueued_ids, "valid drift after manual-review rows was skipped"
    for p in manual:
        assert str(p["_id"]) not in enqueued_ids


def test_capped_apply_resumes_without_skipping_eligible_products():
    cat = ObjectId()
    eligible = [_product(cat, seoCategoryVersion=1) for _ in range(3)]

    async def seed(db):
        await db.categories.insert_one({"_id": cat, "seoVersion": 2})
        await db.products.insert_many([dict(p) for p in eligible])

    async def go(db):
        first = await rec.reconcile(db, apply=True, batch_size=10, max_enqueue=2)
        second = await rec.reconcile(
            db, apply=True, batch_size=10, max_enqueue=2,
            after_id=ObjectId(first["nextAfterId"]),
        )
        ids = {str(j.get("entityId")) for j in await db.seo_refresh_jobs.find({}).to_list(100)}
        return first, second, ids

    first, second, ids = asyncio.run(_with_db(seed)(go))
    assert first["enqueued"] == 2 and first["done"] is False
    assert second["enqueued"] == 1
    assert ids == {str(p["_id"]) for p in eligible}


# ---------------------------------------------------------- protected fields

def test_reconciler_never_changes_product_category_approval_or_seo_fields():
    cat_missing = ObjectId()
    cat_ok = ObjectId()
    manual = _product(cat_missing, seoCategoryVersion=2, seoTitle="T", seoDescription="D",
                      seoContent={"body": "x"}, price=100, sellerStatus="ACTIVE")
    drift = _product(cat_ok, seoCategoryVersion=1, seoTitle="T2", seoDescription="D2")

    async def seed(db):
        await db.categories.insert_one({"_id": cat_ok, "seoVersion": 2})
        await db.products.insert_many([dict(manual), dict(drift)])

    async def go(db):
        before = await _snapshot_protected(db)
        await rec.reconcile(db, apply=True, batch_size=50, max_enqueue=50)
        await rec.reconcile(db, apply=True, batch_size=50, max_enqueue=50)
        after = await _snapshot_protected(db)
        return before, after

    before, after = asyncio.run(_with_db(seed)(go))
    assert before == after, "reconciler must not alter product, category, approval or SEO fields"
