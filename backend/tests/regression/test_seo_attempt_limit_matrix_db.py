"""
Attempt-limit matrix for the SEO refresh queue (disposable MongoDB only).

Drives the real claim_next / release_claim / recover_abandoned with every maxAttempts
shape named in the review, and records the outcome rather than assuming it. A case that
strands a job is asserted as stranding, so the defect is visible instead of hidden.
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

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

if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)


def _run(coro):
    return asyncio.run(coro)


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000, tz_aware=True)
    db = client[iso]
    try:
        await q.verify_indexes(db, force=True)
        return await fn(db)
    finally:
        q.reset_queue_availability(db)
        try:
            await client.drop_database(iso)
        finally:
            client.close()


async def _one_job(db, *, attempts=None, max_attempts="__missing__", status=None):
    """Insert one job with an explicit attempts/maxAttempts shape."""
    now = datetime.now(timezone.utc)
    doc = {
        "_id": ObjectId(),
        "entityType": q.ENTITY_PRODUCT,
        "entityId": str(ObjectId()),
        "dedupeKey": "product:" + uuid.uuid4().hex,
        "eventType": "product_updated",
        "status": status or q.STATUS_PENDING,
        "priority": 5,
        "attempts": 0 if attempts is None else attempts,
        "sourceVersion": 1,
        "sourceUpdatedAt": now,
        "createdAt": now,
        "updatedAt": now,
        "nextAttemptAt": now,
        "lockedAt": None,
        "lockedBy": None,
    }
    if max_attempts != "__missing__":
        doc["maxAttempts"] = max_attempts
    await db[q.COLLECTION_NAME].insert_one(doc)
    return doc["_id"]


async def _state(db, _id):
    return await db[q.COLLECTION_NAME].find_one({"_id": _id})


# ------------------------------------------------ claimable shapes
def test_missing_maxAttempts_uses_the_default_and_is_claimable():
    async def scenario(db):
        jid = await _one_job(db)
        queue = q.SEORefreshQueue(db)
        claimed = await queue.claim_next("w1")
        return claimed, await _state(db, jid)

    claimed, stored = _run(_with_db(scenario))
    assert claimed is not None, "a job without maxAttempts must still be claimable"
    assert stored["status"] == q.STATUS_PROCESSING
    assert stored["attempts"] == 1


def test_null_maxAttempts_falls_back_to_the_default_and_is_claimable():
    """$ifNull treats null as absent, so this must behave like a missing field."""
    async def scenario(db):
        jid = await _one_job(db, max_attempts=None)
        queue = q.SEORefreshQueue(db)
        claimed = await queue.claim_next("w1")
        return claimed, await _state(db, jid)

    claimed, stored = _run(_with_db(scenario))
    assert claimed is not None, "maxAttempts: null must fall back, not block"
    assert stored["attempts"] == 1


def test_maxAttempts_two_allows_exactly_two_claims():
    async def scenario(db):
        jid = await _one_job(db, max_attempts=2)
        queue = q.SEORefreshQueue(db)
        seen = []
        for _ in range(4):
            job = await queue.claim_next("w1")
            if job is None:
                break
            seen.append(job["attempts"])
            await queue.release_claim(job)
        return seen, await _state(db, jid)

    seen, stored = _run(_with_db(scenario))
    assert seen == [1, 2], "exactly two claims are allowed"
    assert stored["status"] == q.STATUS_FAILED, "an exhausted released job must be FAILED"


# ------------------------------------------------ exhausted shapes
def test_attempts_equal_to_maxAttempts_is_not_claimable():
    async def scenario(db):
        jid = await _one_job(db, attempts=2, max_attempts=2)
        queue = q.SEORefreshQueue(db)
        return await queue.claim_next("w1"), await _state(db, jid)

    claimed, stored = _run(_with_db(scenario))
    assert claimed is None, "a job at its ceiling must not be claimed"
    assert stored["status"] == q.STATUS_PENDING


def test_attempts_greater_than_maxAttempts_is_not_claimable():
    async def scenario(db):
        jid = await _one_job(db, attempts=9, max_attempts=2)
        queue = q.SEORefreshQueue(db)
        return await queue.claim_next("w1"), await _state(db, jid)

    claimed, stored = _run(_with_db(scenario))
    assert claimed is None
    assert stored["status"] == q.STATUS_PENDING


def test_exhausted_PROCESSING_job_becomes_FAILED_via_recovery():
    """The normal route from an exhausted claim: recovery FAILs it, no loop."""
    async def scenario(db):
        jid = await _one_job(db, attempts=2, max_attempts=2, status=q.STATUS_PROCESSING)
        await db[q.COLLECTION_NAME].update_one(
            {"_id": jid},
            {"$set": {"lockedAt": datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)}},
        )
        queue = q.SEORefreshQueue(db)
        recovered = await queue.recover_abandoned()
        return recovered, await _state(db, jid), await queue.claim_next("w2")

    recovered, stored, again = _run(_with_db(scenario))
    assert recovered == 1
    assert stored["status"] == q.STATUS_FAILED
    assert stored["lastError"] == "LeaseExpired: attempts exhausted"
    assert again is None, "a FAILED job must not be claimable again"


def test_released_exhausted_job_is_FAILED_not_stranded():
    """release_claim must FAIL an exhausted job rather than leave it PENDING forever."""
    async def scenario(db):
        jid = await _one_job(db, max_attempts=2)
        queue = q.SEORefreshQueue(db)
        first = await queue.claim_next("w1")     # attempts -> 1
        assert first is not None
        await queue.release_claim(first)         # back to PENDING, attempts still 1
        second = await queue.claim_next("w1")    # attempts -> 2 == maxAttempts
        assert second is not None
        await queue.release_claim(second)        # exhausted: must FAIL, not PENDING
        return await _state(db, jid), await queue.claim_next("w2")

    stored, again = _run(_with_db(scenario))
    assert stored["status"] == q.STATUS_FAILED
    assert stored.get("retryExhausted") is True
    assert again is None


# ------------------------------------------------ measured edge cases
def test_zero_and_negative_maxAttempts_are_normalized_not_stranded():
    """A nonsensical ceiling must be replaced, never honoured.

    The original guard compared against ``$ifNull: [$maxAttempts, DEFAULT]``, which
    replaces only missing/null -- so a stored 0 meant ``attempts < 0``, never true, and
    the job was unclaimable forever while still reading as PENDING. With the ceiling
    normalized inside the query, 0 and -1 behave exactly like "no ceiling given":
    the job is claimable, and it is claimable DEFAULT_MAX_ATTEMPTS times.
    """
    async def scenario(db):
        zero = await _one_job(db, max_attempts=0)
        negative = await _one_job(db, max_attempts=-1)
        queue = q.SEORefreshQueue(db)
        claimed_zero = await queue.claim_next("w1")
        claimed_negative = await queue.claim_next("w1")
        return claimed_zero, claimed_negative, await _state(db, zero), await _state(db, negative)

    claimed_zero, claimed_negative, zero, negative = _run(_with_db(scenario))
    assert claimed_zero is not None, "maxAttempts=0 must fall back to the default, not block"
    assert claimed_negative is not None, "a negative maxAttempts must fall back too"
    assert zero["status"] == q.STATUS_PROCESSING
    assert negative["status"] == q.STATUS_PROCESSING
    # The ceiling is lifted to the default, not to "unlimited".
    assert claimed_zero["attempts"] == 1
    assert zero.get("maxAttempts") == 0, "the raw stored value is left as written"
    assert q.normalize_max_attempts(zero.get("maxAttempts")) == q.DEFAULT_MAX_ATTEMPTS
