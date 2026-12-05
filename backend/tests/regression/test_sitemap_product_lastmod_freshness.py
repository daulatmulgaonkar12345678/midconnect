"""
Product sitemap lastmod — freshness regression (pure, no network).

Exercises the REAL _latest_iso helper from services/sitemap_product_service.py.
Covers: naive/aware mixing (production client is naive), no fabricated dates,
and that the newest real timestamp wins.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)

from services.sitemap_product_service import _latest_iso  # noqa: E402

T0 = datetime(2026, 1, 10, 12, 0, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(days=3)


def test_no_timestamps_returns_none_not_a_fabricated_date():
    assert _latest_iso(None, None) is None


def test_product_only_timestamp_is_used():
    assert _latest_iso(T0, None) == T0.isoformat()


def test_listing_refresh_marker_newer_than_product_moves_lastmod():
    # A listing-only change refreshes seoSourceUpdatedAt but not product updatedAt.
    assert _latest_iso(T0, T1) == T1.isoformat()


def test_unchanged_product_keeps_stable_lastmod():
    assert _latest_iso(T0, T0) == T0.isoformat()
    assert _latest_iso(T0, T0) == _latest_iso(T0, T0)


def test_naive_product_timestamp_does_not_raise_when_mixed_with_aware():
    naive_product = datetime(2026, 1, 10, 12, 0, 0)  # production Motor is naive
    result = _latest_iso(naive_product, T1)
    assert result == T1.isoformat()


def test_naive_timestamp_is_interpreted_as_utc():
    naive = datetime(2026, 1, 10, 12, 0, 0)
    assert _latest_iso(naive) == T0.isoformat()
