"""
GST lifecycle for a seller's listings.

Revocation (GST rejected) unpublishes only the listings that are currently active,
and stamps each one with gstRevokedAt so the change can be undone precisely.

Re-verification restores only listings that carry that stamp. A listing that was
intentionally inactive or draft before revocation has no stamp and is never
reactivated by GST verification.
"""

from __future__ import annotations

from datetime import datetime, timezone

from bson import ObjectId


async def revoke_seller_listings(db, seller_id: ObjectId, now: datetime | None = None) -> int:
    """Deactivate the seller's active listings and stamp them. Returns the modified count."""
    now = now or datetime.now(timezone.utc)
    result = await db.sellerListings.update_many(
        {"sellerId": seller_id, "status": "active"},
        {"$set": {"status": "inactive", "gstRevokedAt": now, "updatedAt": now}},
    )
    return result.modified_count


async def restore_seller_listings(db, seller_id: ObjectId, now: datetime | None = None) -> int:
    """Reactivate only listings deactivated by a GST revocation. Returns the modified count."""
    now = now or datetime.now(timezone.utc)
    result = await db.sellerListings.update_many(
        {"sellerId": seller_id, "status": "inactive", "gstRevokedAt": {"$exists": True}},
        {
            "$set": {"status": "active", "publishedAt": now, "updatedAt": now},
            "$unset": {"gstRevokedAt": ""},
        },
    )
    return result.modified_count
