"""
H1 — publication freshness: every SEO-relevant product write invalidates approval.

Pure tests (no database): per-field invalidation for every fingerprinted field,
the category identity field, and a tripwire so a future fingerprint field cannot
be added without also invalidating approval.
"""
import os
import sys

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)

import pytest  # noqa: E402

from services.seo_source_fingerprint import (  # noqa: E402
    PRODUCT_SOURCE_FIELDS,
    SEO_INVALIDATING_PRODUCT_FIELDS,
    SEO_INVALIDATING_ROUTE_FIELDS,
    touches_seo_source,
)


@pytest.mark.parametrize("field", PRODUCT_SOURCE_FIELDS)
def test_every_fingerprinted_field_invalidates_approval(field):
    assert touches_seo_source({field: "changed"}), field


def test_category_reference_invalidates_approval():
    assert touches_seo_source({"categoryId": "anything"})


@pytest.mark.parametrize("field", sorted(SEO_INVALIDATING_ROUTE_FIELDS))
def test_route_seo_fields_invalidate_approval(field):
    assert touches_seo_source({field: "changed"}), field


@pytest.mark.parametrize("field", ["isActive", "seoValidationStatus", "slug", "updatedAt", "imageUrl"])
def test_non_source_fields_do_not_invalidate(field):
    assert not touches_seo_source({field: "x"}), field


def test_empty_update_does_not_invalidate():
    assert not touches_seo_source({})


def test_tripwire_every_fingerprint_field_is_invalidating():
    # Adding a field to PRODUCT_SOURCE_FIELDS must make it invalidating automatically.
    assert set(PRODUCT_SOURCE_FIELDS) <= SEO_INVALIDATING_PRODUCT_FIELDS
    assert "categoryId" in SEO_INVALIDATING_PRODUCT_FIELDS
