"""
F1 — PRODUCT SELLER STATS (single authoritative seller-count aggregation)
=========================================================================

One $facet aggregation per product that computes, from sellerListings:

- listingCount:         ELIGIBLE active listings - active, published listings
                        whose seller has verified GST. This is the public number;
- totalActiveListingCount: ALL active listings, regardless of seller state
                        (internal/admin context only, never a supplier claim);
- sellerCount:          DISTINCT ELIGIBLE sellers — the authoritative number
                        displayed to buyers as the supplier count;
- verifiedSellerCount:  DISTINCT ELIGIBLE sellers whose users.gst.verified
                        is True (the same set, so it equals sellerCount).

Eligibility is the approved public seller eligibility rule and nothing else: the
listing must be ``status == "active"`` with ``isActive == True``, and its seller
document must satisfy all nine conditions of
``publication_eligibility.seller_visibility_gates`` (applied through
``publishable_seller_match``) - the seller role; Boolean ``gst.verified``; a
non-empty ``gst.number``; ``gst.status == "verified"``; ``status`` and
``accountStatus`` both "active"; ``isActive`` true; ``deletedAt`` null or
missing; and no ban or suspension. Email verification, profile completion,
``canLogin`` and ``sellerStatus`` approval are deliberately NOT conditions: they
must never hide a published product. That predicate is applied here, not
restated, so the buyer-facing
supplier count cannot drift from what is publicly visible.

``sellerStatus`` is deliberately not part of the public rule and is not read.

Counting happens inside MongoDB ($group by sellerId) — no per-seller queries,
no Python-side fan-out, one round-trip per product.
"""

from typing import Any, Dict

from bson import ObjectId

from services.publication_eligibility import publishable_seller_match


def build_product_seller_stats_pipeline(product_id: ObjectId) -> list:
    """The single authoritative seller-stats aggregation for one product."""
    return [
        # Public listings only: an inactive listing never contributes to any count.
        {"$match": {"productId": product_id, "status": "active", "isActive": True}},
        # Left join: the listing itself always counts toward totalActiveListingCount,
        # but only listings whose seller passes the canonical public eligibility
        # match can count toward a seller. The sub-pipeline applies
        # ``publishable_seller_match`` itself, so this count and the product gate
        # share one definition of an eligible seller.
        {"$lookup": {
            "from": "users",
            "let": {"sid": "$sellerId"},
            "pipeline": [
                {"$match": {"$expr": {"$eq": ["$_id", "$$sid"]}}},
                {"$project": {"_id": 0, "seller": "$$ROOT"}},
                {"$match": publishable_seller_match("seller")},
            ],
            "as": "eligibleSeller",
        }},
        {"$addFields": {
            # Central public seller eligibility: one lookup hit means every
            # condition of the shared rule held. Nothing is re-derived here.
            "sellerEligible": {"$gt": [{"$size": "$eligibleSeller"}, 0]},
            # sellerVerified carries the same population, so it equals sellerCount.
            "sellerVerified": {"$gt": [{"$size": "$eligibleSeller"}, 0]},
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
