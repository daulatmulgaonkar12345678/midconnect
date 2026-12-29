"""
Bulk SEO regeneration lifecycle — disposable MongoDB only.

Covers the queue-only bulk path:
  * queueing a refresh does not reset seoValidationStatus (approved SEO stays public)
  * a successful worker run replaces content, validation status, version and markers atomically
  * a failed generation never overwrites previously approved content
  * manual SEO is never regenerated
  * a material source change does not leave old approved SEO accepted silently
  * GST / listing eligibility stays an independent publication check

Drives the REAL SEORefreshQueue and process_product_job against the disposable DB.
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
        cat_id = ObjectId()
        await db.categories.insert_one({"_id": cat_id, "name": "Pumps"})
        return await fn(db, cat_id)
    finally:
        try:
            if client is not None:
                await client.drop_database(iso_name)
        finally:
            if client is not None:
                client.close()


def _approved_product(cat_id, **extra):
    pid = ObjectId()
    doc = {
        "_id": pid,
        "name": "Centrifugal Pump",
        "description": "Industrial pump.",
        "categoryId": cat_id,
        "specifications": {"Power": "3 kW"},
        "slug": "centrifugal-pump-pumps-supplier-india",
        "seoVersion": 0,
        "seoValidationStatus": "APPROVED",
        "seoTitle": "Approved title that was validated earlier",
        "seoContent": "approved content",
        "seoManuallyEdited": False,
    }
    doc.update(extra)
    return doc


async def _bulk_enqueue(db, pid):
    """The exact bulk-regenerate queue call (queue-only, no product write)."""
    from services.seo_refresh_queue import enqueue_for_product
    await enqueue_for_product(db, pid, "bulk_seo_regenerated")


async def _open_job(db, pid):
    from services.seo_refresh_queue import dedupe_key, ENTITY_PRODUCT
    return await db.seo_refresh_jobs.find_one({"dedupeKey": dedupe_key(ENTITY_PRODUCT, str(pid))})


def test_queueing_refresh_keeps_approved_seo_public():
    async def scenario(db, cat_id):
        doc = _approved_product(cat_id)
        await db.products.insert_one(doc)
        await _bulk_enqueue(db, doc["_id"])

        stored = await db.products.find_one({"_id": doc["_id"]})
        assert stored["seoValidationStatus"] == "APPROVED"
        assert stored["seoTitle"] == "Approved title that was validated earlier"
        assert await _open_job(db, doc["_id"]) is not None

    _run(_with_db(scenario))


def test_successful_worker_run_updates_content_status_version_and_markers_atomically():
    async def scenario(db, cat_id):
        from services import seo_refresh_worker as w
        doc = _approved_product(cat_id)
        await db.products.insert_one(doc)
        await _bulk_enqueue(db, doc["_id"])

        await w.process_product_job(db, {"entityId": str(doc["_id"]), "sourceUpdatedAt": None})

        stored = await db.products.find_one({"_id": doc["_id"]})
        assert stored["seoVersion"] >= 1
        assert stored["seoTitle"] != "Approved title that was validated earlier"
        assert stored["seoValidationStatus"] in ("APPROVED", "PENDING", "REJECTED")
        assert stored["seoContentVersion"]
        assert stored["seoFreshAt"] is not None
        assert stored["seoValidatedAt"] is not None
        assert stored["seoSourceFingerprint"]

    _run(_with_db(scenario))


def test_failed_generation_never_overwrites_approved_content(monkeypatch):
    async def scenario(db, cat_id):
        from services import seo_refresh_worker as w
        from services import seo_service as svc_mod

        doc = _approved_product(cat_id)
        await db.products.insert_one(doc)
        await _bulk_enqueue(db, doc["_id"])

        def boom(*_a, **_k):
            raise RuntimeError("generator failure")

        monkeypatch.setattr(svc_mod.seo_service, "generate_seo_content", boom)
        with pytest.raises(RuntimeError):
            await w.process_product_job(db, {"entityId": str(doc["_id"]), "sourceUpdatedAt": None})

        stored = await db.products.find_one({"_id": doc["_id"]})
        assert stored["seoTitle"] == "Approved title that was validated earlier"
        assert stored["seoContent"] == "approved content"
        assert stored["seoValidationStatus"] == "APPROVED"
        assert stored.get("seoFreshAt") is None

    _run(_with_db(scenario))


def test_manual_seo_is_never_regenerated_by_bulk_refresh():
    async def scenario(db, cat_id):
        from services import seo_refresh_worker as w
        doc = _approved_product(cat_id, seoManuallyEdited=True, seoTitle="Manual title")
        await db.products.insert_one(doc)
        await _bulk_enqueue(db, doc["_id"])

        await w.process_product_job(db, {"entityId": str(doc["_id"]), "sourceUpdatedAt": None})

        stored = await db.products.find_one({"_id": doc["_id"]})
        assert stored["seoTitle"] == "Manual title"
        assert stored["seoManuallyEdited"] is True

    _run(_with_db(scenario))


def test_material_source_change_is_regenerated_not_kept_silently():
    async def scenario(db, cat_id):
        from services import seo_refresh_worker as w
        doc = _approved_product(cat_id, seoSourceFingerprint="stale-fingerprint")
        await db.products.insert_one(doc)
        await _bulk_enqueue(db, doc["_id"])

        await w.process_product_job(db, {"entityId": str(doc["_id"]), "sourceUpdatedAt": None})

        stored = await db.products.find_one({"_id": doc["_id"]})
        assert stored["seoSourceFingerprint"] != "stale-fingerprint"
        assert stored["seoTitle"] != "Approved title that was validated earlier"

    _run(_with_db(scenario))


def test_gst_revocation_still_blocks_publication_after_refresh():
    async def scenario(db, cat_id):
        from services import seo_refresh_worker as w
        from services.publication_eligibility import publicly_listed_product_ids

        seller_id = ObjectId()
        # Every public seller-eligibility condition true (services/publication_eligibility
        # .seller_visibility_gates): the seller role, a non-empty GST number, verified
        # GST, an active account and no governance block. sellerStatus is retained
        # because it is the seller approval used elsewhere in this suite, even though
        # the public gate does not read it. The GST number is clearly fictional.
        await db.users.insert_one({
            "_id": seller_id,
            "roles": ["seller"],
            "gst": {
                "number": "27ABCDE1234F1Z5",
                "verified": True,
                "status": "verified",
            },
            "status": "active",
            "accountStatus": "active",
            "isActive": True,
            "deletedAt": None,
            "isBanned": False,
            "isSuspended": False,
            "sellerStatus": "active",
        })
        doc = _approved_product(cat_id)
        await db.products.insert_one(doc)
        await db.sellerListings.insert_one({
            "_id": ObjectId(), "productId": doc["_id"], "sellerId": seller_id,
            "status": "active", "isActive": True,
        })
        # Precondition: this seller and listing are publicly eligible, so the product
        # is already published. The category's SEO version is NOT a visibility
        # condition (see publication_decision.listed_product_ids), so the refresh
        # below must change the SEO content without changing this visibility.
        assert doc["_id"] in await publicly_listed_product_ids(db)
        await db.categories.update_one({"_id": cat_id}, {"$set": {"seoVersion": 1}})
        await _bulk_enqueue(db, doc["_id"])
        await w.process_product_job(db, {"entityId": str(doc["_id"]), "sourceUpdatedAt": None})
        assert doc["_id"] in await publicly_listed_product_ids(db)

        # GST revoked: the refreshed SEO must not keep the product public.
        await db.users.update_one(
            {"_id": seller_id}, {"$set": {"gst.verified": False, "gst.status": "revoked"}}
        )
        assert doc["_id"] not in await publicly_listed_product_ids(db)

    _run(_with_db(scenario))
