"""
Canonical seller city (single source of truth for seller location).

Rule (confirmed): ``users.profile.city`` is the canonical seller location.
The top-level ``users.city`` is a backward-compatible FALLBACK for legacy records
only, used when ``profile.city`` is absent, null, or blank after trimming.

- A valid ``profile.city`` is never overwritten or replaced by the fallback.
- Values are trimmed and lowercased for matching/grouping (``normalize_city``).
- No city is invented: a seller with neither field has no city and is not
  attributed to any city page.

Use ``seller_city_expr`` inside aggregation pipelines (the seller document must
already be joined under ``seller``), and ``resolve_seller_city`` in Python.
"""

from __future__ import annotations

from typing import Any, Dict, Optional


def normalize_city(value: Any) -> str:
    """Trim and lowercase a city value. Non-strings and blanks become ''."""
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def resolve_seller_city(seller: Optional[Dict[str, Any]]) -> str:
    """Canonical normalized city for a seller document ('' when none)."""
    if not seller:
        return ""
    profile = seller.get("profile") or {}
    canonical = normalize_city(profile.get("city") if isinstance(profile, dict) else None)
    if canonical:
        return canonical
    return normalize_city(seller.get("city"))


def normalized_text_expr(path: str) -> Dict[str, Any]:
    """Aggregation expression: ``path`` as a trimmed, lowercased string.

    Robust against values that are not strings, which would otherwise raise a
    server-side error inside ``$trim``/``$toLower`` and fail the whole pipeline
    (Mongo has no per-document error tolerance in an aggregation).

    A non-string (number, object, array, date) becomes ``''`` so the result
    matches ``normalize_city``/``normalize_state`` exactly: only a genuine
    string can name a location. ``$convert`` with ``onError``/``onNull`` is the
    safety net for the string branch (e.g. a value that fails UTF-8 conversion).
    """
    converted = {
        "$convert": {"input": path, "to": "string", "onError": "", "onNull": ""}
    }
    string_only = {"$cond": [{"$eq": [{"$type": path}, "string"]}, converted, ""]}
    return {"$trim": {"input": {"$toLower": string_only}}}


def seller_city_expr(seller_path: str = "$seller") -> Dict[str, Any]:
    """Aggregation expression: normalized canonical seller city, or '' when none.

    profile.city (trimmed, lowercased) when non-empty; otherwise top-level city
    (trimmed, lowercased); otherwise ''. A non-string in either position is
    treated as absent, so the fallback still applies.
    """
    profile_city = normalized_text_expr(f"{seller_path}.profile.city")
    top_city = normalized_text_expr(f"{seller_path}.city")
    return {"$cond": [
        {"$gt": [{"$strLenCP": profile_city}, 0]},
        profile_city,
        top_city,
    ]}
