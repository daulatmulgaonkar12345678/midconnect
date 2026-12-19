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


async def _refresh_city_counts(db, seller_id: ObjectId) -> None:
    """Recompute the seller's city counter after a bulk status change.

    A GST revocation or reinstatement changes which of the seller's listings are
    `status: "active"`, which is exactly what the distinct-seller city count is
    derived from, so the counter has to be recomputed here as well. Best effort:
    the counter is derived data the admin rebuild reconciles, so a failure must
    never fail the GST operation that triggered it.
    """
    try:
        from services.seller_location_service import create_seller_location_service
        await create_seller_location_service(db).refresh_counts_for_seller(seller_id)
    except Exception:  # noqa: BLE001 - never break the caller
        pass


async def revoke_seller_listings(db, seller_id: ObjectId, now: datetime | None = None) -> int:
    """Deactivate the seller's genuinely active listings and stamp them.

    ``isActive: True`` is part of the filter: a listing whose ``status`` is
    ``"active"`` but which is already deactivated (``isActive: False``) is not
    a live listing, so GST revocation must not rewrite it (it would otherwise
    receive ``gstRevokedAt`` and be reactivated by a later restore).
    Returns the modified count.
    """
    now = now or datetime.now(timezone.utc)
    result = await db.sellerListings.update_many(
        {"sellerId": seller_id, "status": "active", "isActive": True},
        {"$set": {"status": "inactive", "gstRevokedAt": now, "updatedAt": now}},
    )
    if result.modified_count:
        await _refresh_city_counts(db, seller_id)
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
    if result.modified_count:
        await _refresh_city_counts(db, seller_id)
    return result.modified_count
