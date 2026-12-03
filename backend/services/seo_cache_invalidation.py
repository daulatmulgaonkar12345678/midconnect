"""
FRONTEND CACHE INVALIDATION NOTIFIER
====================================

After a product's SEO data is refreshed, tell the Next.js app to purge the
cache entries tagged for that product. The app exposes ONE server-only route
(``POST /internal/revalidate-tags``) that accepts only allowlisted tags.

Configuration (server-only, never NEXT_PUBLIC_*):
  * ``FRONTEND_REVALIDATE_URL``    e.g. https://udyogconnect.in/internal/revalidate-tags
  * ``REVALIDATE_SECRET``          shared with the frontend's REVALIDATE_SECRET

When either is unset the notifier is disabled and reports ``skipped``: the
refresh itself still succeeds (freshness markers are written regardless).

Failure policy
--------------
A failed purge raises ``InvalidationError``. The worker then marks the job for
RETRY, so the purge is retried with backoff. Nothing is swallowed silently,
and the secret is never logged or included in an error.
"""

from __future__ import annotations

import logging
import os
from typing import List

import httpx

logger = logging.getLogger("seo_cache_invalidation")

URL_ENV = "FRONTEND_REVALIDATE_URL"
SECRET_ENV = "REVALIDATE_SECRET"
TIMEOUT_SECONDS = 5.0
STATUS_SKIPPED = "skipped"
STATUS_PURGED = "purged"


class InvalidationError(Exception):
    """The frontend did not confirm the purge. Retryable."""


def product_tags(product_id: str, product_slug: str | None) -> List[str]:
    """Exact tags for one product: its id-keyed and slug-keyed cache entries."""
    tags = [f"product:{product_id}"]
    if product_slug:
        tags.append(f"productSlug:{product_slug}")
    return tags


async def purge_product(product_id: str, product_slug: str | None) -> str:
    """
    Purge the frontend cache for ONE product. Returns STATUS_SKIPPED when the
    notifier is not configured, STATUS_PURGED on confirmed success, and raises
    InvalidationError otherwise.
    """
    url = os.getenv(URL_ENV, "").strip()
    secret = os.getenv(SECRET_ENV, "")
    if not url or not secret:
        return STATUS_SKIPPED

    tags = product_tags(product_id, product_slug)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.post(
                url,
                json={"tags": tags},
                headers={"x-revalidate-secret": secret},
            )
    except httpx.HTTPError as exc:
        logger.warning("frontend cache purge failed (transport): %s", type(exc).__name__)
        raise InvalidationError("transport error") from exc

    if response.status_code != 200:
        logger.warning("frontend cache purge refused: HTTP %s", response.status_code)
        raise InvalidationError(f"frontend responded {response.status_code}")
    return STATUS_PURGED
