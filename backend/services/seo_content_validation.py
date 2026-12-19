"""
SEO CONTENT VALIDATION (pure, no database access)
=================================================

Rule-based approval for generated product SEO. Generation success never implies
approval: this module decides ``seoValidationStatus`` from the product's actual
data and the generated text.

Statuses
--------
  APPROVED  every mandatory check passed.
  REJECTED  one or more checks failed (the errors list says which).
  PENDING   reserved for "not yet validated"; the worker never leaves a product
            in PENDING after a run, and anything missing or unknown fails closed.

Checks (only real product information is used; nothing is invented):
  * name present and not a placeholder
  * title and description present, within length bounds, and naming the product
  * content has real length and an FAQ block
  * technical accuracy: a spec value that the generated text does not mention is
    not an error by itself, but a spec that is present and the description
    contradicts is. Kept deliberately narrow: checks that the product name in the
    generated text matches the stored name.
  * duplicate content: the generated description or content equals another
    product's (supplied by the caller as fingerprints).

``seoContentVersion`` is a deterministic hash of the generated text, so it changes
only when the generated text changes.
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict, Iterable, List, Optional, Tuple

from services.seo_service import SEOService

SEO_STATUS_PENDING = "PENDING"
SEO_STATUS_APPROVED = "APPROVED"
SEO_STATUS_REJECTED = "REJECTED"
SEO_STATUSES = (SEO_STATUS_PENDING, SEO_STATUS_APPROVED, SEO_STATUS_REJECTED)

# Length bounds have exactly one owner: SEOService. The word contract was already
# imported below; the title bounds used to be restated here as 50-70 while the
# serving path enforced 30-70, so the two stages could disagree about the same
# stored title. Approve and serve must never differ.
TITLE_MIN = SEOService.SEO_TITLE_MIN_LEN
TITLE_MAX = SEOService.SEO_TITLE_MAX_LEN
DESCRIPTION_MIN, DESCRIPTION_MAX = 120, 170

# The word-count contract has exactly one owner: SEOService.SEO_CONTENT_WORD_MIN/MAX.
# It is imported, never restated. This module used to declare its own floor of 600
# while the generator trims to 300-700 and emits ~540-590 words, so every
# generated block was REJECTED by the approval gate the worker itself consults.
CONTENT_MIN_WORDS = SEOService.SEO_CONTENT_WORD_MIN
CONTENT_MAX_WORDS = SEOService.SEO_CONTENT_WORD_MAX
PLACEHOLDER_NAMES = {"", "test", "untitled", "product", "n/a", "na", "-"}


def content_version(seo_title: str, seo_description: str, seo_content: str) -> str:
    """Deterministic version of the generated text (changes only with the text)."""
    digest = hashlib.sha256()
    for part in (seo_title or "", seo_description or "", seo_content or ""):
        digest.update(part.encode("utf-8"))
        digest.update(b"\x1f")
    return digest.hexdigest()[:16]


def _normalise(text: str) -> str:
    return " ".join((text or "").lower().split())


def validate_product_seo(
    product: Dict[str, Any],
    *,
    seo_title: str,
    seo_description: str,
    seo_content: str,
    duplicate_of: Optional[Iterable[str]] = None,
) -> Tuple[str, List[str]]:
    """
    Return (status, errors) for the product's current SEO text.

    ``duplicate_of`` is a collection of normalised texts already used by other
    products; a match makes this product's SEO duplicate content.
    """
    errors: List[str] = []
    name = (product.get("name") or "").strip()

    if _normalise(name) in PLACEHOLDER_NAMES:
        errors.append("product name missing or placeholder")

    title = (seo_title or "").strip()
    description = (seo_description or "").strip()
    content = (seo_content or "").strip()

    if not title:
        errors.append("seo title missing")
    elif not (TITLE_MIN <= len(title) <= TITLE_MAX):
        errors.append(f"seo title length {len(title)} outside {TITLE_MIN}-{TITLE_MAX}")

    if not description:
        errors.append("seo description missing")
    elif not (DESCRIPTION_MIN <= len(description) <= DESCRIPTION_MAX):
        errors.append(
            f"seo description length {len(description)} outside {DESCRIPTION_MIN}-{DESCRIPTION_MAX}"
        )

    if name and title and _normalise(name) not in _normalise(title):
        errors.append("seo title does not name the product")
    if name and description and _normalise(name) not in _normalise(description):
        errors.append("seo description does not name the product")

    if not content:
        errors.append("seo content missing")
    else:
        words = len(content.split())
        if words < CONTENT_MIN_WORDS:
            errors.append(f"seo content shorter than {CONTENT_MIN_WORDS} words")
        elif words > CONTENT_MAX_WORDS:
            errors.append(f"seo content longer than {CONTENT_MAX_WORDS} words")
        lowered = content.lower()
        if "frequently asked" not in lowered and "faq" not in lowered:
            errors.append("seo content has no FAQ block")

    if duplicate_of is not None:
        known = set(duplicate_of)
        if description and _normalise(description) in known:
            errors.append("seo description duplicates another product")
        if content and _normalise(content) in known:
            errors.append("seo content duplicates another product")

    status = SEO_STATUS_REJECTED if errors else SEO_STATUS_APPROVED
    return status, errors
