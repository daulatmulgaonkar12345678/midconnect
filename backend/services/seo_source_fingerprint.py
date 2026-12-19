"""
SEO SOURCE FINGERPRINT
======================

A stable, deterministic hash of the product fields that influence generated
SEO content. The worker stores it with the generated SEO and regenerates only
when the current source fingerprint differs from the stored one.

Covered (SEO-relevant source):
  name, description, specifications, manufacturer, productType, attributes,
  categoryId, category name.

Excluded on purpose (volatile or derived):
  createdAt / updatedAt / any timestamp, every ``seo*`` field, counters,
  stock/price/listing data, images, and the product ``slug`` (the worker
  derives it from name + category, so including it would make the fingerprint
  change right after the first regeneration and cause endless reruns).

This module is pure: no database access.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Optional

FINGERPRINT_VERSION = 1

# Fields read from the product document itself.
PRODUCT_SOURCE_FIELDS = (
    "name",
    "description",
    "specifications",
    "manufacturer",
    "productType",
    "attributes",
)


def _normalise(value: Any) -> Any:
    """Make a value JSON-canonical: strings trimmed, dict keys sorted by json."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return {str(k): _normalise(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalise(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    # ObjectId and other scalars: stable string form.
    return str(value)


def seo_source_payload(
    product: Dict[str, Any],
    category_name: Optional[str] = None,
    category_id: Any = None,
) -> Dict[str, Any]:
    """The exact dict that is hashed. Exposed for tests and diagnostics."""
    payload: Dict[str, Any] = {field: _normalise(product.get(field)) for field in PRODUCT_SOURCE_FIELDS}
    payload["categoryId"] = _normalise(category_id if category_id is not None else product.get("categoryId"))
    payload["categoryName"] = _normalise(category_name)
    payload["_v"] = FINGERPRINT_VERSION
    return payload


def compute_seo_source_fingerprint(
    product: Dict[str, Any],
    category_name: Optional[str] = None,
    category_id: Any = None,
) -> str:
    """
    Deterministic SHA-256 hex digest of the SEO-relevant source.

    Canonical JSON (sorted keys, no whitespace, ensure_ascii) makes the digest
    independent of dict insertion order and of Python version.
    """
    canonical = json.dumps(
        seo_source_payload(product, category_name, category_id),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Write-time invalidation (publication freshness, H1)
# ---------------------------------------------------------------------------
# Every product write that changes one of these fields must revoke a stored
# APPROVED state, so an outdated approved SEO is never publicly visible until
# the worker revalidates it. The set is derived from the fingerprint itself, so
# a field added to PRODUCT_SOURCE_FIELDS is invalidating automatically.
#
# Category name is not a product field: a category rename bumps the category
# seoVersion and the category-version publication gate hides every product
# until its refresh completes (services/seo_category_events).
SEO_INVALIDATING_PRODUCT_FIELDS = frozenset(PRODUCT_SOURCE_FIELDS) | frozenset({"categoryId"})

# Fields the admin update route writes that feed generated SEO text but are not
# fingerprinted. They invalidate as well, to keep the existing behaviour.
SEO_INVALIDATING_ROUTE_FIELDS = frozenset({"family", "variant", "unit", "specTemplateIds"})


def touches_seo_source(update_data: Dict[str, Any]) -> bool:
    """True when a product update writes any field that can change SEO source.

    Pass the exact ``$set`` document. Callers must revoke APPROVED status (and
    the worker must revalidate) whenever this returns True.
    """
    keys = set(update_data.keys())
    return bool(keys & (SEO_INVALIDATING_PRODUCT_FIELDS | SEO_INVALIDATING_ROUTE_FIELDS))


def seo_revocation_update(update_data: Dict[str, Any], pending_status: str) -> Dict[str, Any]:
    """Extra ``$set`` fields that revoke a stored approval for this write.

    Returns {} when the write does not touch SEO source. Otherwise returns the
    PENDING status, cleared errors and a cleared approval binding, so the next
    publication check cannot read the old approval as covering the new text. Used
    by the admin product update route so the revocation rule lives in one place
    and can be tested directly.
    """
    if not (touches_seo_source(update_data) or "name" in update_data):
        return {}
    return {
        "seoValidationStatus": pending_status,
        "seoValidationErrors": [],
        # Approval-to-content binding: cleared with the status.
        "seoValidatedContentVersion": None,
    }
