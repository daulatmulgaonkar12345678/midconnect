"""
Category SEO version migration: restamp-only, dry-run, bounded, idempotent,
rollback, and public-visibility consistency.

DB-backed. Runs ONLY against the disposable test MongoDB named by
PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME (validated by phase1_db_guard).
Each test uses a fresh, uniquely named database that is dropped afterwards.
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
from services import publication_eligibility as pe  # noqa: E402
from services.seo_source_fingerprint import compute_seo_source_fingerprint  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")
NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)
if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)


# ------------------------------------------------------------- harness

async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    prior = os.environ.pop(ce.GATE_ENV, None)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
    try:
        return await fn(client[iso])
    finally:
        try:
            await client.drop_database(iso)
        finally:
            client.close()
            if prior is not None:
                os.environ[ce.GATE_ENV] = prior


def _run(fn):
    return asyncio.run(_with_db(fn))


def _fingerprinted(product, category_name, category_id):
    """Stored fingerprint computed exactly as the worker does."""
    return compute_seo_source_fingerprint(product, category_name, category_id)


async def _seed(db, *, cat_version=3, cat_name="Pumps", stamp=None, status="APPROVED",
                fp_fresh=True, seo_version=8, content_version="cv1", extra=None):
    cat_id = ObjectId()
    cat = {"_id": cat_id, "name": cat_name, "slug": f"{cat_name.lower()}-{uuid.uuid4().hex[:6]}"}
    if cat_version is not None:
        cat["seoVersion"] = cat_version
    await db.categories.insert_one(cat)
    pid = ObjectId()
    product = {
        "_id": pid, "name": f"Pump {uuid.uuid4().hex[:6]}", "description": "A pump.",
        "specifications": {"power": "1hp"}, "manufacturer": "Acme", "productType": "pump",
        "attributes": {}, "categoryId": cat_id, "isActive": True, "isDeleted": False,
        "deletedAt": None, "slug": f"pump-{uuid.uuid4().hex[:6]}",
        "seoValidationStatus": status, "seoVersion": seo_version,
        "seoContentVersion": content_version, "seoTitle": "T", "seoDescription": "D",
        "seoContent": "C", "seoFreshAt": NOW, "updatedAt": NOW,
    }
    if fp_fresh:
        product["seoSourceFingerprint"] = _fingerprinted(product, cat_name, cat_id)
    if stamp is not None:
        product["seoCategoryVersion"] = stamp
    if extra:
        product.update(extra)
    await db.products.insert_one(product)
    return cat_id, pid


async def _seed_listing(db, product_id, *, gst_verified=True, seller_status="active"):
    seller_id = ObjectId()
    # A publicly eligible seller: all nine conditions of
    # services.publication_eligibility.seller_visibility_gates. sellerStatus keeps
    # the approval-style value the caller passes; it is not a visibility condition.
    await db.users.insert_one({
        "_id": seller_id, "roles": ["seller"], "isSeller": True,
        "gst": {"verified": gst_verified, "number": "27AAAAA0000A1Z5", "status": "verified"},
        "sellerStatus": seller_status, "status": "active",
        "accountStatus": "active", "isActive": True, "deletedAt": None,
    })
    await db.sellerListings.insert_one({
        "_id": ObjectId(), "productId": product_id, "sellerId": seller_id,
        "status": "active", "isActive": True,
    })


async def _snapshot(db, pid):
    return await db.products.find_one({"_id": pid})


# ------------------------------------------------------------- classification

def test_1_matching_stamp_remains_unchanged():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=3)
        before = await _snapshot(db, pid)
        report = await mig.execute_restamp_batch(db)
        assert report["restamped"] == 0
        assert report["counts"]["ALREADY_CURRENT"] == 1
        assert await _snapshot(db, pid) == before
    _run(scenario)


def test_2_approved_missing_stamp_restamped_when_fingerprint_current():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None)
        report = await mig.execute_restamp_batch(db)
        assert report["restamped"] == 1
        assert (await _snapshot(db, pid))["seoCategoryVersion"] == 3
    _run(scenario)


def test_3_outdated_fingerprint_is_not_restamped():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None, extra={"seoSourceFingerprint": "stale"})
        report = await mig.execute_restamp_batch(db)
        assert report["restamped"] == 0
        assert report["counts"]["FINGERPRINT_MISMATCH"] + report["counts"]["NEEDS_REGENERATION"] == 1
        assert "seoCategoryVersion" not in await _snapshot(db, pid)
    _run(scenario)


def test_4_rejected_product_remains_rejected_and_unstamped():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None, status="REJECTED")
        report = await mig.execute_restamp_batch(db)
        assert report["restamped"] == 0
        assert report["counts"]["REJECTED"] == 1
        after = await _snapshot(db, pid)
        assert after["seoValidationStatus"] == "REJECTED"
        assert "seoCategoryVersion" not in after
    _run(scenario)


def test_5_pending_product_remains_pending_and_unstamped():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None, status="PENDING")
        report = await mig.execute_restamp_batch(db)
        assert report["restamped"] == 0
        assert report["counts"]["NOT_APPROVED"] == 1
        assert (await _snapshot(db, pid))["seoValidationStatus"] == "PENDING"
    _run(scenario)


def test_6_missing_category_is_not_restamped():
    async def scenario(db):
        cat_id, pid = await _seed(db, cat_version=3, stamp=None)
        await db.categories.delete_one({"_id": cat_id})
        report = await mig.execute_restamp_batch(db)
        assert report["restamped"] == 0
        assert report["counts"]["CATEGORY_MISSING"] == 1
        assert "seoCategoryVersion" not in await _snapshot(db, pid)
    _run(scenario)


def test_7_missing_category_version_is_classified_and_not_initialised():
    async def scenario(db):
        cat_id, pid = await _seed(db, cat_version=None, stamp=None)
        report = await mig.execute_restamp_batch(db)
        assert report["restamped"] == 0
        assert report["counts"]["CATEGORY_VERSION_MISSING"] == 1
        cat = await db.categories.find_one({"_id": cat_id})
        assert "seoVersion" not in cat  # migration never initialises a category
    _run(scenario)


# ------------------------------------------------------ field-scope guarantees

FORBIDDEN = ("seoValidationStatus", "seoTitle", "seoDescription", "seoContent", "seoVersion",
             "seoSourceFingerprint", "seoFreshAt", "seoContentVersion", "seoManuallyEdited",
             "slug", "isActive", "isDeleted", "deletedAt", "status", "sellerStatus", "gst")


def _assert_only_stamp_changed(before, after):
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert changed <= set(mig.RESTAMP_FIELDS), changed
    for field in FORBIDDEN:
        assert before.get(field) == after.get(field), field


def test_8_9_migration_never_changes_seo_text_or_approval():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None)
        before = await _snapshot(db, pid)
        await mig.execute_restamp_batch(db)
        after = await _snapshot(db, pid)
        assert after["seoValidationStatus"] == "APPROVED"
        _assert_only_stamp_changed(before, after)
    _run(scenario)


def test_10_11_migration_never_changes_seller_gst_or_listing_fields():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None)
        await _seed_listing(db, pid, gst_verified=False, seller_status="suspended")
        listing_before = await db.sellerListings.find_one({"productId": pid})
        seller_before = await db.users.find_one({"_id": listing_before["sellerId"]})
        before = await _snapshot(db, pid)
        await mig.execute_restamp_batch(db)
        assert await db.sellerListings.find_one({"productId": pid}) == listing_before
        assert await db.users.find_one({"_id": listing_before["sellerId"]}) == seller_before
        _assert_only_stamp_changed(before, await _snapshot(db, pid))
    _run(scenario)


def test_12_dry_run_performs_zero_writes():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None)
        before = await _snapshot(db, pid)
        report = await mig.dry_run_report(db)
        assert report["counts"]["SAFE_TO_RESTAMP"] == 1
        assert await _snapshot(db, pid) == before
        assert await db[mig.LEDGER_COLLECTION].count_documents({}) == 0
        assert await db[mig.BATCH_LOG_COLLECTION].count_documents({}) == 0
    _run(scenario)


def test_13_batch_size_is_respected():
    async def scenario(db):
        for _ in range(5):
            await _seed(db, cat_version=3, stamp=None)
        report = await mig.dry_run_report(db, batch_size=2)
        assert report["scanned"] == 2
        assert report["nextAfterId"] is not None and report["done"] is False
    _run(scenario)


def test_14_repeated_execution_is_idempotent():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None)
        first = await mig.execute_restamp_batch(db)
        second = await mig.execute_restamp_batch(db)
        assert first["restamped"] == 1
        assert second["restamped"] == 0
        assert second["counts"]["ALREADY_CURRENT"] == 1
        assert (await _snapshot(db, pid))["seoCategoryVersion"] == 3
    _run(scenario)


def test_15_interrupted_execution_resumes_from_cursor():
    async def scenario(db):
        pids = []
        for _ in range(4):
            _, pid = await _seed(db, cat_version=3, stamp=None)
            pids.append(pid)
        # Simulate an interruption after the first page: resume from its cursor.
        first = await mig.execute_restamp_batch(db, batch_size=2)
        assert first["restamped"] == 2 and first["done"] is False
        resume_after = ObjectId(first["nextAfterId"])
        second = await mig.execute_restamp_batch(db, batch_size=2, after_id=resume_after)
        assert second["restamped"] == 2 and second["done"] is False
        # Final page is empty: the cursor reaches the end only then.
        third = await mig.execute_restamp_batch(db, batch_size=2, after_id=ObjectId(second["nextAfterId"]))
        assert third["scanned"] == 0 and third["done"] is True
        for pid in pids:
            assert (await _snapshot(db, pid))["seoCategoryVersion"] == 3
    _run(scenario)


def test_16_concurrent_change_prevents_stale_write():
    async def scenario(db):
        cat_id, pid = await _seed(db, cat_version=3, stamp=None)
        product = await _snapshot(db, pid)
        category = await db.categories.find_one({"_id": cat_id})
        # Another writer changes the source after classification would have read it.
        await db.products.update_one({"_id": pid}, {"$set": {"description": "changed by another writer"}})
        outcome = await mig._restamp_one(db, product, category, ObjectId())
        assert outcome == "stale_skipped"
        assert "seoCategoryVersion" not in await _snapshot(db, pid)
    _run(scenario)


def test_17_rollback_restores_only_migration_owned_changes():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None)
        _, pid2 = await _seed(db, cat_version=3, stamp=2)  # pre-existing stamp, not migrated
        report = await mig.execute_restamp_batch(db)
        batch = ObjectId(report["batchId"])
        # A later legitimate write to a field outside the migration's recorded state (not
        # SEO source, not stamp, not approval) does not invalidate the proof of state, so the
        # stamp is reverted, and that later field must survive the rollback untouched.
        await db.products.update_one({"_id": pid}, {"$set": {"later": True}})
        rolled = await mig.rollback_batch(db, batch)
        assert rolled["reverted"] == 2 and rolled["skipped"] == 0, rolled
        after1 = await _snapshot(db, pid)
        assert after1.get("later") is True
        assert "seoCategoryVersion" not in after1
        # pid2 had a pre-existing stamp (2): the migration restamped it to 3 and rollback
        # restores its previous value, 2.
        assert (await _snapshot(db, pid2))["seoCategoryVersion"] == 2
    _run(scenario)


def test_18_public_visibility_consistent_with_migration():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3, stamp=None)
        await _seed_listing(db, pid, gst_verified=True, seller_status="active")
        # The category SEO version is NOT a visibility condition
        # (publication_eligibility / listed_product_ids both document that), so an
        # unstamped category version cannot hide an already eligible product.
        assert pid in await pe.publicly_listed_product_ids(db)
        await mig.execute_restamp_batch(db)
        # Nor does restamping grant visibility: it was already public and stays public.
        assert pid in await pe.publicly_listed_product_ids(db)
        # Sitemap/public paths use the same predicate: a real governance block
        # (public condition 9) still hides the product. Approval status cannot.
        await db.users.update_many({}, {"$set": {"sellerStatus": "suspended"}})
        assert pid in await pe.publicly_listed_product_ids(db)
        await db.users.update_many({}, {"$set": {"isSuspended": True}})
        assert pid not in await pe.publicly_listed_product_ids(db)
    _run(scenario)
