"""
GST lifecycle regression (disposable MongoDB only, 127.0.0.1:27117).

Exercises the production lifecycle functions (services/seller_listing_gst_lifecycle)
and the publication policy (services/publication_eligibility):

1. Seller GST verified with an active listing -> publicly visible.
2. GST revoked -> listing deactivated (stamped) -> publicly inaccessible.
3. Sitemap-facing eligibility excludes the product while revoked.
4. The seller-level publication check fails while revoked.
5. Re-verification restores the revoked listing to active.
6. A listing that was intentionally inactive before revocation is never reactivated.
7. A listing that was draft before revocation stays draft.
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
from services import publication_eligibility as pe  # noqa: E402
from services import seller_listing_gst_lifecycle as lc  # noqa: E402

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


async def _seller_visible(db, seller_id, product_id):
    """Public visibility for one product: publication policy over its listings."""
    seller = await db.users.find_one({"_id": seller_id})
    listings = await db.sellerListings.find({"productId": product_id}).to_list(None)
    return any(pe.listing_is_publishable(l, seller) for l in listings)


def test_gst_revoke_then_reverify_lifecycle():
    async def scenario(db):
        seller_id, product_id = ObjectId(), ObjectId()
        # A publicly eligible seller: all nine conditions of
        # services.publication_eligibility.seller_visibility_gates. sellerStatus is
        # not one of them, so the GST lifecycle alone decides visibility here.
        await db.users.insert_one({
            "_id": seller_id, "roles": ["seller"], "isSeller": True, "sellerStatus": "active",
            "status": "active", "accountStatus": "active", "isActive": True, "deletedAt": None,
            "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
        })
        await db.products.insert_one({"_id": product_id, "name": "p", "slug": "p-1", "isActive": True})
        active_id, inactive_id, draft_id = ObjectId(), ObjectId(), ObjectId()
        await db.sellerListings.insert_many([
            {"_id": active_id, "sellerId": seller_id, "productId": product_id, "status": "active", "isActive": True},
            {"_id": inactive_id, "sellerId": seller_id, "productId": product_id, "status": "inactive", "isActive": False},
            {"_id": draft_id, "sellerId": seller_id, "productId": product_id, "status": "draft", "isActive": False},
        ])

        # 1. Verified seller with an active listing is publicly visible.
        assert await _seller_visible(db, seller_id, product_id) is True

        # 2. Revoke GST: active listing deactivated and stamped.
        revoked = await lc.revoke_seller_listings(db, seller_id)
        assert revoked == 1
        await db.users.update_one({"_id": seller_id}, {"$set": {"gst.status": "rejected", "gst.verified": False}})
        assert (await db.sellerListings.find_one({"_id": active_id}))["status"] == "inactive"
        assert "gstRevokedAt" in (await db.sellerListings.find_one({"_id": active_id}))

        # 3 + 4. Publicly inaccessible while revoked (listing and seller-level policy).
        assert await _seller_visible(db, seller_id, product_id) is False
        seller = await db.users.find_one({"_id": seller_id})
        assert pe.seller_is_publishable(seller) is False

        # 5. Re-verify: only the revoked listing is restored.
        restored = await lc.restore_seller_listings(db, seller_id)
        assert restored == 1
        await db.users.update_one({"_id": seller_id}, {"$set": {"gst.status": "verified", "gst.verified": True}})
        restored_doc = await db.sellerListings.find_one({"_id": active_id})
        assert restored_doc["status"] == "active"
        assert "gstRevokedAt" not in restored_doc
        assert await _seller_visible(db, seller_id, product_id) is True

        # 6 + 7. Pre-revocation inactive and draft listings are never reactivated.
        assert (await db.sellerListings.find_one({"_id": inactive_id}))["status"] == "inactive"
        assert (await db.sellerListings.find_one({"_id": draft_id}))["status"] == "draft"

    _run(_with_db(scenario))


def test_revoke_does_not_stamp_listings_that_were_not_active():
    async def scenario(db):
        seller_id = ObjectId()
        await db.sellerListings.insert_many([
            {"sellerId": seller_id, "status": "inactive", "isActive": False},
            {"sellerId": seller_id, "status": "draft", "isActive": False},
        ])
        assert await lc.revoke_seller_listings(db, seller_id) == 0
        assert await db.sellerListings.count_documents({"gstRevokedAt": {"$exists": True}}) == 0

    _run(_with_db(scenario))


def test_restore_ignores_listings_without_revocation_marker():
    async def scenario(db):
        seller_id = ObjectId()
        await db.sellerListings.insert_one(
            {"sellerId": seller_id, "status": "inactive", "isActive": False}
        )
        assert await lc.restore_seller_listings(db, seller_id) == 0
        assert (await db.sellerListings.find_one({"sellerId": seller_id}))["status"] == "inactive"

    _run(_with_db(scenario))
