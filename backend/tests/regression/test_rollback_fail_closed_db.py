"""
H2 — rollback fail-closed (disposable MongoDB only).

Rollback reverts a migration-written stamp only when the product is still provably
in the state the migration recorded. Every other case is skipped with a reason and
nothing is overwritten. Runs against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME.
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
from services import seo_category_version_migration as mig  # noqa: E402
from services import seo_category_events as ce  # noqa: E402
from services.seo_source_fingerprint import compute_seo_source_fingerprint  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _run(fn):
    return asyncio.run(_with_db(fn))


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
    try:
        return await fn(client[iso])
    finally:
        try:
            await client.drop_database(iso)
        finally:
            client.close()


async def _snapshot(db, pid):
    return await db.products.find_one({"_id": pid})


async def _seed(db, *, cat_version=3, cat_name="Pumps", stamp=None, status="APPROVED"):
    """Approved product with a current fingerprint, mirroring the migration fixture."""
    cat_id = ObjectId()
    await db.categories.insert_one({"_id": cat_id, "name": cat_name, "seoVersion": cat_version})
    pid = ObjectId()
    validated_at = datetime(2026, 6, 1, tzinfo=timezone.utc)
    product = {
        "_id": pid, "name": f"Pump {uuid.uuid4().hex[:6]}", "description": "A pump.",
        "specifications": {"power": "1hp"}, "manufacturer": "Acme", "productType": "pump",
        "attributes": {}, "categoryId": cat_id, "isActive": True, "isDeleted": False,
        "deletedAt": None, "slug": f"pump-{uuid.uuid4().hex[:6]}",
        "seoValidationStatus": status, "seoVersion": 8, "seoContentVersion": "cv1",
        "seoTitle": "T", "seoDescription": "D", "seoContent": "C",
        "seoValidatedAt": validated_at, "seoFreshAt": validated_at, "updatedAt": validated_at,
    }
    product["seoSourceFingerprint"] = compute_seo_source_fingerprint(product, cat_name, cat_id)
    if stamp is not None:
        product["seoCategoryVersion"] = stamp
    await db.products.insert_one(product)
    return cat_id, pid


async def _migrate(db, **kwargs):
    """Run one forward restamp batch and return its batch id."""
    report = await mig.execute_restamp_batch(db, **kwargs)
    assert report["restamped"] >= 1, report
    return ObjectId(report["batchId"])


# 1. Successful rollback when nothing has changed.
def test_rollback_reverts_untouched_products():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None)
        batch = await _migrate(db)
        result = await mig.rollback_batch(db, batch)
        assert result["reverted"] == 1 and result["skipped"] == 0, result
        after = await _snapshot(db, pid)
        assert "seoCategoryVersion" not in after
        assert mig.MIGRATION_MARKER_FIELD not in after
    _run(scenario)


# 2. Worker re-stamp after migration (same version, new marker) must not qualify.
def test_worker_restamp_with_unchanged_version_blocks_rollback():
    async def scenario(db):
        cat_id, pid = await _seed(db, cat_version=3, stamp=None)
        batch = await _migrate(db)
        # Worker regenerates/re-stamps: same category version, new marker timestamp.
        later = ObjectId()
        await db.products.update_one(
            {"_id": pid},
            {"$set": {"seoCategoryVersion": 3, mig.MIGRATION_MARKER_FIELD: {"batchId": later, "at": "later"}}})
        result = await mig.rollback_batch(db, batch)
        assert result["reverted"] == 0 and result["skipped"] == 1, result
        assert (await _snapshot(db, pid))["seoCategoryVersion"] == 3
    _run(scenario)


# 3. Product reapproval after migration: a fresh approval writes a new validation
# timestamp, so the migration-time state can no longer be proven and rollback is blocked.
def test_reapproval_after_migration_blocks_rollback():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None, status="APPROVED")
        batch = await _migrate(db)
        later = datetime(2026, 7, 1, tzinfo=timezone.utc)
        await db.products.update_one({"_id": pid}, {"$set": {"seoValidatedAt": later}})
        result = await mig.rollback_batch(db, batch)
        assert result["reverted"] == 0 and result["skipped"] == 1, result
        assert result["skippedDetails"][0]["reason"] == "SEO was revalidated or reapproved after the migration"
        assert (await _snapshot(db, pid))["seoCategoryVersion"] == 3
    _run(scenario)


# 4. Source fingerprint change after migration.
def test_source_fingerprint_change_after_migration_blocks_rollback():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None)
        batch = await _migrate(db)
        await db.products.update_one({"_id": pid}, {"$set": {"seoSourceFingerprint": "changed"}})
        result = await mig.rollback_batch(db, batch)
        assert result["reverted"] == 0 and result["skipped"] == 1, result
        assert result["skippedDetails"][0]["reason"] == "source fingerprint changed after the migration"
        assert (await _snapshot(db, pid))["seoCategoryVersion"] == 3
    _run(scenario)


# 5. Category version change after migration.
def test_category_version_change_after_migration_blocks_rollback():
    async def scenario(db):
        cat_id, pid = await _seed(db, cat_version=3, stamp=None)
        batch = await _migrate(db)
        await db.categories.update_one({"_id": cat_id}, {"$set": {"seoVersion": 4}})
        result = await mig.rollback_batch(db, batch)
        assert result["reverted"] == 0 and result["skipped"] == 1, result
        assert (await _snapshot(db, pid))["seoCategoryVersion"] == 3
    _run(scenario)


# 6. Category reference change after migration.
def test_category_reference_change_after_migration_blocks_rollback():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None)
        batch = await _migrate(db)
        other = ObjectId()
        await db.categories.insert_one({"_id": other, "name": "Other", "seoVersion": 3})
        await db.products.update_one({"_id": pid}, {"$set": {"categoryId": other}})
        result = await mig.rollback_batch(db, batch)
        assert result["reverted"] == 0 and result["skipped"] == 1, result
        assert result["skippedDetails"][0]["reason"] == "product category reference changed after the migration"
    _run(scenario)


# 7. Partial rollback: some products safe, others not.
def test_partial_rollback_reverts_safe_and_skips_changed():
    async def scenario(db):
        _, safe = await _seed(db, cat_version=3, stamp=None)
        _, changed = await _seed(db, cat_version=3, stamp=None)
        batch = await _migrate(db)
        await db.products.update_one({"_id": changed}, {"$set": {"seoSourceFingerprint": "drifted"}})
        result = await mig.rollback_batch(db, batch)
        assert result["reverted"] == 1 and result["skipped"] == 1, result
        assert "seoCategoryVersion" not in await _snapshot(db, safe)
        assert (await _snapshot(db, changed))["seoCategoryVersion"] == 3
    _run(scenario)


# Scope: a batch never rolls back another batch's products.
def test_rollback_never_touches_other_batches():
    async def scenario(db):
        _, first = await _seed(db, cat_version=3, stamp=None)
        batch1 = await _migrate(db)
        _, second = await _seed(db, cat_version=3, stamp=None)
        batch2 = await _migrate(db, after_id=None)
        assert batch1 != batch2
        result = await mig.rollback_batch(db, batch1)
        assert result["reverted"] == 1
        assert (await _snapshot(db, second))["seoCategoryVersion"] == 3
        assert "seoCategoryVersion" not in await _snapshot(db, first)
    _run(scenario)


# Fail-closed: a ledger row with no recorded write snapshot is never reverted.
def test_missing_recorded_snapshot_fails_closed():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None)
        batch = await _migrate(db)
        await db[mig.LEDGER_COLLECTION].update_one(
            {"batchId": batch, "productId": pid}, {"$unset": {"writtenAt": "", "writtenFingerprint": ""}})
        result = await mig.rollback_batch(db, batch)
        assert result["reverted"] == 0 and result["skipped"] == 1, result
        assert (await _snapshot(db, pid))["seoCategoryVersion"] == 3
    _run(scenario)
