"""
H1 regression (disposable MongoDB only): SEO freshness bookkeeping is preserved,
but it no longer decides public visibility.

The SEO pipeline still stamps PENDING on an SEO-relevant source change and the
worker still re-approves the regenerated text. What changed with the approved
public policy is the consequence: an APPROVED product no longer becomes
non-public when its source changes, its approval binding is unbound/outdated, or
its worker fails. Public visibility is decided only by

    (1) the listing's seller has users.gst.verified is True, and
    (2) an active sellerListings row (status == "active", isActive is True).

Runs against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME (127.0.0.1:27117,
midconnect_phase1_test...). Skips when unset.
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
from services.publication_eligibility import (  # noqa: E402
    PRODUCT_VISIBLE_FILTER,
    product_visible_filter,
    with_product_visibility,
)
from services.seo_content_validation import SEO_STATUS_PENDING  # noqa: E402
from services.seo_source_fingerprint import (  # noqa: E402
    PRODUCT_SOURCE_FIELDS,
    SEO_INVALIDATING_PRODUCT_FIELDS,
    seo_revocation_update,
)

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _run(coro):
    return asyncio.run(coro)


class _Harness:
    def __init__(self):
        from motor.motor_asyncio import AsyncIOMotorClient
        self.iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, self.iso_name)
        self.client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        self.db = self.client[self.iso_name]

    async def cleanup(self):
        try:
            await self.client.drop_database(self.iso_name)
        finally:
            self.client.close()


def _approved_product(**overrides):
    doc = {
        "_id": ObjectId(), "name": "Industrial Pump", "description": "Centrifugal pump.",
        "specifications": {"power": "1 hp"}, "manufacturer": "Acme", "productType": "pump",
        "attributes": {"phase": "3"}, "categoryId": ObjectId(), "slug": "industrial-pump",
        "isActive": True, "isDeleted": False, "deletedAt": None,
        "seoValidationStatus": "APPROVED", "seoSourceFingerprint": "fp-1",
        # Genuinely approved: the approval names the stored SEO text (cv1).
        "seoContentVersion": "cv1", "seoValidatedContentVersion": "cv1",
        "seoCategoryVersion": 1,
    }
    doc.update(overrides)
    return doc


async def _apply_route_write(db, product_id, update_data):
    """Persist a product write the way admin_update_product does: the same
    production revocation helper decides the extra fields, then one $set."""
    seo_update = {**update_data, **seo_revocation_update(update_data, SEO_STATUS_PENDING)}
    await db.products.update_one({"_id": product_id}, {"$set": seo_update})


async def _is_public(db, product_id):
    return await db.products.find_one(with_product_visibility({"_id": product_id})) is not None


def test_approved_product_stays_public_across_an_seo_relevant_change():
    """The SEO stamp is revoked, but the product record is still returned."""
    async def go():
        h = _Harness()
        try:
            pid = ObjectId()
            await h.db.products.insert_one(_approved_product(_id=pid))
            assert await _is_public(h.db, pid), "an existing product record must be public"
            await _apply_route_write(h.db, pid, {"name": "Renamed Pump"})
            # The SEO bookkeeping did happen ...
            doc = await h.db.products.find_one({"_id": pid})
            assert doc["seoValidationStatus"] == SEO_STATUS_PENDING, "SEO revocation must still run"
            # ... and it does not hide the product.
            assert await _is_public(h.db, pid), "SEO state must not hide a published product"
            assert await h.db.products.find_one({"_id": pid}) is not None
        finally:
            await h.cleanup()
    _run(go())


@pytest.mark.parametrize("field", sorted(SEO_INVALIDATING_PRODUCT_FIELDS))
def test_each_source_field_change_keeps_the_product_visible(field):
    value = {"categoryId": ObjectId(), "specifications": {"power": "9 kW"},
             "attributes": {"phase": "1"}}.get(field, "changed value")

    async def go():
        h = _Harness()
        try:
            pid = ObjectId()
            await h.db.products.insert_one(_approved_product(_id=pid))
            assert await _is_public(h.db, pid)
            await _apply_route_write(h.db, pid, {field: value})
            assert await _is_public(h.db, pid), f"{field} change must not hide the product"
        finally:
            await h.cleanup()
    _run(go())


def test_non_source_write_keeps_product_public():
    async def go():
        h = _Harness()
        try:
            pid = ObjectId()
            await h.db.products.insert_one(_approved_product(_id=pid))
            await _apply_route_write(h.db, pid, {"isActive": True})
            assert await _is_public(h.db, pid)
        finally:
            await h.cleanup()
    _run(go())


def test_revalidation_bookkeeping_is_unchanged():
    """The SEO worker still re-approves; that is reporting, not visibility."""
    async def go():
        h = _Harness()
        try:
            pid = ObjectId()
            await h.db.products.insert_one(_approved_product(_id=pid))
            await _apply_route_write(h.db, pid, {"manufacturer": "Other"})
            assert await _is_public(h.db, pid)
            await h.db.products.update_one({"_id": pid}, {"$set": {
                "seoValidationStatus": "APPROVED", "seoValidatedContentVersion": "cv1"}})
            assert await _is_public(h.db, pid)
            doc = await h.db.products.find_one({"_id": pid})
            assert doc["seoValidationStatus"] == "APPROVED"
        finally:
            await h.cleanup()
    _run(go())


def test_visibility_filter_constant_carries_only_the_deletion_clause():
    """The product half of the policy is deletion only: no SEO, no isActive."""
    assert PRODUCT_VISIBLE_FILTER == product_visible_filter(), PRODUCT_VISIBLE_FILTER
    assert PRODUCT_VISIBLE_FILTER == {"isDeleted": {"$ne": True}, "deletedAt": None}, (
        PRODUCT_VISIBLE_FILTER
    )
    assert "seoValidationStatus" not in PRODUCT_VISIBLE_FILTER
    assert "isActive" not in PRODUCT_VISIBLE_FILTER
    # The SEO invalidating-field set itself is unchanged: revocation still works.
    assert set(PRODUCT_SOURCE_FIELDS) <= SEO_INVALIDATING_PRODUCT_FIELDS
