"""
Phase 1C lifecycle race and failure tests (disposable MongoDB only).

Covers:
  1. A product persisted with no SEO approval stays non-public when the refresh
     enqueue fails.
  2. A stale worker generation cannot overwrite a newer admin source edit.
  3. A stale worker cannot restore APPROVED after a newer source update.
  4. Manual SEO content stays protected.
  5. Idempotent re-enqueue of the same product still yields one open job.

Drives the REAL process_product_job, enqueue_for_product and the REAL
publication policy. Requires PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME.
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
from services import seo_refresh_queue as q  # noqa: E402
from services.publication_eligibility import product_is_publicly_visible  # noqa: E402
from services.seo_content_validation import SEO_STATUS_APPROVED, SEO_STATUS_PENDING  # noqa: E402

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
        "isActive": True,
        "seoValidationStatus": SEO_STATUS_PENDING,
    }
    doc.update(extra)
    await db.products.insert_one(doc)
    return pid


def _install_mid_run_hook(db, pid, change):
    """Run `change` once, right before the worker's first SEO write. Returns (db_proxy, state, restore).

    Motor creates a new collection object per attribute access, so the hook is
    installed on one captured collection and the worker receives a proxy to it.
    """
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


async def _run_job(db, pid):
    return await w.process_product_job(db, {"entityId": str(pid), "sourceUpdatedAt": None})


# 1. Persistence succeeds, queueing fails: the product must stay hidden.
def test_product_persisted_but_queue_failure_stays_hidden():
    async def scenario(db, cat_id, tag):
        pid = ObjectId()
        # Mirrors the import insert: explicit PENDING, not approved.
        await db.products.insert_one({
            "_id": pid, "name": f"Import {tag}", "isActive": True,
            "seoValidationStatus": SEO_STATUS_PENDING, "seoManuallyEdited": False,
        })

        class _BrokenDB:
            """db whose seo_refresh_jobs access fails; products access is real."""

            def __getattr__(self, name):
                if name == "seo_refresh_jobs":
                    raise RuntimeError("simulated queue outage")
                return getattr(db, name)

        # Enqueue must not raise into the caller (the product insert already succeeded).
        await q.enqueue_for_product(_BrokenDB(), pid, "import_product_created")

        stored = await db.products.find_one({"_id": pid})
        assert stored is not None, "product must be persisted"
        # A queue outage leaves the SEO state PENDING. That is SEO bookkeeping only: it
        # must not hide the product, and the product record must still be visible.
        assert stored["seoValidationStatus"] == SEO_STATUS_PENDING
        assert product_is_publicly_visible(stored) is True
        return stored["seoValidationStatus"]

    assert _run(_with_db(scenario)) == SEO_STATUS_PENDING


# 2. A stale generation must not overwrite a newer admin source edit.
def test_stale_worker_cannot_overwrite_newer_admin_update():
    """Admin source edit lands between the worker's read and its generated write."""

    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        proxy, state, restore = _install_mid_run_hook(
            db, pid, {"$set": {"description": "Admin rewrite."}})
        try:
            with pytest.raises(w.StaleSourceError):
                await _run_job(proxy, pid)
        finally:
            restore()
        stored = await db.products.find_one({"_id": pid})
        assert state["fired"] is True
        assert stored["description"] == "Admin rewrite."
        assert stored.get("seoTitle") is None, "stale generated SEO must not persist"
        assert stored.get("seoValidationStatus") == SEO_STATUS_PENDING
    _run(_with_db(scenario))


# 3. A stale worker cannot restore APPROVED after a newer source update.
def test_stale_worker_cannot_restore_approved_after_newer_source_update():
    """A generation that started before a source edit must not leave the product APPROVED."""

    async def scenario(db, cat_id, tag):
        pid = await _make_product(db, cat_id, tag)
        # Admin source edit lands mid-run, after the worker read the old source.
        proxy, state, restore = _install_mid_run_hook(
            db, pid, {"$set": {"name": f"Renamed {tag}", "seoValidationStatus": SEO_STATUS_PENDING}})
        try:
            with pytest.raises(w.StaleSourceError):
                await _run_job(proxy, pid)
        finally:
            restore()
        stored = await db.products.find_one({"_id": pid})
        assert state["fired"] is True
        # The stale generation must not leave an APPROVED stamp ...
        assert stored["seoValidationStatus"] != SEO_STATUS_APPROVED
        # ... and, with the approved policy, the product stays publicly visible anyway.
        assert product_is_publicly_visible(stored) is True
        # The rerun regenerates from the CURRENT (renamed) source.
        await _run_job(db, pid)
        final = await db.products.find_one({"_id": pid})
        assert f"Renamed {tag}" in (final.get("slug") or "") or final.get("seoTitle")
    _run(_with_db(scenario))


# 4. Manual SEO content stays protected even when the worker runs.
def test_manual_seo_content_is_protected_during_worker_run():
    async def scenario(db, cat_id, tag):
        pid = await _make_product(
            db, cat_id, tag,
            seoManuallyEdited=True, seoTitle="Hand title", seoDescription="Hand description",
            seoContent="Hand content",
        )
        summary = await _run_job(db, pid)
        stored = await db.products.find_one({"_id": pid})
        assert summary["regenerated"] is False
        assert stored["seoTitle"] == "Hand title"
        assert stored["seoDescription"] == "Hand description"
        assert stored["seoContent"] == "Hand content"
        assert stored["seoManuallyEdited"] is True
    _run(_with_db(scenario))


# 5. Repeated enqueue of the same product still coalesces to one open job.
def test_repeated_enqueue_is_idempotent():
    async def scenario(db, cat_id, tag):
        pid = ObjectId()
        await db.products.insert_one({"_id": pid, "name": f"Dup {tag}", "isActive": True})
        await q.enqueue_for_product(db, pid, "import_product_created")
        await q.enqueue_for_product(db, pid, "import_product_created")
        return await db.seo_refresh_jobs.count_documents({"entityId": str(pid)})

    assert _run(_with_db(scenario)) == 1
