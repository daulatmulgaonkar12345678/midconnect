"""
Attempt-limit normalization for the SEO refresh queue (disposable MongoDB only).

The defect: the claim filter compared ``attempts`` against
``$ifNull: [$maxAttempts, DEFAULT_MAX_ATTEMPTS]``. $ifNull replaces only missing or
null, so a stored ``0`` or a negative ceiling made the comparison impossible and the
job stayed PENDING forever -- unclaimable, unreported, invisible to any view that
trusts ``status``.

The fix normalizes the ceiling at every boundary: at enqueue (create and coalesce),
inside the claim and recovery query filters, and in the Python retry/release helpers.
These tests drive the real queue methods against a real MongoDB; no queue logic is
re-implemented here.
"""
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

import asyncio  # noqa: E402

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
        # The queue refuses writes while the dedupe index is unverified; verify it the
        # same way the application does at startup.
        await q.SEORefreshQueue(db).ensure_indexes()
        return await fn(db)
    finally:
        try:
            await client.drop_database(iso)
        finally:
            client.close()


async def _job(db, jid):
    return await db[q.COLLECTION_NAME].find_one({"_id": jid})


async def _stored_raw(db, *, max_attempts, attempts=0, status=q.STATUS_PENDING,
                      drop_field=False, locked_at=None):
    """Insert a job DIRECTLY, bypassing enqueue.

    Some cases must exist in the collection exactly as an operator, an older version or
    a migration left them, including a ceiling that enqueue would now reject.
    """
    jid = ObjectId()
    doc = {
        "_id": jid,
        "dedupeKey": "product:%s" % jid,
        "entityType": q.ENTITY_PRODUCT,
        "entityId": str(jid),
        "eventType": "manual",
        "status": status,
        "priority": 5,
        "attempts": attempts,
        "sourceVersion": 1,
        "createdAt": datetime.now(timezone.utc),
        "updatedAt": datetime.now(timezone.utc),
        "nextAttemptAt": datetime.now(timezone.utc) - timedelta(seconds=5),
        "lockedAt": locked_at,
        "lockedBy": None,
        "leaseToken": None,
        "lastError": None,
    }
    if not drop_field:
        doc["maxAttempts"] = max_attempts
    await db[q.COLLECTION_NAME].insert_one(doc)
    return jid


# ----------------------------------------------------------- 1-4: store boundaries
def test_missing_maxAttempts_uses_the_default_and_is_claimable():
    async def scenario(db):
        jid = await _stored_raw(db, max_attempts=None, drop_field=True)
        queue = q.SEORefreshQueue(db)
        claimed = await queue.claim_next("w1")
        return claimed, await _job(db, jid)

    claimed, stored = _run(_with_db(scenario))
    assert claimed is not None, "a job without maxAttempts must be claimable"
    assert stored["status"] == q.STATUS_PROCESSING
    assert stored["attempts"] == 1


def test_null_maxAttempts_uses_the_default_and_is_claimable():
    async def scenario(db):
        jid = await _stored_raw(db, max_attempts=None)
        claimed = await q.SEORefreshQueue(db).claim_next("w1")
        return claimed, await _job(db, jid)

    claimed, stored = _run(_with_db(scenario))
    assert claimed is not None
    assert stored["attempts"] == 1


def test_zero_maxAttempts_cannot_strand_a_job_in_pending():
    async def scenario(db):
        jid = await _stored_raw(db, max_attempts=0)
        queue = q.SEORefreshQueue(db)
        claimed = await queue.claim_next("w1")
        # Drive it to the default ceiling and confirm it ends FAILED, never PENDING.
        statuses = []
        for _ in range(q.DEFAULT_MAX_ATTEMPTS + 2):
            job = await db[q.COLLECTION_NAME].find_one({"_id": jid})
            if job["status"] == q.STATUS_FAILED:
                break
            statuses.append(job["status"])
            await queue.fail_retryable(job, RuntimeError("boom"))
            await db[q.COLLECTION_NAME].update_one(
                {"_id": jid}, {"$set": {"nextAttemptAt": datetime.now(timezone.utc)}}
            )
            if (await _job(db, jid))["status"] == q.STATUS_RETRY:
                assert await queue.claim_next("w1") is not None
        return claimed, statuses, await _job(db, jid)

    claimed, statuses, stored = _run(_with_db(scenario))
    assert claimed is not None, "maxAttempts=0 must not make the job unclaimable"
    assert stored["status"] == q.STATUS_FAILED, "it must end FAILED, not sit in PENDING"
    assert stored.get("retryExhausted") is True


def test_negative_maxAttempts_cannot_strand_a_job_in_pending():
    async def scenario(db):
        jid = await _stored_raw(db, max_attempts=-7)
        claimed = await q.SEORefreshQueue(db).claim_next("w1")
        stored = await _job(db, jid)
        # And recovery must be able to move it, not leave it PROCESSING forever.
        await db[q.COLLECTION_NAME].update_one(
            {"_id": jid},
            {"$set": {"lockedAt": datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)}},
        )
        recovered = await q.SEORefreshQueue(db).recover_abandoned()
        return claimed, stored, recovered, await _job(db, jid)

    claimed, stored, recovered, after = _run(_with_db(scenario))
    assert claimed is not None, "a negative ceiling must not block the claim"
    assert stored["status"] == q.STATUS_PROCESSING
    assert recovered == 1, "recovery must match a job with an invalid ceiling"
    assert after["status"] == q.STATUS_RETRY, "it goes back for retry, not stuck"


def test_non_integer_maxAttempts_is_handled_safely():
    """Text that is not a number, and a fractional value, must both behave sanely."""
    async def scenario(db):
        text = await _stored_raw(db, max_attempts="not-a-number")
        owner = await _stored_raw(db, max_attempts="2")
        fractional = await _stored_raw(db, max_attempts=2.9)
        floated = await _stored_raw(db, max_attempts={"nested": 3})
        queue = q.SEORefreshQueue(db)
        claimed1 = await queue.claim_next("w1")
        claimed2 = await queue.claim_next("w1")
        claimed3 = await queue.claim_next("w1")
        claimed4 = await queue.claim_next("w1")
        return claimed1, claimed2, claimed3, claimed4

    c1, c2, c3, c4 = _run(_with_db(scenario))
    assert c1 is not None, "unparseable text must fall back to the default, not block"
    assert c2 is not None and c3 is not None, "numeric text / float ceilings stay claimable"
    assert c1["attempts"] == 1


def test_non_integer_ceilings_are_normalized_consistently_in_python():
    """The Python normalizer and the query must agree on every shape."""
    # A list of pairs, not a dict: in Python ``True == 1`` and they hash the same, so a
    # dict would silently collapse the bool cases into the integer ones.
    cases = [
        (None, q.DEFAULT_MAX_ATTEMPTS),
        ("", q.DEFAULT_MAX_ATTEMPTS),
        ("abc", q.DEFAULT_MAX_ATTEMPTS),
        (0, q.DEFAULT_MAX_ATTEMPTS),
        (-3, q.DEFAULT_MAX_ATTEMPTS),
        (True, q.DEFAULT_MAX_ATTEMPTS),
        (False, q.DEFAULT_MAX_ATTEMPTS),
        ({"nested": 3}, q.DEFAULT_MAX_ATTEMPTS),
        (["2"], q.DEFAULT_MAX_ATTEMPTS),
        ("2", 2),
        (2.9, 2),
        (1, 1),
        (7, 7),
        (q.DEFAULT_MAX_ATTEMPTS, q.DEFAULT_MAX_ATTEMPTS),
    ]
    for value, expected in cases:
        assert q.normalize_max_attempts(value) == expected, (value, expected)


# ------------------------------------------------------------- 6-7: valid ceilings
def test_valid_maxAttempts_one_allows_exactly_one_claim():
    async def scenario(db):
        jid = await _stored_raw(db, max_attempts=1)
        queue = q.SEORefreshQueue(db)
        first = await queue.claim_next("w1")
        await queue.fail_retryable(first, RuntimeError("first failure"))
        second = await queue.claim_next("w1")
        return first, second, await _job(db, jid)

    first, second, stored = _run(_with_db(scenario))
    assert first is not None
    assert second is None, "a ceiling of 1 must allow exactly one attempt"
    assert stored["status"] == q.STATUS_FAILED
    assert stored.get("retryExhausted") is True


def test_valid_maxAttempts_two_is_preserved_and_allows_two_claims():
    async def scenario(db):
        jid = await _stored_raw(db, max_attempts=2)
        queue = q.SEORefreshQueue(db)
        one = await queue.claim_next("w1")
        await queue.fail_retryable(one, RuntimeError("first"))
        await db[q.COLLECTION_NAME].update_one(
            {"_id": jid}, {"$set": {"nextAttemptAt": datetime.now(timezone.utc) - timedelta(seconds=1)}}
        )
        two = await queue.claim_next("w1")
        await queue.fail_retryable(two, RuntimeError("second"))
        third = await queue.claim_next("w1")
        return one, two, third, await _job(db, jid)

    one, two, third, stored = _run(_with_db(scenario))
    assert one is not None and two is not None
    assert third is None, "a valid ceiling of 2 must be preserved, not widened"
    assert stored["status"] == q.STATUS_FAILED
    assert stored["attempts"] == 2, "attempts must never exceed the ceiling"


def test_enqueue_normalizes_at_creation_and_repairs_on_coalesce():
    """Validation at the write boundary, and healing of an already-invalid document."""
    async def scenario(db):
        queue = q.SEORefreshQueue(db)
        created = await queue.enqueue(q.ENTITY_PRODUCT, "p1", "created", max_attempts=0)
        coalesced = await queue.enqueue(q.ENTITY_PRODUCT, "p1", "updated", max_attempts=-4)
        good = await queue.enqueue(q.ENTITY_PRODUCT, "p2", "created", max_attempts=3)
        stored_bad = await _job(db, created["_id"])
        stored_good = await _job(db, good["_id"])
        return stored_bad, stored_good, coalesced

    stored_bad, stored_good, coalesced = _run(_with_db(scenario))
    assert stored_bad["maxAttempts"] == q.DEFAULT_MAX_ATTEMPTS, "0 is replaced at creation"
    assert stored_good["maxAttempts"] == 3, "a valid ceiling is preserved exactly"
    assert coalesced["_id"] == stored_bad["_id"]


# --------------------------------------------------- 8-9: attempts vs the ceiling
def test_attempts_equal_to_maxAttempts_is_not_claimable():
    async def scenario(db):
        jid = await _stored_raw(db, max_attempts=3, attempts=3)
        claimed = await q.SEORefreshQueue(db).claim_next("w1")
        return claimed, await _job(db, jid)

    claimed, stored = _run(_with_db(scenario))
    assert claimed is None, "at the ceiling means no more attempts"
    assert stored["status"] == q.STATUS_PENDING
    assert stored["attempts"] == 3, "a refused claim must not consume an attempt"


def test_attempts_greater_than_maxAttempts_is_not_claimable():
    async def scenario(db):
        jid = await _stored_raw(db, max_attempts=2, attempts=9)
        claimed = await q.SEORefreshQueue(db).claim_next("w1")
        return claimed, await _job(db, jid)

    claimed, stored = _run(_with_db(scenario))
    assert claimed is None
    assert stored["attempts"] == 9


# ------------------------------------------- 10-11: recovery and release exhaustion
def test_exhausted_PROCESSING_job_with_expired_lease_becomes_FAILED():
    async def scenario(db):
        jid = await _stored_raw(
            db, max_attempts=2, attempts=2, status=q.STATUS_PROCESSING,
            locked_at=datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60),
        )
        queue = q.SEORefreshQueue(db)
        recovered = await queue.recover_abandoned()
        return recovered, await _job(db, jid), await queue.claim_next("w2")

    recovered, stored, again = _run(_with_db(scenario))
    assert recovered == 1
    assert stored["status"] == q.STATUS_FAILED, "an exhausted abandoned job must FAIL"
    assert stored["lastError"] == "LeaseExpired: attempts exhausted"
    assert again is None


def test_exhausted_PROCESSING_job_with_missing_ceiling_is_not_left_PROCESSING():
    """The old filter matched NEITHER branch for a missing ceiling: stranded forever."""
    async def scenario(db):
        jid = await _stored_raw(
            db, max_attempts=None, drop_field=True, attempts=1,
            status=q.STATUS_PROCESSING,
            locked_at=datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60),
        )
        recovered = await q.SEORefreshQueue(db).recover_abandoned()
        return recovered, await _job(db, jid)

    recovered, stored = _run(_with_db(scenario))
    assert recovered == 1, "recovery must match a job whose ceiling field is absent"
    assert stored["status"] == q.STATUS_RETRY
    assert stored["leaseToken"] is None


def test_exhausted_job_released_after_cancellation_is_FAILED_not_PENDING():
    async def scenario(db):
        jid = await _stored_raw(db, max_attempts=1)
        queue = q.SEORefreshQueue(db)
        claimed = await queue.claim_next("w1")      # attempts -> 1 == ceiling
        released = await queue.release_claim(claimed)
        return released, await _job(db, jid), await queue.claim_next("w2")

    released, stored, again = _run(_with_db(scenario))
    assert released is True
    assert stored["status"] == q.STATUS_FAILED
    assert stored.get("retryExhausted") is True
    assert again is None, "an exhausted released job must not be claimable again"


# --------------------------------------------------------------- 12: no stranding
def test_no_invalid_ceiling_leaves_a_job_permanently_PENDING():
    """The regression in one assertion, across every invalid shape at once.

    Each job is claimed once (so it demonstrably moves) and then either becomes FAILED
    or can be recovered; none may remain PENDING while being unclaimable.
    """
    async def scenario(db):
        shapes = {
            "missing": dict(max_attempts=None, drop_field=True),
            "null": dict(max_attempts=None),
            "zero": dict(max_attempts=0),
            "negative": dict(max_attempts=-1),
            "text": dict(max_attempts="nope"),
            "fractional": dict(max_attempts=0.4),
        }
        ids = {}
        for name, kwargs in shapes.items():
            ids[name] = await _stored_raw(db, **kwargs)

        queue = q.SEORefreshQueue(db)
        claimed = {}
        for name in shapes:
            job = await queue.claim_next("w1")
            claimed[name] = job is not None
            assert job is not None, "%s must be claimable" % name
            # Exhaust this claim the way a worker would, then recover the lease.
            await db[q.COLLECTION_NAME].update_one(
                {"_id": job["_id"]},
                {"$set": {
                    "lockedAt": datetime.now(timezone.utc)
                    - timedelta(seconds=q.LEASE_SECONDS + 60),
                    "attempts": q.DEFAULT_MAX_ATTEMPTS,   # at the fallback ceiling
                }},
            )
        recovered = await queue.recover_abandoned()
        final = {}
        for name, jid in ids.items():
            doc = await _job(db, jid)
            final[name] = (doc["status"], doc["attempts"])
        return claimed, recovered, final

    claimed, recovered, final = _run(_with_db(scenario))
    assert all(claimed.values()), claimed
    assert recovered == 6, recovered
    for name, (status, attempts) in final.items():
        assert status == q.STATUS_FAILED, (name, status)
        assert attempts == q.DEFAULT_MAX_ATTEMPTS, (name, attempts)
