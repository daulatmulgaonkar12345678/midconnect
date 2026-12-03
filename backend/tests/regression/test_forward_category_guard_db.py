"""
H4 — forward category-version guard: the guarded write re-checks everything that
classification relied on, and skips the product safely when any of it changed.

Disposable MongoDB only (PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME).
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
from services.seo_source_fingerprint import compute_seo_source_fingerprint  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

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


async def _seed(db, cat_version=3):
    cat_id = ObjectId()
    await db.categories.insert_one({"_id": cat_id, "name": "Pumps", "seoVersion": cat_version})
    pid = ObjectId()
    validated = datetime(2026, 6, 1, tzinfo=timezone.utc)
    product = {
        "_id": pid, "name": f"Pump {uuid.uuid4().hex[:6]}", "description": "A pump.",
        "specifications": {"power": "1hp"}, "manufacturer": "Acme", "productType": "pump",
        "attributes": {}, "categoryId": cat_id, "isActive": True, "isDeleted": False,
        "deletedAt": None, "slug": "pump", "seoValidationStatus": "APPROVED",
        "seoVersion": 8, "seoContentVersion": "cv1", "seoValidatedAt": validated,
    }
    product["seoSourceFingerprint"] = compute_seo_source_fingerprint(product, "Pumps", cat_id)
    await db.products.insert_one(product)
    return cat_id, pid


async def _classified(db, pid):
    """Read the product and its category exactly as classification does."""
    product = await db.products.find_one({"_id": pid})
    category = await db.categories.find_one({"_id": product["categoryId"]})
    verdict = mig.classify_product(product, category)
    assert verdict["classification"] == mig.SAFE_TO_RESTAMP, verdict
    return product, category, verdict


def test_category_version_bump_between_classification_and_write_is_skipped():
    async def scenario(db):
        cat_id, pid = await _seed(db, cat_version=3)
        product, category, verdict = await _classified(db, pid)
        # A concurrent category change lands after classification (version 3 -> 4).
        await db.categories.update_one({"_id": cat_id}, {"$set": {"seoVersion": 4}})
        outcome = await mig._restamp_one(db, product, category, ObjectId(),
                                         classified_version=verdict["expectedCategoryVersion"])
        assert outcome == "stale_skipped"
        assert "seoCategoryVersion" not in await db.products.find_one({"_id": pid})
    _with_db(scenario)


def test_category_deleted_between_classification_and_write_is_skipped():
    async def scenario(db):
        cat_id, pid = await _seed(db, cat_version=3)
        product, category, verdict = await _classified(db, pid)
        await db.categories.delete_one({"_id": cat_id})
        outcome = await mig._restamp_one(db, product, category, ObjectId(),
                                         classified_version=verdict["expectedCategoryVersion"])
        assert outcome == "stale_skipped"
        assert "seoCategoryVersion" not in await db.products.find_one({"_id": pid})
    _with_db(scenario)


def test_source_change_between_classification_and_write_is_skipped():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3)
        product, category, verdict = await _classified(db, pid)
        await db.products.update_one({"_id": pid}, {"$set": {"description": "edited after classify"}})
        outcome = await mig._restamp_one(db, product, category, ObjectId(),
                                         classified_version=verdict["expectedCategoryVersion"])
        assert outcome == "stale_skipped"
        assert "seoCategoryVersion" not in await db.products.find_one({"_id": pid})
    _with_db(scenario)


def test_approval_revoked_between_classification_and_write_is_skipped():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3)
        product, category, verdict = await _classified(db, pid)
        await db.products.update_one({"_id": pid}, {"$set": {"seoValidationStatus": "PENDING"}})
        outcome = await mig._restamp_one(db, product, category, ObjectId(),
                                         classified_version=verdict["expectedCategoryVersion"])
        assert outcome == "stale_skipped"
        after = await db.products.find_one({"_id": pid})
        assert "seoCategoryVersion" not in after
        assert after["seoValidationStatus"] == "PENDING"
    _with_db(scenario)


def test_unchanged_state_still_restamps_with_classified_version():
    async def scenario(db):
        _, pid = await _seed(db, cat_version=3)
        product, category, verdict = await _classified(db, pid)
        outcome = await mig._restamp_one(db, product, category, ObjectId(),
                                         classified_version=verdict["expectedCategoryVersion"])
        assert outcome == "restamped"
        assert (await db.products.find_one({"_id": pid}))["seoCategoryVersion"] == 3
    _with_db(scenario)


def test_concurrent_execute_batches_never_stamp_a_stale_version():
    """Concurrency regression: a category bump lands while a forward batch runs.

    Every product this batch stamps must carry the category version that was current
    when it was written; nothing ends up stamped with an outdated version.
    """
    async def scenario(db):
        cat_id, _ = await _seed(db, cat_version=3)
        for _ in range(4):
            await db.products.insert_one({
                "_id": ObjectId(), "name": f"Pump {uuid.uuid4().hex[:6]}", "description": "d",
                "specifications": {}, "manufacturer": "A", "productType": "p", "attributes": {},
                "categoryId": cat_id, "isActive": True, "isDeleted": False, "deletedAt": None,
                "slug": f"s-{uuid.uuid4().hex[:6]}", "seoValidationStatus": "APPROVED",
                "seoVersion": 8, "seoContentVersion": "cv1",
                "seoValidatedAt": datetime(2026, 6, 1, tzinfo=timezone.utc),
            })
        # Fingerprint every product now that the category name is fixed.
        async for p in db.products.find({"categoryId": cat_id}):
            await db.products.update_one(
                {"_id": p["_id"]},
                {"$set": {"seoSourceFingerprint": compute_seo_source_fingerprint(p, "Pumps", cat_id)}})

        async def bump():
            await asyncio.sleep(0)
            await db.categories.update_one({"_id": cat_id}, {"$set": {"seoVersion": 4}})

        # Eligibility is judged by the central predicate; it must not change because of the run.
        before = {p["_id"]: (p.get("seoValidationStatus"), p.get("isActive"), p.get("isDeleted"))
                  async for p in db.products.find({"categoryId": cat_id})}

        _, report = await asyncio.gather(bump(), mig.execute_restamp_batch(db, batch_size=100))
        final_version = (await db.categories.find_one({"_id": cat_id}))["seoVersion"]
        assert final_version == 4

        # Two valid orderings exist. Either the bump lands before classification (the batch
        # classifies and stamps against 4) or after (the batch stamps against 3, or skips).
        # The invariants below hold for both orderings.
        assert report["restamped"] + report["staleSkipped"] <= 5
        ledger = [r async for r in db[mig.LEDGER_COLLECTION].find({"batchId": ObjectId(report["batchId"])})]
        ledger_by_pid = {r["productId"]: r for r in ledger}
        applied = [r for r in ledger if r["status"] == "APPLIED"]
        assert len(applied) == report["restamped"]
        assert not [r for r in ledger if r["status"] == "PENDING"]
        assert report["restamped"] + report["staleSkipped"] <= len(ledger) + report["counts"]["ALREADY_CURRENT"] + report["counts"]["NOT_APPROVED"]

        stamped = 0
        async for p in db.products.find({"categoryId": cat_id}):
            stamp = p.get("seoCategoryVersion")
            # Only versions the category actually held during this run may be stamped.
            assert stamp in (None, 3, 4), stamp
            row = ledger_by_pid.get(p["_id"])
            if stamp is not None and row is not None and row["status"] == "APPLIED":
                # The ledger records the exact stamp written, and it matches the product.
                assert row["newSeoCategoryVersion"] == stamp
                stamped += 1
            elif row is not None:
                # A skipped product must not carry a stamp from this batch.
                assert row["status"] == "SKIPPED_STALE"
                assert p.get("seoCategoryVersion") is None
            # Publication eligibility inputs are unchanged for every product.
            assert (p.get("seoValidationStatus"), p.get("isActive"), p.get("isDeleted")) == before[p["_id"]]
        assert stamped == report["restamped"]
    _with_db(scenario)
