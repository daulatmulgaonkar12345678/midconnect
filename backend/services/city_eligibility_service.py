"""
PHASE 1 CITY ELIGIBILITY AGGREGATION
====================================
Grouped product-city eligibility for the sitemap (`mode=all`).

Approved rules:
- Seller excluded when users.accountStatus == "deleted", users.isActive == false,
  or users.sellerStatus in {"suspended", "banned"}.
  A missing sellerStatus is NOT an exclusion. canLogin is not an exclusion.
- Product must be active (isActive != false) with a non-empty slug.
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
    PUBLISHABLE_SELLER_STATUSES,
    product_visibility_stage,
    publishable_seller_match,
)
from services.seo_category_events import category_version_lookup_stages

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
    policy) and services.seo_category_events (category-version gate), so this
    path cannot be weaker than the product detail/list/sitemap paths.
    """
    return [
        {"$match": {"status": "active", "isActive": True}},
        {"$lookup": {"from": "users", "localField": "sellerId", "foreignField": "_id", "as": "seller"}},
        {"$unwind": "$seller"},  # inner join: listings with no seller document are dropped
        {"$match": {
            "seller.accountStatus": {"$ne": "deleted"},
            "seller.isActive": {"$ne": False},
            "seller.sellerStatus": {"$in": list(PUBLISHABLE_SELLER_STATUSES)},
        }},
        # Central seller policy: GST verified (either representation), not suspended/banned.
        {"$match": publishable_seller_match("seller")},
        {"$lookup": {"from": "products", "localField": "productId", "foreignField": "_id", "as": "product_info"}},
        {"$unwind": "$product_info"},
        # Central product policy: not deleted/inactive and SEO APPROVED.
        product_visibility_stage("product_info"),
        # Category exists and product seoCategoryVersion == category seoVersion (fail closed).
        *category_version_lookup_stages("product_info"),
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
