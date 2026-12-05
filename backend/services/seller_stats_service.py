"""
F1 — PRODUCT SELLER STATS (single authoritative seller-count aggregation)
=========================================================================

One $facet aggregation per product that computes, from sellerListings:

- listingCount:         ELIGIBLE active listings (listing's seller is live and
                        not deleted / deactivated / suspended / banned / unverified).
                        This is the public number;
- totalActiveListingCount: ALL active listings, regardless of seller state
                        (internal/admin context only, never a supplier claim);
- sellerCount:          DISTINCT ELIGIBLE sellers — the authoritative number
                        displayed to buyers as the supplier count;
- verifiedSellerCount:  DISTINCT ELIGIBLE sellers whose users.gst.verified
                        is True.

Eligibility mirrors the approved Phase 1 seller rules (city_eligibility_service):
a seller is eligible only when a live seller document exists and that seller
has sellerStatus in the shared PUBLISHABLE_SELLER_STATUSES allowlist. A missing
or unknown sellerStatus is an exclusion (fail closed), matching public visibility.

Counting happens inside MongoDB ($group by sellerId) — no per-seller queries,
no Python-side fan-out, one round-trip per product.
"""

from typing import Any, Dict

from bson import ObjectId

from services.publication_eligibility import PUBLISHABLE_SELLER_STATUSES


def build_product_seller_stats_pipeline(product_id: ObjectId) -> list:
    """The single authoritative seller-stats aggregation for one product."""
    return [
        # Public listings only: an inactive listing never contributes to any count.
        {"$match": {"productId": product_id, "status": "active", "isActive": True}},
        # Left join: the listing itself always counts toward totalActiveListingCount,
        # but only listings with a live seller document can count toward a
        # seller (same exclusion as the city eligibility service's inner
        # join, expressed via the sellerEligible flag).
        {"$lookup": {
            "from": "users",
            "localField": "sellerId",
            "foreignField": "_id",
            "as": "seller",
        }},
        {"$unwind": {"path": "$seller", "preserveNullAndEmptyArrays": True}},
        {"$addFields": {
            # Central policy: GST verified AND not suspended/banned (fail closed).
            "sellerEligible": {"$and": [
                {"$ne": [{"$ifNull": ["$seller", None]}, None]},
                {"$ne": ["$seller.accountStatus", "deleted"]},
                {"$ne": ["$seller.isActive", False]},
                # Explicit allowlist, shared with the public publication policy.
                {"$in": [{"$ifNull": ["$seller.sellerStatus", None]}, list(PUBLISHABLE_SELLER_STATUSES)]},
                # GST: either representation, matching publication_eligibility.
                {"$or": [
                    {"$eq": [{"$ifNull": ["$seller.gst.verified", False]}, True]},
                    {"$eq": [{"$ifNull": ["$seller.gst.status", None]}, "verified"]},
                ]},
                {"$not": {"$in": [{"$ifNull": ["$seller.status", None]}, ["suspended", "banned"]]}},
                {"$ne": [{"$ifNull": ["$seller.isBanned", False]}, True]},
                {"$ne": [{"$ifNull": ["$seller.isSuspended", False]}, True]},
            ]},
            "sellerVerified": {"$and": [
                {"$ne": [{"$ifNull": ["$seller", None]}, None]},
                {"$or": [
                    {"$eq": [{"$ifNull": ["$seller.gst.verified", False]}, True]},
                    {"$eq": [{"$ifNull": ["$seller.gst.status", None]}, "verified"]},
                ]},
            ]},
        }},
        {"$facet": {
            "totalActiveListingCount": [{"$count": "n"}],
            "listingCount": [
                {"$match": {"sellerEligible": True}},
                {"$count": "n"},
            ],
            "sellerCount": [
                {"$match": {"sellerEligible": True}},
                {"$group": {"_id": "$sellerId"}},
                {"$count": "n"},
            ],
            "verifiedSellerCount": [
                {"$match": {"sellerEligible": True, "sellerVerified": True}},
                {"$group": {"_id": "$sellerId"}},
                {"$count": "n"},
            ],
        }},
    ]


def _facet_count(facet: Dict[str, Any], key: str) -> int:
    bucket = facet.get(key)
    if not bucket:
        return 0
    return int(bucket[0].get("n", 0))


async def fetch_product_seller_stats(db, product_id: ObjectId) -> Dict[str, int]:
    """Return {listingCount, totalActiveListingCount, sellerCount, verifiedSellerCount}.

    Never fabricates counts: every number comes from the same aggregation.
    Raises pymongo connection errors to the caller (never swallowed here).
    """
    rows = await db.sellerListings.aggregate(
        build_product_seller_stats_pipeline(ObjectId(product_id))
    ).to_list(1)
    facet = rows[0] if rows else {}
    return {
        "listingCount": _facet_count(facet, "listingCount"),
        "totalActiveListingCount": _facet_count(facet, "totalActiveListingCount"),
        "sellerCount": _facet_count(facet, "sellerCount"),
        "verifiedSellerCount": _facet_count(facet, "verifiedSellerCount"),
    }
