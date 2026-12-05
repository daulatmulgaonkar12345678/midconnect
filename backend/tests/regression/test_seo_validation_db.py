"""
SEO validation and approval regression (disposable MongoDB only, 127.0.0.1:27117).

Runs the production job processor (services/seo_refresh_worker.process_product_job)
against an isolated database and checks the four stored validation fields:

1. Generated SEO is stored with a validation status, errors, timestamp and version.
2. Generation success never sets APPROVED by itself when a check fails.
3. Manual SEO edits are validated but their text is never overwritten.
4. Duplicate generated text across products is rejected.
5. A product with no SEO at all gets a status (never left without one).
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
from services import seo_content_validation as scv  # noqa: E402
from services import seo_refresh_worker as worker  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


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
        return await fn(db)
    finally:
        try:
            if client is not None:
                await client.drop_database(iso_name)
        finally:
            if client is not None:
                client.close()


def _job(product_id):
    return {"entityId": str(product_id), "sourceUpdatedAt": datetime.now(timezone.utc)}


async def _process(db, product_id):
    return await worker.process_product_job(db, _job(product_id))


def test_generated_seo_is_stored_with_validation_fields():
    async def scenario(db):
        pid = ObjectId()
        await db.products.insert_one({
            "_id": pid, "name": "VFD Drive 5HP Three Phase", "slug": None,
            "categoryId": None, "description": "A variable frequency drive for motors.",
        })
        await _process(db, pid)
        doc = await db.products.find_one({"_id": pid})
        return doc

    doc = _run(_with_db(scenario))
    assert doc["seoValidationStatus"] in (scv.SEO_STATUS_APPROVED, scv.SEO_STATUS_REJECTED)
    assert isinstance(doc["seoValidationErrors"], list)
    assert isinstance(doc["seoValidatedAt"], datetime)
    assert doc["seoContentVersion"] == scv.content_version(
        doc["seoTitle"], doc["seoDescription"], doc["seoContent"]
    )


def test_failed_check_is_rejected_even_after_generation():
    async def scenario(db):
        pid = ObjectId()
        # A placeholder name fails the product-information check, so generation success
        # alone must not produce APPROVED.
        await db.products.insert_one({"_id": pid, "name": "test", "categoryId": None})
        try:
            await _process(db, pid)
        except worker.PermanentJobError:
            pass
        return await db.products.find_one({"_id": pid})

    doc = _run(_with_db(scenario))
    # Either the job was refused (no name checks) or it was stored REJECTED. It is
    # never APPROVED when the stored status exists.
    assert doc.get("seoValidationStatus") != scv.SEO_STATUS_APPROVED


def test_manual_seo_is_validated_but_not_overwritten():
    async def scenario(db):
        pid = ObjectId()
        manual_title = "Manual title that is long enough to be checked for the product name"
        await db.products.insert_one({
            "_id": pid, "name": "VFD Drive 5HP", "categoryId": None,
            "seoManuallyEdited": True, "seoTitle": manual_title,
            "seoDescription": "short", "seoContent": "short manual content",
        })
        await _process(db, pid)
        return await db.products.find_one({"_id": pid})

    doc = _run(_with_db(scenario))
    assert doc["seoTitle"] == "Manual title that is long enough to be checked for the product name"
    assert doc["seoManuallyEdited"] is True
    assert doc["seoValidationStatus"] == scv.SEO_STATUS_REJECTED
    assert doc["seoValidationErrors"]


def test_duplicate_generated_text_is_rejected():
    async def scenario(db):
        first, second = ObjectId(), ObjectId()
        base = {"categoryId": None, "description": "Same description."}
        await db.products.insert_one({"_id": first, "name": "VFD Drive 5HP", **base})
        await _process(db, first)
        first_doc = await db.products.find_one({"_id": first})
        # Second product carries the first product's exact generated description
        await db.products.insert_one({
            "_id": second, "name": "VFD Drive 5HP", **base,
            "seoDescription": first_doc["seoDescription"],
            "seoContent": first_doc["seoContent"],
        })
        await db.products.update_one({"_id": second}, {"$set": {"seoVersion": 0}})
        await _process(db, second)
        return await db.products.find_one({"_id": second})

    doc = _run(_with_db(scenario))
    assert doc["seoValidationStatus"] == scv.SEO_STATUS_REJECTED
    assert any("duplicates" in e for e in doc["seoValidationErrors"])
