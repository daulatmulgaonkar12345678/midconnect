"""Regression tests for the hardened read-only audit script.

Pure functions only: no database, no network. Imports the real script module so the
tests exercise production code, not a copy.
"""

import importlib.util
import os
from datetime import datetime, timezone

import pytest

_SCRIPT = os.path.join(
    os.path.dirname(__file__), "..", "..", "scripts", "audit_product_seo_coverage.py"
)


@pytest.fixture(scope="module")
def audit():
    spec = importlib.util.spec_from_file_location("audit_product_seo_coverage", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---- local URL validation -------------------------------------------------

def test_valid_local_uri_is_accepted(audit):
    audit._check_local("mongodb://127.0.0.1:27017/midconnect", allow_remote=False)
    audit._check_local("mongodb://localhost:27017/", allow_remote=False)


def test_remote_host_with_local_name_in_path_is_refused(audit):
    with pytest.raises(SystemExit):
        audit._check_local("mongodb://prod.example.com:27017/localhost", allow_remote=False)


def test_remote_host_with_local_name_in_query_is_refused(audit):
    with pytest.raises(SystemExit):
        audit._check_local("mongodb://prod.example.com:27017/db?host=127.0.0.1", allow_remote=False)


def test_remote_host_with_local_name_in_credentials_is_refused(audit):
    with pytest.raises(SystemExit):
        audit._check_local("mongodb://localhost:x@prod.example.com:27017/db", allow_remote=False)


def test_multi_host_list_with_one_remote_entry_is_refused(audit):
    with pytest.raises(SystemExit):
        audit._check_local("mongodb://127.0.0.1:27017,prod.example.com:27017/db", allow_remote=False)


def test_malformed_uri_is_refused_safely(audit):
    for bad in ("", "not a uri", "http://localhost/", "mongodb://[::1/db", None):
        with pytest.raises(SystemExit):
            audit._check_local(bad, allow_remote=False)


def test_allow_remote_still_permits_remote_host(audit):
    audit._check_local("mongodb://prod.example.com:27017/db", allow_remote=True)


# ---- timestamp comparison -------------------------------------------------

def test_timezone_offsets_compare_by_instant(audit):
    # 12:00+05:30 == 06:30Z, which is earlier than 07:00Z.
    assert audit._ts_gt("2026-01-01T12:00:00+05:30", "2026-01-01T07:00:00Z") is False
    assert audit._ts_gt("2026-01-01T13:00:00+05:30", "2026-01-01T07:00:00Z") is True


def test_equivalent_formats_compare_equal(audit):
    assert audit._ts_gt("2026-01-01T10:00:00Z", "2026-01-01T10:00:00+00:00") is False
    naive = datetime(2026, 1, 1, 10, 0, 0)
    assert audit._ts_gt(naive, "2026-01-01T10:00:00Z") is False
    assert audit._ts_gt("2026-01-01T10:00:01Z", naive) is True


def test_lexical_order_would_have_been_wrong(audit):
    later = "2026-01-01T06:00:00+05:30"    # 00:30Z
    earlier = "2026-01-01T01:00:00Z"        # 01:00Z
    assert audit._ts_gt(later, earlier) is False


def test_missing_timestamps_are_not_greater(audit):
    assert audit._ts_gt(None, "2026-01-01T00:00:00Z") is False
    assert audit._ts_gt("2026-01-01T00:00:00Z", None) is False
    assert audit._ts_gt("", "2026-01-01T00:00:00Z") is False


def test_malformed_timestamps_are_not_treated_as_valid(audit):
    assert audit._ts_gt("not-a-date", "2026-01-01T00:00:00Z") is False
    assert audit._ts_gt("2026-01-01T00:00:00Z", "2026-13-45") is False
    assert audit._ts_gt(12345, "2026-01-01T00:00:00Z") is False


def test_to_utc_datetime_normalises_and_rejects(audit):
    assert audit._to_utc_datetime("2026-01-01T12:00:00+05:30") == datetime(
        2026, 1, 1, 6, 30, tzinfo=timezone.utc)
    assert audit._to_utc_datetime("bogus") is None
    assert audit._to_utc_datetime(None) is None


# ---- duplicate detection (the production function) ------------------------

def test_shared_text_is_flagged_for_both_products(audit):
    shared = "Shared description text that two products accidentally publish identically."
    products = [
        {"_id": 1, "seoDescription": shared, "seoContent": "only on product one"},
        {"_id": 2, "seoDescription": shared, "seoContent": "only on product two"},
    ]
    dups = audit.duplicate_sets(products)
    assert dups[1] == {" ".join(shared.lower().split())}
    assert dups[2] == {" ".join(shared.lower().split())}


def test_unique_text_is_not_flagged(audit):
    products = [
        {"_id": 1, "seoDescription": "alpha", "seoContent": "alpha content"},
        {"_id": 2, "seoDescription": "beta", "seoContent": "beta content"},
    ]
    dups = audit.duplicate_sets(products)
    assert dups[1] == set()
    assert dups[2] == set()


def test_a_product_does_not_flag_its_own_repeated_text(audit):
    # Identical description and content on one product are not a duplicate of another product.
    products = [{"_id": 1, "seoDescription": "same", "seoContent": "same"}]
    assert audit.duplicate_sets(products)[1] == set()


def test_duplicate_is_flagged_only_for_the_shared_text(audit):
    products = [
        {"_id": 1, "seoDescription": "shared", "seoContent": "unique one"},
        {"_id": 2, "seoDescription": "shared", "seoContent": "unique two"},
        {"_id": 3, "seoDescription": "third", "seoContent": "third content"},
    ]
    dups = audit.duplicate_sets(products)
    assert dups[1] == {"shared"}
    assert dups[2] == {"shared"}
    assert dups[3] == set()


def test_duplicate_matches_validator_normalisation(audit):
    # Case and whitespace differences are the same text, as the validator's _normalise sees it.
    products = [
        {"_id": 1, "seoDescription": "Buy  Relay\nNow", "seoContent": "x"},
        {"_id": 2, "seoDescription": "buy relay now", "seoContent": "y"},
    ]
    dups = audit.duplicate_sets(products)
    assert dups[1] == {"buy relay now"}
    assert dups[2] == {"buy relay now"}


# ---- strict URI validation ------------------------------------------------

@pytest.mark.parametrize("uri", [
    "mongodb://127.0.0.1:27017/midconnect",
    "mongodb://localhost/db",
    "mongodb://[::1]:27017/db",
    "mongodb://[::1]/db",
    "mongodb://127.0.0.1:27017,localhost:27018/db",
    "mongodb://user:pw123@localhost:27017/db",
])
def test_strict_valid_local_uris_are_accepted(audit, uri):
    assert audit._uri_hosts(uri)
    audit._check_local(uri, allow_remote=False)


@pytest.mark.parametrize("uri", [
    "mongodb://localhost:99999/db",       # port out of range
    "mongodb://localhost:0/db",           # port zero
    "mongodb://localhost:abc/db",         # non-numeric port
    "mongodb://[::1/db",                  # unclosed bracket
    "mongodb://[]:27017/db",              # empty bracketed host
    "mongodb://[::1]x/db",                # stray text after bracket
    "mongodb://:27017/db",                # empty host
    "mongodb://localhost,,127.0.0.1/db", # empty list entry
    "mongodb://a@b@localhost/db",         # two @ signs
    "mongodb://localhost:27017 x/db",     # whitespace inside host
    "mongodb+srv://cluster.example.com:27017/db",  # srv takes no port
    "mongodb+srv://a.example.com,b.example.com/db", # srv takes one host
    "mongodb+srv://[::1]/db",             # srv takes no IP literal
])
def test_strict_invalid_uris_are_refused(audit, uri):
    with pytest.raises(SystemExit) as exc:
        audit._check_local(uri, allow_remote=False)
    assert uri not in str(exc.value)


def test_srv_remote_host_refused_without_allow_remote(audit):
    with pytest.raises(SystemExit):
        audit._check_local("mongodb+srv://cluster.example.com/db", allow_remote=False)
    audit._check_local("mongodb+srv://cluster.example.com/db", allow_remote=True)


def test_refusal_message_never_contains_the_uri(audit):
    secret = "s3cret-value"
    uri = f"mongodb://user:{secret}@prod.example.com:27017/db"
    with pytest.raises(SystemExit) as exc:
        audit._check_local(uri, allow_remote=False)
    assert secret not in str(exc.value)
    assert "prod.example.com" not in str(exc.value)


# ---- missing seller vs unverified GST -------------------------------------

def _classify(audit, sellers, seller_id="s1"):
    product = {"_id": 1, "seoValidationStatus": "APPROVED", "isActive": True,
               "seoTitle": "T", "seoDescription": "D", "seoContent": "C"}
    listing = {"status": "active", "isActive": True, "sellerId": seller_id}
    return audit.classify_product(
        product, listings=[listing], sellers_by_id=sellers, category_name="Cat", duplicate_of=[]
    )


def test_missing_seller_is_not_counted_as_unverified_gst(audit):
    r = _classify(audit, {})
    assert r["has_unverified_active_listing"] is False
    assert r["has_missing_seller_active_listing"] is True
    assert r["has_eligible_seller"] is False  # still ineligible


def test_existing_seller_with_unverified_gst_is_counted_as_unverified(audit):
    sellers = {"s1": {"_id": "s1", "sellerStatus": "active", "gst": {"verified": False}, "status": "active"}}
    r = _classify(audit, sellers)
    assert r["has_unverified_active_listing"] is True
    assert r["has_missing_seller_active_listing"] is False
    assert r["has_eligible_seller"] is False


def test_verified_seller_is_neither_unverified_nor_missing(audit):
    # Every public seller-eligibility condition true (services/publication_eligibility
    # .seller_visibility_gates): the point of the test is that a genuinely eligible
    # seller is classified neither "unverified" nor "missing".
    sellers = {"s1": {
        "_id": "s1",
        "roles": ["seller"],
        "gst": {"number": "27ABCDE1234F1Z5", "verified": True, "status": "verified"},
        "status": "active",
        "accountStatus": "active",
        "isActive": True,
        "deletedAt": None,
        "isBanned": False,
        "isSuspended": False,
        "sellerStatus": "active",
    }}
    r = _classify(audit, sellers)
    assert r["has_unverified_active_listing"] is False
    assert r["has_missing_seller_active_listing"] is False
    assert r["has_eligible_seller"] is True


# ---- IPv6 and DNS label validation (pure, _parse_host_entry) --------------

@pytest.mark.parametrize("entry, expected", [
    ("[::1]", "::1"),
    ("[::1]:27017", "::1"),
    ("[2001:db8::1]:27017", "2001:db8::1"),
])
def test_valid_ipv6_literals_are_accepted(audit, entry, expected):
    assert audit._parse_host_entry(entry) == expected


@pytest.mark.parametrize("entry", [
    "[:::1]",          # too many colons
    "[1:2:3:4:5:6:7:8:9]",  # too many groups
    "[gggg::1]",       # non-hex group
    "[127.0.0.1]",     # IPv4 inside brackets is not an IPv6 literal
    "[1::2::3]",       # two :: compressions
    "[::1]:99999",     # port out of range
])
def test_malformed_ipv6_is_refused(audit, entry):
    assert audit._parse_host_entry(entry) is None


@pytest.mark.parametrize("entry, expected", [
    ("localhost", "localhost"),
    ("localhost:27017", "localhost"),
    ("127.0.0.1", "127.0.0.1"),
    ("db-1.internal.example", "db-1.internal.example"),
    ("LOCALHOST", "localhost"),
    ("a" * 63 + ".example", "a" * 63 + ".example"),
])
def test_valid_dns_names_are_accepted(audit, entry, expected):
    assert audit._parse_host_entry(entry) == expected


@pytest.mark.parametrize("entry", [
    "-leading.example",        # label starts with hyphen
    "trailing-.example",       # label ends with hyphen
    "exa..mple",               # empty label
    ".leading-dot",            # empty first label
    "under_score.example",     # invalid character
    "bad$host",                # invalid character
    "a" * 64 + ".example",     # label longer than 63
    ("a" * 63 + ".") * 4 + "x",  # total length over 253
    "999.1.1.1",               # dotted-numeric but not a valid IPv4
])
def test_invalid_dns_labels_are_refused(audit, entry):
    assert audit._parse_host_entry(entry) is None
