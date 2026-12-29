"""Queue failure classification validation (disposable MongoDB only).

Pins two guards added in the final hardening pass, and proves they did not change
any retry decision:

* ``_fail_terminal`` rejects a ``failure_class`` outside ``FAILURE_CLASSES``.
* ``fail_permanent`` rejects a ``reason`` outside the supported ``PERMANENT_REASON_*``
  values, while ``None`` (unclassified) stays allowed.
* A rejected value raises BEFORE any write, so no job is silently mislabelled.
* Transient retry/backoff, retry exhaustion and permanent termination behave exactly
  as before.
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402
from services import seo_refresh_queue as q  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _run(coro):
    return asyncio.run(coro)


async def _with_queue(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
    db = client[iso_name]
    queue = q.SEORefreshQueue(db)
    try:
        await queue.ensure_indexes()
        return await fn(queue)
    finally:
        try:
            await client.drop_database(iso_name)
        finally:
            client.close()


def _pid():
    return uuid.uuid4().hex[:24]


def message_of(excinfo):
    return str(excinfo.value)


# ------------------------------------------------------------ failure class
def test_unsupported_failure_class_is_rejected():
    async def scenario(queue):
        await queue.enqueue("product", _pid(), "product_updated")
        job = await queue.claim_next("w-v1")
        with pytest.raises(ValueError) as exc:
            await queue._fail_terminal(job, "boom", q.utcnow(), failure_class="bogus")
        stored = await queue.collection.find_one({"_id": job["_id"]})
        return message_of(exc), stored

    message, stored = _run(_with_queue(scenario))
    assert "bogus" in message
    assert "permanent" in message and "transient" in message
    # Validation runs before the write, so the live claim is untouched.
    assert stored["status"] == q.STATUS_PROCESSING
    assert "failureClass" not in stored


def test_supported_failure_classes_are_accepted():
    async def scenario(queue):
        results = {}
        for cls in q.FAILURE_CLASSES:
            await queue.enqueue("product", _pid(), "product_updated")
            job = await queue.claim_next("w-v2")
            results[cls] = await queue._fail_terminal(
                job, "boom", q.utcnow(), failure_class=cls
            )
        return results

    results = _run(_with_queue(scenario))
    assert set(results) == set(q.FAILURE_CLASSES)
    assert all(v == q.STATUS_FAILED for v in results.values())


# ------------------------------------------------------- permanent reasons
@pytest.mark.parametrize("reason", [
    q.PERMANENT_REASON_PRODUCT_MISSING,
    q.PERMANENT_REASON_PRODUCT_INVALID,
    q.PERMANENT_REASON_UNSUPPORTED_ENTITY,
    None,
])
def test_supported_permanent_reasons_are_accepted(reason):
    async def scenario(queue):
        await queue.enqueue("product", _pid(), "product_deleted")
        job = await queue.claim_next("w-r1")
        status = await queue.fail_permanent(job, LookupError("gone"), reason=reason)
        stored = await queue.collection.find_one({"_id": job["_id"]})
        return status, stored

    status, stored = _run(_with_queue(scenario))
    assert status == q.STATUS_FAILED
    assert stored["status"] == q.STATUS_FAILED
    assert stored["failureClass"] == q.FAILURE_CLASS_PERMANENT
    if reason is None:
        assert "failureReason" not in stored, "an unclassified failure records no reason"
    else:
        assert stored["failureReason"] == reason


@pytest.mark.parametrize("reason", ["bogus", "product_deleted", "", "SOURCE_SOFT_DELETED"])
def test_unsupported_permanent_reason_is_rejected(reason):
    async def scenario(queue):
        await queue.enqueue("product", _pid(), "product_deleted")
        job = await queue.claim_next("w-r2")
        with pytest.raises(ValueError) as exc:
            await queue.fail_permanent(job, LookupError("gone"), reason=reason)
        stored = await queue.collection.find_one({"_id": job["_id"]})
        return str(exc.value), stored

    message, stored = _run(_with_queue(scenario))
    assert q.PERMANENT_REASON_PRODUCT_MISSING in message
    assert stored["status"] == q.STATUS_PROCESSING, "the claim must be untouched"


# ------------------------------------------- unchanged retry/failure behaviour
def test_transient_failure_still_retries_with_backoff():
    async def scenario(queue):
        await queue.enqueue("product", _pid(), "product_updated")
        job = await queue.claim_next("w-t1")
        status = await queue.fail_retryable(job, RuntimeError("transient"))
        stored = await queue.collection.find_one({"_id": job["_id"]})
        return status, stored

    status, stored = _run(_with_queue(scenario))
    assert status == q.STATUS_RETRY
    assert stored["status"] == q.STATUS_RETRY
    assert stored["failureClass"] == q.FAILURE_CLASS_TRANSIENT
    assert stored["retryExhausted"] is False
    assert stored["nextAttemptAt"] > datetime.now(timezone.utc) - timedelta(seconds=5)


def test_transient_exhaustion_still_fails_terminally():
    async def scenario(queue):
        await queue.enqueue("product", _pid(), "product_updated", max_attempts=1)
        job = await queue.claim_next("w-t2")
        status = await queue.fail_retryable(job, RuntimeError("boom"))
        stored = await queue.collection.find_one({"_id": job["_id"]})
        return status, stored

    status, stored = _run(_with_queue(scenario))
    assert status == q.STATUS_FAILED
    assert stored["failureClass"] == q.FAILURE_CLASS_TRANSIENT
    assert stored["retryExhausted"] is True


def test_closure_reason_is_not_a_permanent_reason():
    """A soft-delete closure is a distinct vocabulary from a permanent failure."""
    assert q.CLOSURE_REASON_SOURCE_SOFT_DELETED == "source_soft_deleted"
    assert q.CLOSURE_REASON_SOURCE_SOFT_DELETED not in q.PERMANENT_REASONS
    assert q.CLOSURE_REASON_SOURCE_SOFT_DELETED != q.PERMANENT_REASON_PRODUCT_MISSING
