"""
SEO worker source-fingerprint — DB-backed regression (disposable MongoDB only).

Drives the REAL process_product_job() against the disposable test database.
Requires PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME and skips otherwise.
"""
import asyncio
import os
import sys
import uuid

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402
from services import seo_refresh_worker as w  # noqa: E402
from services.seo_source_fingerprint import compute_seo_source_fingerprint  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)
if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)


def _run(coro):
    return asyncio.run(coro)


async def _with_db(fn):
    """Run ``fn`` against a fresh, uniquely named database dropped afterwards."""
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = None
    try:
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso_name]
        tag = uuid.uuid4().hex[:10]
        cat_id = ObjectId()
        await db.categories.insert_one({"_id": cat_id, "name": f"Cat {tag}"})
        return await fn(db, cat_id, tag)
    finally:
        try:
            if client is not None:
                await client.drop_database(iso_name)
        finally:
            if client is not None:
                client.close()


async def _make_product(db, cat_id, tag, **extra):
    pid = ObjectId()
    doc = {
        "_id": pid,
        "name": f"Drive {tag}",
        "description": "Industrial drive.",
        "categoryId": cat_id,
        "specifications": {"Power": "3 kW"},
        "slug": None,
        "seoVersion": 0,
    }
    doc.update(extra)
    await db.products.insert_one(doc)
    return pid


async def _run_job(db, pid):
    job = {"entityId": str(pid), "sourceUpdatedAt": None}
    return await w.process_product_job(db, job)


def test_first_run_stores_fingerprint_and_regenerates():
    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        summary = await _run_job(db, pid)
        doc = await db.products.find_one({"_id": pid})
        assert summary["regenerated"] is True
        assert doc["seoSourceFingerprint"] == compute_seo_source_fingerprint(
            {**doc}, (await db.categories.find_one({"_id": cat_id}))["name"], cat_id)
        assert doc["seoVersion"] > 0
        assert doc.get("seoTitle") and doc.get("seoDescription") and doc.get("seoContent")
    _run(_with_db(scenario))


def test_unchanged_source_with_valid_seo_is_not_regenerated():
    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        await _run_job(db, pid)
        before = await db.products.find_one({"_id": pid})
        summary = await _run_job(db, pid)
        after = await db.products.find_one({"_id": pid})
        assert summary["regenerated"] is False
        assert after["seoTitle"] == before["seoTitle"]
        assert after["seoGeneratedAt"] == before["seoGeneratedAt"]
    _run(_with_db(scenario))


def test_source_change_forces_regeneration_even_when_seo_looks_valid():
    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        await _run_job(db, pid)
        # Change source only; the stored SEO still passes should_regenerate_seo.
        await db.products.update_one({"_id": pid}, {"$set": {"description": "Completely new description text."}})
        summary = await _run_job(db, pid)
        after = await db.products.find_one({"_id": pid})
        assert summary["regenerated"] is True
        assert after["seoSourceFingerprint"] != "" and after["seoSourceFingerprint"] is not None
    _run(_with_db(scenario))


def test_manual_seo_is_never_overwritten_even_when_source_changes():
    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag, seoManuallyEdited=True, seoTitle="Hand written title")
        await db.products.update_one({"_id": pid}, {"$set": {"name": f"Renamed {tag}"}})
        summary = await _run_job(db, pid)
        after = await db.products.find_one({"_id": pid})
        assert summary["regenerated"] is False
        assert after["seoTitle"] == "Hand written title"
        assert "seoSourceFingerprint" not in after
    _run(_with_db(scenario))


def test_missing_product_is_permanent_failure():
    async def scenario(db, cat_id, tag):
        with pytest.raises(w.PermanentJobError):
            await _run_job(db, ObjectId())
    _run(_with_db(scenario))


def test_invalid_product_id_is_permanent_failure():
    async def scenario(db, cat_id, tag):
        with pytest.raises(w.PermanentJobError):
            await w.process_product_job(db, {"entityId": "not-an-object-id"})
    _run(_with_db(scenario))


def test_flag_enabled_during_generation_blocks_the_write():
    """Protection enabled after the worker read the product but before its SEO write."""

    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        products = db.products  # one collection object; motor creates new ones per access
        real_update = products.update_one
        state = {"flipped": False}

        async def flip_before_first_write(filter_doc, update_doc, *a, **k):
            # Admin enables protection between the worker's read and its conditional write.
            if not state["flipped"] and "seoTitle" in update_doc.get("$set", {}):
                state["flipped"] = True
                await real_update({"_id": pid}, {"$set": {"seoManuallyEdited": True, "seoTitle": "Hand written"}})
            return await real_update(filter_doc, update_doc, *a, **k)

        class _DB:
            def __getattr__(self, name):
                return products if name == "products" else getattr(db, name)

        products.update_one = flip_before_first_write
        try:
            summary = await _run_job(_DB(), pid)
        finally:
            products.update_one = real_update
        after = await db.products.find_one({"_id": pid})
        assert state["flipped"] is True
        assert summary["regenerated"] is False
        assert after["seoTitle"] == "Hand written"
        assert "seoSourceFingerprint" not in after
    _run(_with_db(scenario))


def test_cleared_flag_with_missing_fingerprint_is_regenerated():
    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag, seoManuallyEdited=True, seoTitle="Old manual")
        await _run_job(db, pid)  # protected: no change
        await db.products.update_one({"_id": pid}, {"$set": {"seoManuallyEdited": False}})
        summary = await _run_job(db, pid)
        after = await db.products.find_one({"_id": pid})
        assert summary["regenerated"] is True
        assert after["seoTitle"] != "Old manual"
        assert after.get("seoSourceFingerprint")
    _run(_with_db(scenario))


def test_cleared_flag_with_existing_fingerprint_and_unchanged_source_is_not_regenerated():
    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        await _run_job(db, pid)
        await db.products.update_one({"_id": pid}, {"$set": {"seoManuallyEdited": True}})
        await db.products.update_one({"_id": pid}, {"$set": {"seoManuallyEdited": False}})
        before = await db.products.find_one({"_id": pid})
        summary = await _run_job(db, pid)
        after = await db.products.find_one({"_id": pid})
        assert summary["regenerated"] is False
        assert after["seoGeneratedAt"] == before["seoGeneratedAt"]
    _run(_with_db(scenario))


def test_repeated_flag_changes_and_duplicate_jobs_do_not_churn():
    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        await _run_job(db, pid)
        for _ in range(3):
            await db.products.update_one({"_id": pid}, {"$set": {"seoManuallyEdited": True}})
            await db.products.update_one({"_id": pid}, {"$set": {"seoManuallyEdited": False}})
        first = await _run_job(db, pid)
        second = await _run_job(db, pid)
        assert second["regenerated"] is False
        assert first["regenerated"] is False  # source unchanged, fingerprint matches
    _run(_with_db(scenario))


def test_failed_generation_leaves_freshness_markers_untouched():
    from services import seo_service as ss_mod

    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        await _run_job(db, pid)
        before = await db.products.find_one({"_id": pid})
        real = ss_mod.seo_service.generate_seo_title
        ss_mod.seo_service.generate_seo_title = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            await db.products.update_one({"_id": pid}, {"$set": {"name": f"Changed {tag}"}})
            with pytest.raises(RuntimeError):
                await _run_job(db, pid)
        finally:
            ss_mod.seo_service.generate_seo_title = real
        after = await db.products.find_one({"_id": pid})
        assert after["seoFreshAt"] == before["seoFreshAt"]
        assert after["seoSourceFingerprint"] == before["seoSourceFingerprint"]
    _run(_with_db(scenario))


def _install_mid_run_hook(db, pid, change):
    """Run `change` once, right before the worker's first SEO write. Returns (db_proxy, state, restore)."""
    products = db.products
    real_update = products.update_one
    state = {"fired": False}

    async def hooked(filter_doc, update_doc, *a, **k):
        if not state["fired"] and "seoTitle" in update_doc.get("$set", {}):
            state["fired"] = True
            await real_update({"_id": pid}, change)
        return await real_update(filter_doc, update_doc, *a, **k)

    class _DB:
        def __getattr__(self, name):
            return products if name == "products" else getattr(db, name)

    products.update_one = hooked
    return _DB(), state, lambda: setattr(products, "update_one", real_update)


def test_source_change_during_generation_persists_nothing_and_stays_eligible():
    """Source edited after the worker's read but before its write: stale SEO must not persist."""

    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        before = await db.products.find_one({"_id": pid})
        proxy, state, restore = _install_mid_run_hook(
            db, pid, {"$set": {"description": "Edited mid-run description."}})
        try:
            with pytest.raises(w.StaleSourceError):
                await _run_job(proxy, pid)
        finally:
            restore()
        after = await db.products.find_one({"_id": pid})
        assert state["fired"] is True
        # Nothing from the stale generation was written.
        assert after.get("seoTitle") is None
        assert after.get("seoSourceFingerprint") is None
        assert after.get("seoFreshAt") == before.get("seoFreshAt")
        assert after["description"] == "Edited mid-run description."
        # Still eligible: the next run regenerates from the CURRENT source.
        summary = await _run_job(db, pid)
        final = await db.products.find_one({"_id": pid})
        assert summary["regenerated"] is True
        assert final["seoSourceFingerprint"] == compute_seo_source_fingerprint(
            final, (await db.categories.find_one({"_id": cat_id}))["name"], cat_id)
    _run(_with_db(scenario))


def test_source_and_manual_flag_change_together_persist_nothing():
    """Both protections race at once: no generated SEO, no freshness marker, product stays manual."""

    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        proxy, state, restore = _install_mid_run_hook(
            db, pid, {"$set": {"description": "Second edit.", "seoManuallyEdited": True}})
        try:
            with pytest.raises(w.StaleSourceError):
                await _run_job(proxy, pid)
        finally:
            restore()
        after = await db.products.find_one({"_id": pid})
        assert state["fired"] is True
        assert after.get("seoTitle") is None
        assert after.get("seoSourceFingerprint") is None
        assert after["seoManuallyEdited"] is True
    _run(_with_db(scenario))


def test_flag_enabled_before_markers_only_write_blocks_validation_write():
    """Markers-only path (SEO already fresh): protection enabled after the read must not
    have its validation recomputed or its freshness markers written."""

    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        await _run_job(db, pid)  # first run stores valid SEO and fingerprint
        products = db.products
        real_update = products.update_one
        state = {"fired": False}

        async def flip_before_markers(filter_doc, update_doc, *a, **k):
            fields = update_doc.get("$set", {})
            if not state["fired"] and "seoValidationStatus" in fields and "seoTitle" not in fields:
                state["fired"] = True
                await real_update({"_id": pid}, {"$set": {"seoManuallyEdited": True}})
            return await real_update(filter_doc, update_doc, *a, **k)

        class _DB:
            def __getattr__(self, name):
                return products if name == "products" else getattr(db, name)

        before = await db.products.find_one({"_id": pid})
        products.update_one = flip_before_markers
        try:
            summary = await _run_job(_DB(), pid)
        finally:
            products.update_one = real_update
        after = await db.products.find_one({"_id": pid})
        assert state["fired"] is True
        assert summary["regenerated"] is False
        assert after["seoValidatedAt"] == before["seoValidatedAt"]
        assert after["seoFreshAt"] == before["seoFreshAt"]
    _run(_with_db(scenario))
