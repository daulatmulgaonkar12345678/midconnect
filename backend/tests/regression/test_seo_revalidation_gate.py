"""
SEO revalidation gate — regression (pure, no network, no database).

Exercises the REAL check_token / parse_product_id from services/seo_revalidation.py.
Covers: disabled when unset, rejection of missing/wrong token, acceptance of the
right token, and invalid entity ids. The secret value is never asserted in output.
"""
import os
import sys

import pytest

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)

from services import seo_revalidation as r  # noqa: E402

SECRET = "unit-test-secret-not-real-0123456789"


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setenv(r.TOKEN_ENV, SECRET)
    yield SECRET


def test_disabled_when_secret_unset(monkeypatch):
    monkeypatch.delenv(r.TOKEN_ENV, raising=False)
    with pytest.raises(r.RevalidationRefused) as exc:
        r.check_token("anything")
    assert exc.value.status == 404


def test_disabled_when_secret_empty(monkeypatch):
    monkeypatch.setenv(r.TOKEN_ENV, "")
    with pytest.raises(r.RevalidationRefused) as exc:
        r.check_token("")
    assert exc.value.status == 404


def test_missing_token_is_unauthorized(secret):
    with pytest.raises(r.RevalidationRefused) as exc:
        r.check_token(None)
    assert exc.value.status == 401


def test_wrong_token_is_unauthorized(secret):
    with pytest.raises(r.RevalidationRefused) as exc:
        r.check_token("wrong-token")
    assert exc.value.status == 401


def test_correct_token_is_accepted(secret):
    r.check_token(secret)  # must not raise


def test_refusal_reason_never_contains_secret(secret):
    with pytest.raises(r.RevalidationRefused) as exc:
        r.check_token("wrong-token")
    assert secret not in exc.value.reason
    assert secret not in str(exc.value)


def test_invalid_product_id_is_rejected():
    with pytest.raises(r.RevalidationRefused) as exc:
        r.parse_product_id("not-an-objectid")
    assert exc.value.status == 400


def test_valid_product_id_parses():
    oid = r.parse_product_id("6a44cd478b430643bfad1873")
    assert str(oid) == "6a44cd478b430643bfad1873"
