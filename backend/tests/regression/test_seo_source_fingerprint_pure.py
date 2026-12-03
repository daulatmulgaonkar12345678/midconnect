"""
SEO source fingerprint — pure regression tests (no database).

Covers which source changes move the fingerprint and which do not.
"""
import os
import sys

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)

from bson import ObjectId  # noqa: E402

from services.seo_source_fingerprint import compute_seo_source_fingerprint as fp  # noqa: E402

BASE = {
    "name": "Variable Frequency Drive",
    "description": "Industrial VFD for motor speed control.",
    "specifications": {"Power": "3 kW", "Voltage": "415 V"},
    "manufacturer": "ABB",
    "productType": "Drive",
    "attributes": {"Phase": "3"},
    "slug": "vfd-supplier-india",
    "categoryId": ObjectId("65a000000000000000000001"),
}
CAT = "Electrical Equipment"


def _with(**changes):
    doc = dict(BASE)
    doc.update(changes)
    return doc


def test_unchanged_source_gives_same_fingerprint():
    assert fp(BASE, CAT) == fp(dict(BASE), CAT)


def test_key_order_does_not_change_fingerprint():
    reordered = {k: BASE[k] for k in reversed(list(BASE))}
    assert fp(BASE, CAT) == fp(reordered, CAT)


def test_name_change_changes_fingerprint():
    assert fp(BASE, CAT) != fp(_with(name="Servo Drive"), CAT)


def test_description_change_changes_fingerprint():
    assert fp(BASE, CAT) != fp(_with(description="A different description."), CAT)


def test_specification_change_changes_fingerprint():
    assert fp(BASE, CAT) != fp(_with(specifications={"Power": "5 kW", "Voltage": "415 V"}), CAT)


def test_category_id_change_changes_fingerprint():
    assert fp(BASE, CAT) != fp(_with(categoryId=ObjectId("65a000000000000000000002")), CAT)


def test_category_name_change_changes_fingerprint():
    assert fp(BASE, CAT) != fp(BASE, "Drives and Controls")


def test_manufacturer_change_changes_fingerprint():
    assert fp(BASE, CAT) != fp(_with(manufacturer="Siemens"), CAT)


def test_product_type_change_changes_fingerprint():
    assert fp(BASE, CAT) != fp(_with(productType="Starter"), CAT)


def test_attribute_change_changes_fingerprint():
    assert fp(BASE, CAT) != fp(_with(attributes={"Phase": "1"}), CAT)


def test_derived_slug_change_keeps_fingerprint():
    # The worker derives the slug; it must not feed back into the fingerprint.
    assert fp(BASE, CAT) == fp(_with(slug="other-slug-supplier-india"), CAT)


def test_unrelated_field_change_keeps_fingerprint():
    assert fp(BASE, CAT) == fp(_with(stock=900, price=1200.5, isActive=False), CAT)


def test_timestamps_and_generated_seo_fields_are_ignored():
    noisy = _with(
        updatedAt="2026-01-01", createdAt="2025-01-01",
        seoTitle="x", seoDescription="y", seoContent="z",
        seoVersion=7, seoGeneratedAt="2026-01-02", seoSourceFingerprint="abc",
        seoFreshAt="2026-01-03",
    )
    assert fp(BASE, CAT) == fp(noisy, CAT)


def test_surrounding_whitespace_is_normalised():
    assert fp(BASE, CAT) == fp(_with(name="  Variable Frequency Drive  "), CAT)


def test_fingerprint_is_hex_sha256():
    digest = fp(BASE, CAT)
    assert len(digest) == 64
    int(digest, 16)
