"""
PHASE 1 CITY ELIGIBILITY AGGREGATION
====================================
Grouped product-city eligibility for the sitemap (`mode=all`).

Approved rules (central policy: services.publication_eligibility):
- Seller included only when it satisfies the nine public conditions
  (`seller_visibility_gates`): the seller role, verified GST (flag, number and
  status), an active account (`status`, `accountStatus`, `isActive`), no
  `deletedAt`, and no governance block (`isBanned`, `isSuspended`,
  banned/suspended `status`).
  `sellerStatus`, `canLogin`, `profileComplete` and email verification are
  deliberately NOT read - none of them may hide a published product. A missing
  seller document fails closed: absence never publishes.
- Product record must exist with a non-empty slug. Product isActive/isDeleted and
  SEO state are NOT visibility restrictions.
- Listing must be status == "active" AND isActive == true.
- City: the seller's CANONICAL city (services/seller_city.py): users.profile.city
  (trimmed, lowercased); top-level users.city only when profile.city is blank.
  Listing-level city / sellerCity are NOT location sources and are ignored.
  Each seller therefore maps to exactly one city, so a conflicting listing field
  cannot count the same seller in two cities.
- city intent:      >= 1 eligible listing in the city.
- price intent:     >= 1 eligible listing with a pricingTiers[].pricePerUnit that is
                    numeric (double/int/long/decimal) and > 0. No top-level or
                    legacy `price` fallback.
- suppliers intent: >= 2 distinct eligible sellers in the city.

Counting happens inside MongoDB ($group). The city filter runs inside the
pipeline, before the limit, so the limit cannot silently drop allowed pairs.
If more than `max_pairs` groups exist, PairOverflowError is raised.
"""

from typing import Any, Dict, List

from services.seller_city import normalize_city, seller_city_expr
from services.publication_eligibility import (
    product_visibility_stage,
    publishable_seller_match,
)

NUMERIC_TYPES = ["double", "int", "long", "decimal"]


class PairOverflowError(RuntimeError):
    """Raised when eligible product-city groups exceed the configured maximum."""

    def __init__(self, count_seen: int, max_pairs: int):
        super().__init__(
            f"eligible product-city pairs exceed max_pairs={max_pairs} "
            f"(saw at least {count_seen}); refusing to return partial data"
        )
        self.count_seen = count_seen
        self.max_pairs = max_pairs


def _canonical_city_expr() -> Dict[str, Any]:
    """Single normalised canonical seller city ('' when the seller has none)."""
    return seller_city_expr("$seller")


def build_eligibility_pipeline(allowed_cities: List[str], max_pairs: int) -> List[Dict[str, Any]]:
    """Pipeline returning one document per eligible (productSlug, city) group.

    Publication rules come from services.publication_eligibility (the central
    policy), so this path cannot disagree with the product detail/list/sitemap
    paths: an active, active-flagged listing whose seller satisfies all nine
    public seller conditions, and whose product record exists and is not
    soft-deleted.
    """
    return [
        {"$match": {"status": "active", "isActive": True}},
        {"$lookup": {"from": "users", "localField": "sellerId", "foreignField": "_id", "as": "seller"}},
        {"$unwind": "$seller"},  # inner join: listings with no seller document are dropped
        # Central seller policy: the full nine public seller conditions
        # (roles, GST verification, account state, deletion, governance block).
        {"$match": publishable_seller_match("seller")},
        {"$lookup": {"from": "products", "localField": "productId", "foreignField": "_id", "as": "product_info"}},
        {"$unwind": "$product_info"},
        # Central product policy: the record must exist and not be soft-deleted
        # (isDeleted not true, deletedAt null). Nothing else is read.
        product_visibility_stage("product_info"),
        {"$addFields": {"product": "$product_info"}},
        {"$match": {
            "product.slug": {"$nin": [None, ""]},
        }},
        {"$addFields": {"sellerCity": _canonical_city_expr()}},
        {"$match": {"sellerCity": {"$in": [normalize_city(c) for c in allowed_cities if normalize_city(c)]}}},
        {"$addFields": {
            "hasValidPrice": {"$anyElementTrue": [{
                "$map": {
                    "input": {"$ifNull": ["$pricingTiers", []]},
                    "as": "t",
                    "in": {"$and": [
                        {"$in": [{"$type": "$$t.pricePerUnit"}, NUMERIC_TYPES]},
                        {"$gt": ["$$t.pricePerUnit", 0]},
                    ]},
                }
            }]},
        }},
        {"$group": {
            "_id": {"productSlug": "$product.slug", "city": "$sellerCity"},
            "listings": {"$sum": 1},
            "pricedListings": {"$sum": {"$cond": ["$hasValidPrice", 1, 0]}},
            "sellerIds": {"$addToSet": "$sellerId"},
            "lastModified": {"$max": "$updatedAt"},
        }},
        {"$project": {
            "_id": 0,
            "productSlug": "$_id.productSlug",
            "city": "$_id.city",
            "listings": 1,
            "pricedListings": 1,
            "supplierCount": {"$size": "$sellerIds"},
            "lastModified": 1,
        }},
        {"$sort": {"productSlug": 1, "city": 1}},
        {"$limit": max_pairs + 1},  # one extra row detects overflow; never silent truncation
    ]


async def fetch_eligible_pairs(db, allowed_cities: List[str], max_pairs: int) -> List[Dict[str, Any]]:
    """Run the grouped pipeline and return per-pair intent flags.

    Raises PairOverflowError when more than `max_pairs` eligible groups exist.
    """
    pipeline = build_eligibility_pipeline(allowed_cities, max_pairs)
    rows = await db.sellerListings.aggregate(pipeline, allowDiskUse=True).to_list(None)
    if len(rows) > max_pairs:
        raise PairOverflowError(len(rows), max_pairs)

    out = []
    for r in rows:
        out.append({
            "productSlug": r["productSlug"],
            "citySlug": r["city"],
            "lastModified": r["lastModified"].isoformat() if r.get("lastModified") else None,
            "listings": r["listings"],
            "cityEligible": r["listings"] >= 1,
            "priceEligible": r["pricedListings"] >= 1,
            "suppliersEligible": r["supplierCount"] >= 2,
        })
    return out
