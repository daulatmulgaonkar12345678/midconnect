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

from bson import Decimal128

from services.seller_city import normalize_city, seller_city_expr
from services.publication_eligibility import (
    product_visibility_stage,
    publishable_seller_match,
)

NUMERIC_TYPES = ["double", "int", "long", "decimal"]


# The "a price counts only when it is numeric and > 0" test as an aggregation
# expression over one listing's ``pricingTiers``: ``$$tierValid``.
_TIER_PRICE_VALID_EXPR = {"$and": [
    {"$in": [{"$type": "$$t.pricePerUnit"}, NUMERIC_TYPES]},
    {"$gt": ["$$t.pricePerUnit", 0]},
]}

# Lowest valid price for ONE listing, as a scalar, or null when it has none.
#
# This must be evaluated per document. Passing a ``$map`` straight to the ``$min``
# accumulator yields a LIST (``[120]``), not 120, which surfaced in the API as
# ``minPrice: [120]``; the scalar is produced here and the accumulator then takes
# ``{"$min": "$listingMinPrice"}``. Nulls are ignored by that accumulator, so a
# listing with no countable price never affects the city's minimum.
_LISTING_MIN_PRICE_EXPR = {"$cond": [
    {"$eq": [
        {"$size": {"$filter": {
            "input": {"$ifNull": ["$pricingTiers", []]},
            "as": "t",
            "cond": _TIER_PRICE_VALID_EXPR,
        }}},
        0,
    ]},
    None,
    {"$min": {"$map": {
        "input": {"$filter": {
            "input": {"$ifNull": ["$pricingTiers", []]},
            "as": "t",
            "cond": _TIER_PRICE_VALID_EXPR,
        }},
        "as": "t",
        "in": "$$t.pricePerUnit",
    }}},
]}


def valid_price_values(pricing_tiers) -> List[float]:
    """The ONE definition of "a price that counts", for every city surface.

    A value counts only when the AS-STORED ``pricePerUnit`` is BSON-numeric
    (``NUMERIC_TYPES``: double / int / long / decimal) and strictly greater than
    zero. That is exactly the sitemap's ``hasValidPrice`` expression, evaluated
    in Python instead of a pipeline, so the page's displayed price and the
    sitemap's ``priceEligible`` flag cannot disagree.

    Everything else is skipped, never coerced:

    * the legacy ``price`` field is NOT a fallback (the sitemap does not read it);
    * strings, nulls, booleans and objects are not numbers;
    * ``bool`` is a Python ``int``, so it is excluded explicitly -- otherwise
      ``True`` would count as a price of 1;
    * NaN / infinity and non-positive values do not count;
    * a ``Decimal128`` (BSON *decimal*, one of ``NUMERIC_TYPES``) DOES count.

    A value stored as a string and annotated ``"1.5"`` therefore does NOT count
    here, matching ``$type`` on the stored document.
    """
    prices: List[float] = []
    for tier in pricing_tiers or []:
        if not isinstance(tier, dict):
            continue
        raw = tier.get("pricePerUnit")
        if isinstance(raw, Decimal128):
            # A stored BSON *decimal* is one of NUMERIC_TYPES, so it counts. It is
            # not an ``int``/``float`` instance, so without this branch the
            # aggregation would price a city that Python then rejected -- the
            # exact disagreement this shared rule exists to prevent.
            try:
                decimal_value = raw.to_decimal()
            except (TypeError, ValueError):
                continue
            if not decimal_value.is_finite():
                continue
            value = float(decimal_value)
        else:
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError, OverflowError):
                continue
        if value != value or value in (float("inf"), float("-inf")):
            continue  # NaN or infinity: not a usable price
        if value > 0:
            prices.append(value)
    return prices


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


# ---------------------------------------------------------------------------
# Single-product eligibility (shared by the city page and internal links)
# ---------------------------------------------------------------------------
#
# The sitemap rule ("cityEligible / priceEligible / suppliersEligible") is the
# canonical statement of when a product-city page exists. The city page and the
# product page's internal links must use the SAME rule, or the site advertises
# URLs that its own endpoint then 404s -- exactly the defect these helpers fix.
#
# The pipeline below is the per-product projection of build_eligibility_pipeline:
# identical listing match, identical seller lookup with the central nine-condition
# publishable_seller_match, identical canonical seller city, identical intent
# thresholds. Only the scoping differs (one product instead of every product).
_INTENT_THRESHOLDS = {
    "city": 1,         # >= 1 eligible listing in the city
    "price": 1,        # >= 1 eligible listing with a numeric price > 0
    "suppliers": 2,    # >= 2 distinct eligible sellers in the city
}


def _is_eligible_listing(extra: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """The canonical eligible-listing match (status active AND isActive true)."""
    match: Dict[str, Any] = {"status": "active", "isActive": True}
    if extra:
        match.update(extra)
    return match


async def _city_groups(db, product_id, cities: List[str] | None) -> List[Dict[str, Any]]:
    """Per (city) group for one product: listings, priced listings, distinct sellers.

    ``cities`` is an optional normalized-city allow-list; None means every city
    the product has eligible supply in. Groups with no canonical city (seller has
    neither profile.city nor users.city) are dropped, never invented.
    """
    city_match: Dict[str, Any] = {"sellerCity": {"$ne": ""}}
    if cities:
        wanted = [normalize_city(c) for c in cities if normalize_city(c)]
        if not wanted:
            return []
        city_match = {"sellerCity": {"$in": wanted}}

    pipeline = [
        {"$match": _is_eligible_listing({"productId": product_id})},
        {"$lookup": {"from": "users", "localField": "sellerId", "foreignField": "_id", "as": "seller"}},
        {"$unwind": "$seller"},  # inner join: a listing with no seller document is dropped
        {"$match": publishable_seller_match("seller")},  # the central 9 public conditions
        {"$addFields": {"sellerCity": _canonical_city_expr()}},
        {"$match": city_match},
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
            # Minimum valid price for THIS listing, as a scalar. It must be
            # computed per document: used directly as the ``$min`` accumulator
            # body, a ``$map`` returns a LIST (``[120]``) rather than 120, which
            # leaked into the API as ``minPrice: [120]``. Null means "no price
            # that counts"; the ``$min`` accumulator ignores nulls, so one
            # unpriced listing cannot drag the city's minimum down or to null.
            "listingMinPrice": _LISTING_MIN_PRICE_EXPR,
        }},
        {"$group": {
            "_id": "$sellerCity",
            "listings": {"$sum": 1},
            "pricedListings": {"$sum": {"$cond": ["$hasValidPrice", 1, 0]}},
            "sellerIds": {"$addToSet": "$sellerId"},
            # Minimum over the per-listing scalars above, i.e. over the SAME
            # "counts only when numeric and > 0" rule as ``valid_price_values``
            # and the sitemap's hasValidPrice, so a city cannot display a price
            # while the sitemap calls it price-ineligible (or the reverse).
            "minPrice": {"$min": "$listingMinPrice"},
        }},
        {"$project": {
            "_id": 0,
            "city": "$_id",
            "listings": 1,
            "pricedListings": 1,
            "supplierCount": {"$size": "$sellerIds"},
            # Emit a plain double (or null), never a raw Decimal128: a ``decimal``
            # tier is a valid price, but a Decimal128 is not JSON-serializable and
            # would make this row disagree in TYPE with the page's minPrice, which
            # is the float produced by ``valid_price_values``.
            "minPrice": {"$convert": {
                "input": "$minPrice", "to": "double", "onError": None, "onNull": None,
            }},
        }},
        {"$sort": {"supplierCount": -1, "listings": -1, "city": 1}},
    ]
    return await db.sellerListings.aggregate(pipeline, allowDiskUse=True).to_list(None)


def intent_flags(group: Dict[str, Any] | None) -> Dict[str, bool]:
    """The canonical intent verdict for one city group (all False when absent)."""
    if not group:
        return {"cityEligible": False, "priceEligible": False, "suppliersEligible": False}
    return {
        "cityEligible": group.get("listings", 0) >= _INTENT_THRESHOLDS["city"],
        "priceEligible": group.get("pricedListings", 0) >= _INTENT_THRESHOLDS["price"],
        "suppliersEligible": group.get("supplierCount", 0) >= _INTENT_THRESHOLDS["suppliers"],
    }


# Intents that carry their own supply threshold. The remaining supported intents
# (buy / wholesale / cheap) add no evidence a searcher cannot get from the city
# page, so they are never advertised as city+intent URLs -- the same reason the
# sitemap never submits them (frontend INTENT_ELIGIBILITY_FIELD).
INTENT_ELIGIBILITY_FLAG = {
    "price": "priceEligible",
    "suppliers": "suppliersEligible",
}


async def city_intent_eligibility(
    db, product_id, city: str, intents: List[str] | None = None
) -> Dict[str, Any]:
    """Eligibility for ONE product-city pair, including per-intent verdicts.

    Returns ``{"city", "sellerCount", "listings", "minPrice", "flags"}`` where
    ``flags[id]`` is True only when that intent's distinct requirement is met
    (from the intent's own definition in ``INTENT_ELIGIBILITY_FLAG``). A city
    whose canonical match finds nothing returns all-False flags and a zero
    seller count -- the caller then 404s, which is the correct answer.
    """
    normalized = normalize_city(city)
    groups = await _city_groups(db, product_id, [normalized]) if normalized else []
    group = groups[0] if groups else None
    flags = intent_flags(group)
    eligible_intents: Dict[str, bool] = {}
    for intent in (intents or list(INTENT_ELIGIBILITY_FLAG)):
        flag = INTENT_ELIGIBILITY_FLAG.get(intent)
        eligible_intents[intent] = bool(flag and flags[flag])
    return {
        "city": normalized,
        "sellerCount": (group or {}).get("supplierCount", 0),
        "listings": (group or {}).get("listings", 0),
        "minPrice": (group or {}).get("minPrice"),
        "flags": flags,
        "intents": eligible_intents,
    }


async def eligible_cities_for_product(db, product_id, intents: List[str] | None = None) -> List[Dict[str, Any]]:
    """Every city of one product with eligible supply, plus per-intent verdicts.

    Sorted by distinct eligible seller count (descending), then city name, so
    internal links are stable and lead with the strongest supply. This is the
    ONLY source of a city link: a city is advertised exactly when it appears
    here, and the city endpoint answers 200 for exactly the same set.
    """
    groups = await _city_groups(db, product_id, None)
    out: List[Dict[str, Any]] = []
    for group in groups:
        flags = intent_flags(group)
        if not flags["cityEligible"]:
            continue
        eligible_intents: Dict[str, bool] = {}
        for intent in (intents or list(INTENT_ELIGIBILITY_FLAG)):
            flag = INTENT_ELIGIBILITY_FLAG.get(intent)
            eligible_intents[intent] = bool(flag and flags[flag])
        out.append({
            "city": group["city"],
            "sellerCount": group.get("supplierCount", 0),
            "listings": group.get("listings", 0),
            "minPrice": group.get("minPrice"),
            "flags": flags,
            "intents": eligible_intents,
        })
    return out
