"""Deterministic category slug derivation (P1, 2026-12-19).

Why this exists
---------------
`GET /api/categories` returns categories that some deployments store WITHOUT a
`slug` field. The sitemap builder (`frontend/src/lib/sitemapUrls.ts`) refuses to
emit a category URL unless a PERSISTED slug exists — by design, because a URL
that does not resolve must never enter the sitemap. With no persisted slug the
result was zero indexable category pages in production.

This module derives a slug from the category name at READ time. It is purely
additive and non-persistent:

  * no database write happens here, so no migration and no bulk update is
    required (`category` documents are never modified);
  * a persisted `slug` always wins — derivation only fills a missing value;
  * derivation is a pure function of the name, so the same category always
    yields the same slug across processes, restarts and the sitemap route;
  * collisions are resolved deterministically by stable ordering, so two
    categories can never be handed the same URL.

Nothing in this module reads or writes products, listings, sellers or the
publication/visibility policy. Category indexability and marketplace product
visibility remain separate concerns.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

# Mirrors the frontend contract `CATEGORY_SLUG_FORMAT_RE`
# (frontend/src/lib/sitemapUrls.ts): lowercase alphanumerics in '-'-separated
# groups, no leading/trailing separator, no doubled separator.
CATEGORY_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

# An ObjectId-shaped string is never a valid public slug: it is a database
# address, and `/categories/<ObjectId>` is a redirect stub, not a page.
_OBJECTID_RE = re.compile(r"^[a-f0-9]{24}$")

_MAX_SLUG_LEN = 80


def slugify_category_name(name: str) -> Optional[str]:
    """Derive the canonical slug for a category name.

    Pure and deterministic: same input -> same output, always.

    >>> slugify_category_name("Electrical Equipment & Supplies")
    'electrical-equipment-supplies'
    >>> slugify_category_name("Lights & Lighting Accessories")
    'lights-lighting-accessories'
    """
    if not isinstance(name, str) or not name.strip():
        return None
    slug = name.strip().lower()
    # '&' becomes a separator rather than being deleted, so
    # "Lights & Lighting" reads "lights-lighting", not "lightslighting".
    slug = slug.replace("&", " ")
    # Anything that is not a-z0-9 collapses into a single separator.
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = slug.strip("-")
    if len(slug) > _MAX_SLUG_LEN:
        slug = slug[:_MAX_SLUG_LEN].rstrip("-")
    if not slug or not CATEGORY_SLUG_RE.match(slug) or _OBJECTID_RE.match(slug):
        return None
    return slug


def is_canonical_category_slug(value: Any) -> bool:
    """True when `value` is already a usable public category slug."""
    return (
        isinstance(value, str)
        and bool(value)
        and bool(CATEGORY_SLUG_RE.match(value))
        and not _OBJECTID_RE.match(value)
    )


def assign_category_slugs(categories: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return shallow copies of `categories` with a usable `slug` on each.

    * A valid persisted slug is preserved untouched.
    * A missing/invalid slug is derived from the category name.
    * Where two rows derive the same slug, the first in stable order keeps it
      and the others get a deterministic `-2`, `-3`, ... suffix, so no two
      categories ever share a URL.

    Stable order is (name, _id): the same input set always produces the same
    assignments, which keeps sitemap output idempotent between rebuilds.
    """
    rows = [dict(c) for c in categories]

    ordered = sorted(
        range(len(rows)),
        key=lambda i: (
            str(rows[i].get("name") or "").lower(),
            str(rows[i].get("_id") or ""),
        ),
    )

    taken: Dict[str, int] = {}
    result: List[Dict[str, Any]] = [dict(r) for r in rows]

    # Pass 1: honour every valid persisted slug so derivation never steals a
    # slug that another category already owns in the database.
    for i in ordered:
        existing = rows[i].get("slug")
        if is_canonical_category_slug(existing):
            taken[existing] = i

    # Pass 2: derive only where nothing usable is persisted.
    for i in ordered:
        existing = rows[i].get("slug")
        if is_canonical_category_slug(existing):
            continue
        base = slugify_category_name(rows[i].get("name") or "")
        if not base:
            # No usable name: leave the field as-is (None/''). The frontend
            # treats this category as unaddressable and excludes it from the
            # sitemap, which is the safe outcome.
            result[i]["slug"] = existing
            result[i]["slugDerived"] = False
            continue
        candidate = base
        suffix = 2
        while candidate in taken:
            candidate = f"{base}-{suffix}"
            suffix += 1
        taken[candidate] = i
        result[i]["slug"] = candidate
        result[i]["slugDerived"] = True

    return result
