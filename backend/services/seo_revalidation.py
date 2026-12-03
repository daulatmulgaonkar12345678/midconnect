"""
SEO revalidation trigger — secure, narrow, server-only.

A server-to-server request may ask the SEO refresh queue to re-process one
PRODUCT. It cannot invalidate arbitrary paths, tags or caches.

Security:
  * Requires header ``X-SEO-Revalidate-Token`` equal to env ``SEO_REVALIDATE_TOKEN``.
  * Unset/empty secret -> the endpoint is disabled (always refused).
  * Constant-time comparison (hmac.compare_digest).
  * Entity id must be a valid ObjectId; entity type is fixed to "product".
  * The secret is never logged or echoed in responses.
"""

from __future__ import annotations

import hmac
import os
from typing import Optional

from bson import ObjectId
from bson.errors import InvalidId

TOKEN_ENV = "SEO_REVALIDATE_TOKEN"
HEADER_NAME = "X-SEO-Revalidate-Token"


class RevalidationRefused(Exception):
    """Raised with a safe, non-secret reason. status is the HTTP code to return."""

    def __init__(self, status: int, reason: str):
        self.status = status
        self.reason = reason
        super().__init__(reason)


def check_token(provided: Optional[str]) -> None:
    expected = os.getenv(TOKEN_ENV, "")
    if not expected:
        # Endpoint disabled until the operator configures the secret.
        raise RevalidationRefused(404, "not found")
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise RevalidationRefused(401, "unauthorized")


def parse_product_id(raw: str) -> ObjectId:
    try:
        return ObjectId(str(raw))
    except (InvalidId, TypeError):
        raise RevalidationRefused(400, "invalid product id")
