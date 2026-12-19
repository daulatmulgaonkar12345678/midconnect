"""
SITEMAP PRODUCT SOURCE (central publication policy)
==================================================
Product URLs come from the central publication policy in
`services.publication_eligibility`, not from a local copy of the rules.

- the product record exists and is not deleted (`isDeleted` is not true,
  `deletedAt` is null or missing)
- at least one associated sellerListings document is status == "active" and
  isActive == true, whose seller passes the public seller eligibility rule
  (see `services.publication_eligibility.seller_visibility_gates`)
- slug is a non-empty canonical string (the canonical slug; legacy aliases are
  never emitted)

Product isActive, SEO status and category state are NOT visibility
restrictions: they must not remove a published product from the sitemap. A
deleted product is not a URL.

`/api/products` is intentionally NOT changed: it is listing-driven and has
other consumers.
"""

from datetime import timezone
from typing import Any, Dict, List

from services.publication_eligibility import product_visible_filter, publicly_listed_product_ids

CANONICAL_SLUG_REGEX = r"^[a-z0-9]+(-[a-z0-9]+)*$"

# Product-level publication policy comes from the single central definition.
# Only the sitemap-specific canonical slug form is added here (not an eligibility rule).
VISIBLE_PRODUCT_FILTER: Dict[str, Any] = {
    **product_visible_filter(),
    # Canonical slug form: lowercase letters/digits, single hyphens between parts.
    "slug": {"$type": "string", "$regex": CANONICAL_SLUG_REGEX},
}


class SitemapProductOverflowError(RuntimeError):
    """Raised when more visible products exist than the configured maximum."""

    def __init__(self, max_products: int):
        super().__init__(
            f"visible products exceed max_products={max_products}; refusing to return partial data"
        )
        self.max_products = max_products


async def fetch_sitemap_products(db, max_products: int) -> List[Dict[str, Any]]:
    """Return {productSlug, lastModified} for every publicly visible product, sorted by slug.

    Publication policy (services/publication_eligibility.py): the product record
    must exist, must not be deleted, and must have at least one active listing
    whose seller passes the public seller eligibility rule.
    Raises SitemapProductOverflowError rather than silently truncating.
    """
    # Products with at least one active listing from a publishable seller.
    # Seller/listing half of the central policy (one shared helper, no local copy).
    eligible_ids = await publicly_listed_product_ids(db)
    if not eligible_ids:
        return []

    cursor = db.products.find(
        {**VISIBLE_PRODUCT_FILTER, "_id": {"$in": eligible_ids}},
        {"_id": 0, "slug": 1, "updatedAt": 1, "seoSourceUpdatedAt": 1},
    ).sort("slug", 1).limit(max_products + 1)
    docs = await cursor.to_list(None)
    if len(docs) > max_products:
        raise SitemapProductOverflowError(max_products)
    return [
        {
            "productSlug": d["slug"],
            "lastModified": _latest_iso(d.get("updatedAt"), d.get("seoSourceUpdatedAt")),
        }
        for d in docs
    ]


def _latest_iso(*stamps):
    """Latest real timestamp as ISO text, or None. Never fabricates a date.

    Product updatedAt and the SEO refresh's sourceUpdatedAt both count, so a
    listing-only change (which refreshes seoSourceUpdatedAt) moves lastmod.
    """
    real = [s for s in stamps if s is not None and hasattr(s, "isoformat")]
    if not real:
        return None
    # The production client is naive (no tz_aware); the refresh marker is aware.
    # Normalise to aware UTC before comparing so max() cannot raise.
    normalised = [
        (s.replace(tzinfo=timezone.utc) if s.tzinfo is None else s.astimezone(timezone.utc))
        for s in real
    ]
    return max(normalised).isoformat()
