"""
Sitemap product source — regression tests (disposable MongoDB only).

Runs against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME. Skips when unset.
Each test uses a unique tag and deletes only the documents it inserted.
"""
import asyncio
import os
import uuid

import pytest
from bson import ObjectId

import os as _os
import sys as _sys
_BACKEND = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "..")
_sys.path.insert(0, _BACKEND)
_sys.path.insert(0, _os.path.join(_BACKEND, "tests"))
from phase1_db_guard import validate_test_target
from services.sitemap_product_service import fetch_sitemap_products, SitemapProductOverflowError

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _run(coro):
    return asyncio.run(coro)


async def _eligible_listing(db, tag, product_id, status="active"):
    """Insert a GST-verified, unblocked seller and one listing for product_id."""
    seller_id = ObjectId()
    await db.users.insert_one({
        "_id": seller_id, "tag": tag, "roles": ["seller"], "isSeller": True,
        "accountStatus": "active", "isActive": True,
        "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
        "sellerStatus": "active",
        "canLogin": True, "profileComplete": True, "isEmailVerified": True, "status": "active"})
    await db.sellerListings.insert_one({
        "tag": tag, "status": status, "isActive": status == "active",
        "productId": product_id, "sellerId": seller_id, "city": "pune",
    })


def _product(tag, slug, **fields):
    # Publishable under the central policy: a category exists and the product's
    # seoCategoryVersion matches its integer seoVersion (both 1 here).
    doc = {"_id": ObjectId(), "tag": tag, "name": "p", "slug": slug, "isActive": True,
           "seoValidationStatus": "APPROVED", "seoContentVersion": "cv1", "seoValidatedContentVersion": "cv1", "categoryId": _CATEGORY_ID,
           "seoCategoryVersion": 1}
    doc.update(fields)
    return doc


_CATEGORY_ID = ObjectId()


async def _visible_slugs(build):
    """Insert via build(db, tag) into a unique database; return the visible slugs for that tag.

    The database is dropped as a whole afterwards; the shared DB_NAME is never touched.
    """
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = None
    tag = "smp-" + uuid.uuid4().hex[:8]
    try:
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        db = client[iso_name]
        await db.categories.insert_one({"_id": _CATEGORY_ID, "name": "c", "seoVersion": 1})
        await build(db, tag)
        rows = await fetch_sitemap_products(db, 1000)
        return [r["productSlug"] for r in rows if r["productSlug"].startswith(tag)], tag
    finally:
        try:
            if client is not None:
                await client.drop_database(iso_name)
        finally:
            if client is not None:
                client.close()


def test_active_product_without_listings_is_not_listed():
    async def build(db, tag):
        await db.products.insert_one(_product(tag, f"{tag}-no-listings"))

    slugs, tag = _run(_visible_slugs(build))
    assert slugs == []


def test_product_with_only_inactive_listings_is_not_listed():
    async def build(db, tag):
        pid = ObjectId()
        await db.products.insert_one(_product(tag, f"{tag}-inactive-listings", _id=pid))
        await _eligible_listing(db, tag, pid, status="inactive")

    slugs, tag = _run(_visible_slugs(build))
    assert slugs == []


def test_product_with_eligible_listing_is_listed_once():
    async def build(db, tag):
        pid = ObjectId()
        await db.products.insert_one(_product(tag, f"{tag}-eligible", _id=pid))
        await _eligible_listing(db, tag, pid)

    slugs, tag = _run(_visible_slugs(build))
    assert slugs == [f"{tag}-eligible"]


def test_inactive_product_is_not_listed():
    async def build(db, tag):
        await db.products.insert_one(_product(tag, f"{tag}-off", isActive=False))

    slugs, _ = _run(_visible_slugs(build))
    assert slugs == []


@pytest.mark.parametrize("deleted_fields", [
    {"deletedAt": "2024-01-01T00:00:00Z"},
    {"isDeleted": True},
])
def test_deleted_product_is_not_listed(deleted_fields):
    async def build(db, tag):
        await db.products.insert_one(_product(tag, f"{tag}-deleted", **deleted_fields))

    slugs, _ = _run(_visible_slugs(build))
    assert slugs == []


@pytest.mark.parametrize("bad_slug", ["", "Has Upper", "under_score", "trailing-", "-leading", "double--hyphen"])
def test_non_canonical_slug_is_not_listed(bad_slug):
    from motor.motor_asyncio import AsyncIOMotorClient

    async def run():
        iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, iso_name)
        client = None
        tag = "smp-" + uuid.uuid4().hex[:8]
        try:
            client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
            db = client[iso_name]
            await db.products.insert_one(_product(tag, bad_slug))
            # Compare against the FULL service output: no tag-based filtering of the result.
            rows = await fetch_sitemap_products(db, 1000)
            return [r["productSlug"] for r in rows if r["productSlug"] == bad_slug]
        finally:
            try:
                if client is not None:
                    await client.drop_database(iso_name)
            finally:
                if client is not None:
                    client.close()

    assert _run(run()) == []


def test_existing_eligible_product_slug_is_emitted_unchanged():
    async def build(db, tag):
        pid = ObjectId()
        await db.products.insert_one(_product(tag, f"{tag}-steel-pipe-1", _id=pid))
        await _eligible_listing(db, tag, pid)

    slugs, tag = _run(_visible_slugs(build))
    assert slugs == [f"{tag}-steel-pipe-1"]


def test_overflow_raises_instead_of_truncating():
    from motor.motor_asyncio import AsyncIOMotorClient

    async def go():
        iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, iso_name)
        client = None
        tag = "smp-" + uuid.uuid4().hex[:8]
        try:
            client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
            db = client[iso_name]
            await db.categories.insert_one({"_id": _CATEGORY_ID, "name": "c", "seoVersion": 1})
            pids = [ObjectId() for _ in range(3)]
            await db.products.insert_many([_product(tag, f"{tag}-{i}", _id=pids[i]) for i in range(3)])
            for pid in pids:
                await _eligible_listing(db, tag, pid)
            with pytest.raises(SitemapProductOverflowError):
                await fetch_sitemap_products(db, 2)
        finally:
            try:
                if client is not None:
                    await client.drop_database(iso_name)
            finally:
                if client is not None:
                    client.close()

    _run(go())
