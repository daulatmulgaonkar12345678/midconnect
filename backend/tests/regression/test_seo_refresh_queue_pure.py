"""
SEO refresh queue — pure unit tests (no database, no network).

Covers the retry policy, error sanitisation and dedupe-key shape. Database
behaviour (atomic claim, dedupe index, recovery) is covered by
test_seo_refresh_queue_db.py and is NOT claimed by this file.
"""
import os
import sys

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)

from services import seo_refresh_queue as q  # noqa: E402


def test_retry_delay_is_exponential_and_capped():
    assert q.retry_delay_seconds(1) == q.RETRY_BASE_SECONDS
    assert q.retry_delay_seconds(2) == q.RETRY_BASE_SECONDS * 2
    assert q.retry_delay_seconds(3) == q.RETRY_BASE_SECONDS * 4
    # Very large attempt numbers must respect the cap.
    assert q.retry_delay_seconds(60) == q.RETRY_CAP_SECONDS


def test_retry_delay_guards_nonpositive_attempt():
    assert q.retry_delay_seconds(0) == q.RETRY_BASE_SECONDS


def test_sanitize_error_truncates_and_redacts_secrets():
    long_exc = RuntimeError("x" * 1000)
    assert len(q.sanitize_error(long_exc)) <= q.MAX_ERROR_CHARS

    leaky = ValueError("cannot connect mongodb+srv://user:pass@host/db")
    text = q.sanitize_error(leaky)
    assert "pass@" not in text
    assert "mongodb" not in text.lower()
    assert text.startswith("ValueError")


def test_sanitize_error_has_no_stack_trace():
    try:
        raise KeyError("product")
    except KeyError as exc:
        text = q.sanitize_error(exc)
    assert "Traceback" not in text
    assert "\n" not in text


def test_dedupe_key_shape():
    assert q.dedupe_key("product", "abc") == "product:abc"


def test_open_statuses_exclude_terminal_states():
    assert q.STATUS_COMPLETED not in q.OPEN_STATUSES
    assert q.STATUS_FAILED not in q.OPEN_STATUSES
    assert set(q.OPEN_STATUSES) == {"PENDING", "RETRY", "PROCESSING"}


def test_default_max_attempts_is_bounded():
    assert 1 <= q.DEFAULT_MAX_ATTEMPTS <= 10
