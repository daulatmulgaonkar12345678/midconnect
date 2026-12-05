"""
Centralized publication eligibility for products and seller listings.

Every public exposure path (product detail, product list, sitemap, category/city
pages) must use these rules; no path may decide visibility on its own.

A product is publicly visible only when ALL of the following hold:
  1. The product is not deleted and not deactivated (isActive is not False).
  2. Its SEO content is approved: seoValidationStatus == "APPROVED".
  3. It has at least one listing that is active and whose seller is GST-verified
     and not suspended/banned.

The seller check is applied per listing, so a seller whose GST is revoked is
excluded even when the listing row itself still says "active".
"""

from __future__ import annotations

from typing import Any, Dict, List

SEO_APPROVED = "APPROVED"
GST_VERIFIED = "verified"
BLOCKED_SELLER_STATUSES = ("suspended", "banned")
# Authoritative persisted field is users.sellerStatus. Only these values are publishable;
# a missing or unknown value fails closed. No fallback to the legacy top-level `status`.
PUBLISHABLE_SELLER_STATUSES = ("active", "approved")

# Product-level filter: deleted / deactivated / unapproved products are never public.
PRODUCT_VISIBLE_FILTER: Dict[str, Any] = {
    "isActive": {"$ne": False},
    "isDeleted": {"$ne": True},
    "$or": [
        {"deletedAt": None},
        {"deletedAt": {"$exists": False}},
    ],
    "seoValidationStatus": SEO_APPROVED,
}


def seller_gst_is_verified(seller: Dict[str, Any] | None) -> bool:
    """True when the seller's GST is verified in either supported representation.

    Single source of truth: gst.verified is True OR gst.status == "verified".
    """
    gst = (seller or {}).get("gst") or {}
    return gst.get("verified") is True or gst.get("status") == GST_VERIFIED


def seller_is_publishable(seller: Dict[str, Any] | None) -> bool:
    """True when a seller document permits public listings."""
    if not seller:
        return False
    if not seller_gst_is_verified(seller):
        return False
    if seller.get("sellerStatus") not in PUBLISHABLE_SELLER_STATUSES:
        return False
    # Governance writes top-level `status` for suspension/ban; that block still applies.
    if seller.get("status") in BLOCKED_SELLER_STATUSES:
        return False
    if seller.get("isBanned") is True or seller.get("isSuspended") is True:
        return False
    return True


def listing_is_publishable(listing: Dict[str, Any], seller: Dict[str, Any] | None) -> bool:
    """True when a listing may be shown publicly."""
    if listing.get("status") != "active":
        return False
    if listing.get("isActive") is not True:
        return False
    return seller_is_publishable(seller)


def publicly_visible_seller_ids(listings: List[Dict[str, Any]], sellers_by_id: Dict[Any, Dict[str, Any]]) -> List[Any]:
    """Return the ids of sellers that have at least one publishable listing."""
    result = []
    for listing in listings:
        seller = sellers_by_id.get(listing.get("sellerId"))
        if listing_is_publishable(listing, seller) and listing.get("sellerId") not in result:
            result.append(listing.get("sellerId"))
    return result


def product_is_publicly_visible(product: Dict[str, Any] | None) -> bool:
    """Product-level half of the policy (SEO approval, not deleted or deactivated).

    Mirrors PRODUCT_VISIBLE_FILTER for an in-memory document. Missing or unknown
    seoValidationStatus fails closed.
    """
    if not product:
        return False
    if product.get("isActive") is False:
        return False
    if product.get("isDeleted") is True:
        return False
    if product.get("deletedAt") is not None:
        return False
    return product.get("seoValidationStatus") == SEO_APPROVED


def with_product_visibility(query: Dict[str, Any]) -> Dict[str, Any]:
    """Return ``query`` AND-ed with the product-level publication filter.

    Use this for every public read of ``products``. Combining with ``$and``
    keeps a caller's own ``$or`` (e.g. name/family/variant search) intact.
    """
    return {"$and": [dict(query), dict(PRODUCT_VISIBLE_FILTER)]}


def product_visibility_stage(field: str = "product_info") -> Dict[str, Any]:
    """Aggregation ``$match`` stage applying the product-level policy to a joined product.

    ``field`` is the name of the already-``$lookup``-ed product sub-document.
    Built from the same constants as PRODUCT_VISIBLE_FILTER, so the rule is not
    duplicated. Missing product (null join) never matches.
    """
    return {"$match": {
        f"{field}.isActive": PRODUCT_VISIBLE_FILTER["isActive"],
        f"{field}.isDeleted": PRODUCT_VISIBLE_FILTER["isDeleted"],
        f"{field}.deletedAt": None,
        f"{field}.seoValidationStatus": PRODUCT_VISIBLE_FILTER["seoValidationStatus"],
    }}


# Mongo-side twin of seller_is_publishable(), for a joined seller document under
# ``field``. Built from the same constants so the rule is not duplicated in routes.
# Fails closed: a seller without GST verification, or with a blocked status, never
# matches. Use with $lookup into ``field`` followed by $unwind.
def publishable_seller_match(field: str = "seller") -> Dict[str, Any]:
    return {
        # Same GST rule as seller_gst_is_verified: either representation counts.
        "$or": [
            {f"{field}.gst.verified": True},
            {f"{field}.gst.status": GST_VERIFIED},
        ],
        f"{field}.sellerStatus": {"$in": list(PUBLISHABLE_SELLER_STATUSES)},
        f"{field}.status": {"$nin": list(BLOCKED_SELLER_STATUSES)},
        f"{field}.isBanned": {"$ne": True},
        f"{field}.isSuspended": {"$ne": True},
    }


async def publicly_listed_product_ids(db, product_ids=None, category_version_check: bool = True):
    """Return product ids that have at least one publishable active listing
    AND whose SEO was generated against the current category version.

    The category-version clause is fail-closed (see seo_category_events): a
    product with a missing or stale seoCategoryVersion is never listed. It is
    skipped only when SEO_CATEGORY_VERSION_GATE=disabled.

    Return product ids that have at least one publishable active listing.

    This is the ONE seller/listing half of the policy for every public path that
    needs a product-level eligibility set (search, typeahead, hierarchy, sitemap).
    The seller check is ``seller_is_publishable`` applied to the joined seller.
    ``product_ids`` optionally restricts the scan to a set of products.
    """
    match: Dict[str, Any] = {"status": "active", "isActive": True}
    if product_ids is not None:
        match["productId"] = {"$in": list(product_ids)}
    rows = await db.sellerListings.aggregate([
        {"$match": match},
        {"$lookup": {"from": "users", "localField": "sellerId", "foreignField": "_id", "as": "seller"}},
        {"$unwind": "$seller"},
        {"$match": publishable_seller_match("seller")},
        {"$group": {"_id": "$productId", "sellers": {"$push": "$seller"}}},
    ]).to_list(None)
    listed = [
        row["_id"] for row in rows
        if row.get("_id") is not None and any(seller_is_publishable(s) for s in row.get("sellers", []))
    ]
    if not category_version_check:
        return listed
    # Category-version gate (fail closed). Skipped only when the gate is disabled.
    from services.seo_category_events import category_current_product_ids, category_gate_enabled
    if not category_gate_enabled() or not listed:
        return listed
    current = set(await category_current_product_ids(db, listed))
    return [pid for pid in listed if pid in current]


async def public_product_query(db, query: Dict[str, Any]) -> Dict[str, Any]:
    """Full public product filter: product-level policy AND a publishable listing.

    Use for every public product read that is a discovery surface (search,
    typeahead, hierarchy, families, variants, by-category). Built only from
    with_product_visibility and publicly_listed_product_ids: no local rules.
    """
    listed = await publicly_listed_product_ids(db)
    scoped = dict(query)
    scoped["_id"] = {"$in": listed}
    return with_product_visibility(scoped)
