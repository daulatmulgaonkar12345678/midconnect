"""
The abandoned-claim recovery race: proving the ORDER of the two writes.

A recovery pass must decide two things about one expired claim:

  1. move its queue row out of PROCESSING (RETRY, or FAILED at the attempt ceiling);
  2. give back the product ownership that claim still holds.

The defect was the order. Recovery released the product FIRST, using a lease token it had
read earlier, and moved the queue row afterwards. A worker whose lease had merely *looked*
expired could renew it in the window between those two steps -- ``renew_lease`` only
rewrites ``lockedAt`` -- and recovery would then strip product ownership from a worker that
was demonstrably alive, handing its product to nobody.

The fix arbitrates the queue row first, with a conditional update that requires the same
job id, PROCESSING, ``lockedAt < cutoff`` and the lease token recovery read. A renewal and
that transition compete for the same row, so exactly one of them wins, and the product is
released only for the claim that lost.

These tests pin BOTH orderings deterministically by driving the real
``recover_abandoned`` / ``renew_lease`` / ``renew_product`` / ``release_product`` and
injecting the intervening operation at the exact instant it would really happen -- inside
the recovery's own candidate read, which is the last moment before the arbitration. No
sleep-based timing is used, so the result does not depend on machine speed.

Disposable MongoDB only.
"""
import asyncio
import inspect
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

T = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)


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


async def _with_naive_db(fn):
    """Same harness, but connected as PRODUCTION connects: no ``tz_aware``.

    ``server.py`` builds the application client WITHOUT ``tz_aware``, so every datetime read
    back from MongoDB is NAIVE UTC while this module's cutoffs are AWARE. Every other test
    in this file uses ``tz_aware=True``, which is why that mismatch shipped: the suite was
    more forgiving than the caller. This harness closes that gap by reproducing the
    production decoding on the same disposable database.
    """
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000, tz_aware=False)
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


async def _claimed(db, *, worker="worker-1", max_attempts=None):
    """One PROCESSING job over one product, with the product owned by that claim."""
    cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
    pid = ObjectId()
    await db.products.insert_one({
        "_id": pid, "name": "centrifugal pump", "slug": "centrifugal-pump",
        "categoryId": cat.inserted_id, "isActive": True, "isDeleted": False,
        "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
    })
    queue = q.SEORefreshQueue(db)
    await queue.enqueue(
        q.ENTITY_PRODUCT, str(pid), "product_updated",
        **({"max_attempts": max_attempts} if max_attempts else {}),
    )
    job = await queue.claim_next(worker)
    assert job is not None
    # The claim takes the product, exactly as the worker does before generating.
    acquired = await queue.acquire_product(job)
    assert acquired is True, "the claim must own its product before the race starts"
    product = await db.products.find_one({"_id": pid})
    assert product[q.PRODUCT_OWNER_TOKEN_FIELD] == job["leaseToken"]
    return pid, queue, job


async def _expire_lease(db, job):
    """Force the lease into the past, exactly as a dead worker leaves it."""
    past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
    await db[q.COLLECTION_NAME].update_one(
        {"_id": job["_id"]}, {"$set": {"lockedAt": past}}
    )


#: The worker id every seeded claim is leased to. ONE live worker holding several jobs is
#: the ordinary case. Recovery's conditional transitions pin ``_id``/``status``/
#: ``lockedAt``/``leaseToken`` and never read ``lockedBy``, while ``renew_lease`` requires
#: it -- which is why the renewal built from a snapshot has to supply it.
_LIVE_WORKER = "worker-live"


async def _seed_expired_claim(
    db, *, slug, owner_token, locked_at, claim_seq, category_id,
    attempts=1, locked_by=_LIVE_WORKER, job_id=None,
):
    """One PROCESSING claim, lease expired, owning its product -- at a FIXED time.

    Written directly rather than through ``enqueue``/``claim_next`` so ``lockedAt`` is
    under the test's control. Candidate ORDER must come from data, never from the order
    MongoDB happens to store documents in (an insertion order is not an ordering rule, and
    a test that leans on it proves nothing about the keyset cursor).

    The product's ownership is CURRENT (its deadline is ahead): the product lease and the
    job lease are fenced separately, and ``release_product`` is fenced on the TOKEN alone,
    so a clear by recovery is a real, observable event for every seeded claim.
    """
    pid = ObjectId()
    await db.products.insert_one({
        "_id": pid, "name": slug, "slug": slug, "categoryId": category_id,
        "isActive": True, "isDeleted": False, "deletedAt": None,
        "updatedAt": T, "seoFreshAt": None,
        q.PRODUCT_OWNER_TOKEN_FIELD: owner_token,
        q.PRODUCT_OWNER_DEADLINE_FIELD: (
            datetime.now(timezone.utc) + timedelta(seconds=q.LEASE_SECONDS)
        ),
        q.PRODUCT_FENCE_FIELD: claim_seq,
    })
    # A test that needs a CONTROLLED (lockedAt, _id) order passes its own ``job_id``.
    # Left to ObjectId() the id would follow the insertion counter: deterministic in
    # practice, but an ordering under test should be stated, not relied on.
    job_id = job_id or ObjectId()
    await db[q.COLLECTION_NAME].insert_one({
        "_id": job_id,
        "entityType": q.ENTITY_PRODUCT,
        "entityId": str(pid),
        "eventType": "product_updated",
        "status": q.STATUS_PROCESSING,
        "attempts": attempts,
        "maxAttempts": q.DEFAULT_MAX_ATTEMPTS,
        "lockedAt": locked_at,
        "lockedBy": locked_by,
        "leaseToken": owner_token,
        "nextAttemptAt": locked_at,
        "lastError": None,
        "sourceVersion": 1,
        "dedupeKey": f"{q.ENTITY_PRODUCT}:{pid}",
        "priority": 0,
        "createdAt": locked_at,
        "updatedAt": locked_at,
        q.CLAIM_SEQ_FIELD: claim_seq,
    })
    return {
        "id": job_id, "product_id": pid, "token": owner_token,
        "locked_at": locked_at, "seq": claim_seq,
    }


class _Interleave:
    """Run one operation inside recovery's candidate read, in the real race window.

    Recovery SNAPSHOTS its expired claimants (one ``find``), then arbitrates each row with
    a conditional update. The window the defect needed is between those two: the stale row
    has already been observed, and recovery is about to act on it.

    So the interception snapshots first, then performs the interleaved operation, then
    returns the snapshot it already took. Acting before the snapshot would be a WEAKER
    scenario -- the renewal would simply move the row out of recovery's query and the
    arbitration would never be exercised. Under the old pre-pass this ordering reproduces
    the defect deterministically; under the fix the conditional update is what decides it.

    ``action`` may take no arguments, or ONE argument: the snapshot recovery just read.
    ``snapshots`` records every intercepted batch, so a test can prove WHICH candidates a
    batch contained (order, timestamps) instead of assuming them.
    """

    def __init__(self, queue, action, *, times=1):
        self.queue = queue
        self.action = action
        self.times = times
        self.calls = 0
        self.result = None
        self.snapshots = []
        self._wants_rows = len(inspect.signature(action).parameters) >= 1
        self._original = queue.collection.find

    async def _interleave(self, rows):
        if self._wants_rows:
            return await self.action(rows)
        return await self.action()

    def start(self):
        def hook(*args, **kwargs):
            if self.calls < self.times:
                self.calls += 1
                real_find = self._original

                class _Cursor:
                    def __getattr__(inner, name):
                        return getattr(real_find(*args, **kwargs), name)

                    async def to_list(inner, *a, **k):
                        # 1. the snapshot recovery is about to arbitrate. The real cursor
                        #    is rebuilt from the SAME arguments, so the ``sort`` recovery
                        #    asked for is the sort the snapshot shows -- an interception
                        #    may not quietly change the ordering under test.
                        rows = await real_find(*args, **kwargs).to_list(*a, **k)
                        self.snapshots.append(list(rows))
                        # 2. the interleaved operation, in the window after it
                        self.result = await self._interleave(rows)
                        # 3. recovery proceeds with what it already saw
                        return rows

                return _Cursor()
            return self._original(*args, **kwargs)

        self.queue.collection.find = hook
        return self

    def stop(self):
        self.queue.collection.find = self._original


class _FailingClassification:
    """Make recovery's re-read of one job raise, inside the classification block.

    Recovery only classifies a candidate after BOTH conditional transitions decline without
    raising, so a test has to put the row in that state first -- ``_Interleave`` does it by
    having a successor overwrite the lease token in the snapshot/arbitration window. This
    then raises from the real ``find_one`` that the classification performs, so the
    classification code itself runs unchanged.

    SCOPE, stated plainly: a raise from this ``find_one`` was ALREADY caught by the guard
    that existed before the timezone fix, whose ``try`` wrapped this very read. This helper
    therefore does NOT reproduce a pre-fix defect. It is supplemental coverage: it pins the
    observable behaviour of the classification path -- step over the row, keep its product
    ownership, still recover the claim behind it -- and it stays true if that path is
    reworked. The demonstrated non-vacuous regression test for the defect that was actually
    fixed is ``test_live_renewal_under_a_naive_client_does_not_break_recovery``, where a
    naive timestamp reaches the comparison that sat OUTSIDE the pre-fix read guard.
    """

    def __init__(self, queue, job_id, *, times=1):
        self.queue = queue
        self.job_id = job_id
        self.times = times
        self.fired = 0
        self._original = queue.collection.find_one

    def start(self):
        original = self._original

        async def hook(filter_, *args, **kwargs):
            if (
                self.fired < self.times
                and isinstance(filter_, dict)
                and filter_.get("_id") == self.job_id
            ):
                self.fired += 1
                raise RuntimeError("simulated classification read failure")
            return await original(filter_, *args, **kwargs)

        self.queue.collection.find_one = hook
        return self

    def stop(self):
        self.queue.collection.find_one = self._original


class _FailingTransitions:
    """Make recovery's conditional queue update for ONE job raise, for real.

    An ``UNDECIDED`` outcome is injected at its source rather than by monkeypatching
    ``_recover_one_expired_claim``: the whole point is to exercise the real helper, the real
    two ceiling transitions and the real drain loop, so that what the loop does with an
    undecided row is this code's behaviour and not a stub's.

    ``times`` bounds how often the failure fires, which is how a TRANSIENT database error
    (fail once, then the row is fine) is told apart from a PERSISTENT one (fail always).
    Every other update, including the product release, passes straight through.
    """

    def __init__(self, queue, job_id, *, times=1):
        self.queue = queue
        self.job_id = job_id
        self.times = times
        self.fired = 0
        self._original = queue.collection.update_one

    def start(self):
        original = self._original

        async def hook(filter_, update, *args, **kwargs):
            if (
                self.fired < self.times
                and isinstance(filter_, dict)
                and filter_.get("_id") == self.job_id
                and filter_.get("status") == q.STATUS_PROCESSING
            ):
                self.fired += 1
                raise RuntimeError("simulated database failure during recovery")
            return await original(filter_, update, *args, **kwargs)

        self.queue.collection.update_one = hook
        return self

    def stop(self):
        self.queue.collection.update_one = self._original


# ============================================== ordering 1: recovery wins the row
def test_recovery_wins_the_queue_row_and_releases_the_old_ownership():
    """Recovery's conditional update lands first: the claim is dead, so it loses both.

    The worker then finds its own renewal refused -- which is how it learns to stop --
    and the product is free for the next claim.
    """
    async def scenario(db):
        pid, queue, job = await _claimed(db)
        await _expire_lease(db, job)

        recovered = await queue.recover_abandoned()
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        product = await db.products.find_one({"_id": pid})

        # The worker's renewal now fails, because the row is no longer its PROCESSING row.
        renewed_job = await queue.renew_lease(job)
        renewed_product = await queue.renew_product(job)
        return recovered, stored, product, renewed_job, renewed_product

    recovered, stored, product, renewed_job, renewed_product = _run(_with_db(scenario))

    assert recovered == 1, "the expired claim must be recovered"
    assert stored["status"] == q.STATUS_RETRY
    assert stored["leaseToken"] is None
    assert stored["lockedAt"] is None
    assert stored["lastError"] == "LeaseExpired: worker did not finish"
    assert stored["nextAttemptAt"] is not None, "a retry keeps its retry timestamp"
    assert product.get(q.PRODUCT_OWNER_TOKEN_FIELD) is None, "the dead claim's product is released"
    assert product.get(q.PRODUCT_OWNER_DEADLINE_FIELD) is None
    assert renewed_job is False, "a recovered claim must not be able to renew its job"
    assert renewed_product is False, "a recovered claim must not be able to renew its product"


# ============================================ ordering 2: the renewal wins the row
def test_a_renewal_that_wins_first_keeps_the_product_ownership():
    """The live worker renews before recovery arbitrates: recovery must change nothing.

    This is the defect itself. The renewal only rewrites ``lockedAt``, so the conditional
    transition no longer matches ``lockedAt < cutoff``, and the living claim keeps its job
    and its product.
    """
    async def scenario(db):
        pid, queue, job = await _claimed(db)
        await _expire_lease(db, job)

        renewals = {}

        async def renew():
            # The worker's heartbeat, landing between recovery's read and its decision.
            renewals["job"] = await queue.renew_lease(job)
            renewals["product"] = await queue.renew_product(job)
            return None

        race = _Interleave(queue, renew).start()
        try:
            recovered = await queue.recover_abandoned()
        finally:
            race.stop()

        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        product = await db.products.find_one({"_id": pid})
        return recovered, stored, product, job, renewals

    recovered, stored, product, job, renewals = _run(_with_db(scenario))

    assert renewals["job"] is True, "the renewal must win the queue row"
    assert renewals["product"] is True, "the renewal must win the product deadline"
    assert recovered == 0, "recovery must not recover a claim that renewed"
    assert stored["status"] == q.STATUS_PROCESSING, "the live claim keeps its job"
    assert stored["leaseToken"] == job["leaseToken"]
    assert stored["lockedBy"] == "worker-1"
    assert stored["lastError"] is None
    assert product.get(q.PRODUCT_OWNER_TOKEN_FIELD) == job["leaseToken"], (
        "a renewal that wins must prevent recovery from releasing product ownership"
    )
    assert product.get(q.PRODUCT_OWNER_DEADLINE_FIELD) is not None


def test_a_renewal_of_the_job_only_still_prevents_the_release():
    """Renewing the JOB is sufficient: that is the write that moves ``lockedAt``."""
    async def scenario(db):
        pid, queue, job = await _claimed(db)
        await _expire_lease(db, job)

        async def renew_job_only():
            assert await queue.renew_lease(job) is True
            return None

        race = _Interleave(queue, renew_job_only).start()
        try:
            recovered = await queue.recover_abandoned()
        finally:
            race.stop()

        product = await db.products.find_one({"_id": pid})
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        return recovered, stored, product, job

    recovered, stored, product, job = _run(_with_db(scenario))
    assert recovered == 0
    assert stored["status"] == q.STATUS_PROCESSING
    assert product.get(q.PRODUCT_OWNER_TOKEN_FIELD) == job["leaseToken"], (
        "renewing the queue lease alone must keep the product ownership"
    )


# ==================================================== a successor is never cleared
def test_recovery_never_clears_a_successors_ownership():
    """A product already taken over by the NEXT claim survives the old claim's recovery.

    The recovered claim's token is stale by then. Even if the release were attempted with
    it, ``release_product`` is fenced on the token, so it is a no-op.
    """
    async def scenario(db):
        pid, queue, job = await _claimed(db)
        await _expire_lease(db, job)

        successor = {}

        async def take_over():
            # Recovery has read the stale row. Hand the product to the successor first.
            await db.products.update_one(
                {"_id": pid},
                {"$set": {
                    q.PRODUCT_OWNER_TOKEN_FIELD: "successor-token",
                    q.PRODUCT_OWNER_DEADLINE_FIELD: datetime.now(timezone.utc) + timedelta(minutes=5),
                }},
            )
            successor["token"] = "successor-token"
            return None

        race = _Interleave(queue, take_over).start()
        try:
            recovered = await queue.recover_abandoned()
        finally:
            race.stop()

        product = await db.products.find_one({"_id": pid})
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        return recovered, stored, product, successor

    recovered, stored, product, successor = _run(_with_db(scenario))

    assert recovered == 1, "the expired claim itself is still recovered"
    assert stored["status"] == q.STATUS_RETRY
    assert stored["leaseToken"] is None
    assert product.get(q.PRODUCT_OWNER_TOKEN_FIELD) == successor["token"], (
        "recovery must never clear the successor's ownership"
    )
    assert product.get(q.PRODUCT_OWNER_DEADLINE_FIELD) is not None


# ============================================ partial failure: release blows up
def test_a_failed_product_release_does_not_revert_the_recovered_queue_row(monkeypatch):
    """The queue transition is the decision; a failing release only falls back to the deadline."""
    async def scenario(db):
        pid, queue, job = await _claimed(db)
        await _expire_lease(db, job)

        async def broken_release(_job):
            raise RuntimeError("simulated product write failure")

        monkeypatch.setattr(queue, "release_product", broken_release)
        recovered = await queue.recover_abandoned()
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        product = await db.products.find_one({"_id": pid})
        return recovered, stored, product, job

    recovered, stored, product, job = _run(_with_db(scenario))

    assert recovered == 1, "the queue row is still recovered"
    assert stored["status"] == q.STATUS_RETRY, "the recovered row must not be reverted"
    assert stored["leaseToken"] is None
    # The product keeps the dead claim's leftover ownership, and its DEADLINE is the
    # fallback that frees it -- never a blind clear.
    assert product.get(q.PRODUCT_OWNER_TOKEN_FIELD) == job["leaseToken"]
    assert product.get(q.PRODUCT_OWNER_DEADLINE_FIELD) is not None


def test_a_release_error_does_not_stop_the_rest_of_the_sweep(monkeypatch):
    """One undecidable product must not abandon the other expired claims in the pass."""
    async def scenario(db):
        pid_a, queue, job_a = await _claimed(db, worker="worker-1")

        # A second expired claim, over a second product.
        cat = await db.categories.find_one({})
        pid_b = ObjectId()
        await db.products.insert_one({
            "_id": pid_b, "name": "gate valve", "slug": "gate-valve",
            "categoryId": cat["_id"], "isActive": True, "isDeleted": False,
            "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
        })
        await queue.enqueue(q.ENTITY_PRODUCT, str(pid_b), "product_updated")
        job_b = await queue.claim_next("worker-2")
        assert await queue.acquire_product(job_b) is True

        past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
        await db[q.COLLECTION_NAME].update_many(
            {"status": q.STATUS_PROCESSING}, {"$set": {"lockedAt": past}}
        )

        original = queue.release_product
        seen = {"n": 0}

        async def flaky_release(job):
            seen["n"] += 1
            if seen["n"] == 1:
                raise RuntimeError("simulated failure for the first product")
            return await original(job)

        monkeypatch.setattr(queue, "release_product", flaky_release)
        recovered = await queue.recover_abandoned()

        rows = await db[q.COLLECTION_NAME].find({}).to_list(10)
        products = {
            "a": await db.products.find_one({"_id": pid_a}),
            "b": await db.products.find_one({"_id": pid_b}),
        }
        return recovered, rows, products, (job_a, job_b)

    recovered, rows, products, jobs = _run(_with_db(scenario))

    assert recovered == 2, "both expired claims are recovered"
    assert all(r["status"] == q.STATUS_RETRY for r in rows), "neither row is left PROCESSING"
    released = [p for p in products.values() if p.get(q.PRODUCT_OWNER_TOKEN_FIELD) is None]
    assert len(released) == 1, "the claim whose release worked is freed; the other waits for its deadline"


# ======================================= attempt ceiling and retry semantics kept
def test_recovery_at_the_attempt_ceiling_fails_the_job_and_still_releases_the_product():
    async def scenario(db):
        pid, queue, job = await _claimed(db, max_attempts=1)
        await _expire_lease(db, job)
        recovered = await queue.recover_abandoned()
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        product = await db.products.find_one({"_id": pid})
        claimable = await queue.claim_next("worker-2")
        return recovered, stored, product, claimable

    recovered, stored, product, claimable = _run(_with_db(scenario))
    assert recovered == 1
    assert stored["status"] == q.STATUS_FAILED
    assert stored["lastError"] == "LeaseExpired: attempts exhausted"
    assert stored["leaseToken"] is None
    assert stored["lockedAt"] is None
    assert claimable is None, "an exhausted job must not be claimable again"
    assert product.get(q.PRODUCT_OWNER_TOKEN_FIELD) is None


def test_recovery_normalizes_a_malformed_ceiling_before_deciding():
    """An unusable stored ceiling is normalized, so the row is still decided -- as before.

    The ceiling is applied inside the query (``$convert`` with a default, lifted to the
    minimum by ``$cond``), so a job whose ``maxAttempts`` is an array, a string or missing
    still resolves to a real ceiling. Recovery therefore neither skips it for ever nor
    treats an unbounded value as exhausted; this is the previous behaviour, kept.
    """
    async def scenario(db):
        pid, queue, job = await _claimed(db)
        await _expire_lease(db, job)
        await db[q.COLLECTION_NAME].update_one(
            {"_id": job["_id"]}, {"$set": {"maxAttempts": ["not", "a", "ceiling"]}}
        )
        recovered = await queue.recover_abandoned()
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        product = await db.products.find_one({"_id": pid})
        return recovered, stored, product

    recovered, stored, product = _run(_with_db(scenario))
    from services.seo_refresh_queue import normalize_max_attempts

    ceiling = normalize_max_attempts(["not", "a", "ceiling"])
    assert ceiling >= 1
    assert recovered == 1, "the normalized ceiling still decides the row"
    # attempts (1) is below the fallback ceiling (5), so it is a RETRY.
    assert stored["status"] == q.STATUS_RETRY
    assert stored["leaseToken"] is None
    assert product.get(q.PRODUCT_OWNER_TOKEN_FIELD) is None


def test_recovery_at_an_exhausted_ceiling_needs_no_second_pass():
    """A numeric string ceiling counts as exhausted exactly like an int, and still releases."""
    async def scenario(db):
        pid, queue, job = await _claimed(db)
        await _expire_lease(db, job)
        await db[q.COLLECTION_NAME].update_one(
            {"_id": job["_id"]}, {"$set": {"maxAttempts": "1"}}
        )
        recovered = await queue.recover_abandoned()
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        product = await db.products.find_one({"_id": pid})
        return recovered, stored, product

    recovered, stored, product = _run(_with_db(scenario))
    assert recovered == 1
    assert stored["status"] == q.STATUS_FAILED
    assert stored["lastError"] == "LeaseExpired: attempts exhausted"
    assert product.get(q.PRODUCT_OWNER_TOKEN_FIELD) is None


# ================================================= one call still drains the backlog
def test_one_call_recovers_more_claims_than_a_single_batch(monkeypatch):
    """The batch bound must not quietly make recovery partial.

    ``recover_abandoned`` used to recover every expired job in one ``update_many``. It now
    arbitrates row by row in bounded batches, so a backlog larger than one batch must still
    be drained by a single call -- otherwise recovery would need an external loop nobody
    provides, and expired claims would pile up between ticks.
    """
    async def scenario(db):
        cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
        queue = q.SEORefreshQueue(db)
        pids = []
        for i in range(5):
            pid = ObjectId()
            await db.products.insert_one({
                "_id": pid, "name": f"pump {i}", "slug": f"pump-{i}",
                "categoryId": cat.inserted_id, "isActive": True, "isDeleted": False,
                "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
            })
            await queue.enqueue(q.ENTITY_PRODUCT, str(pid), "product_updated")
            pids.append(pid)
        for i in range(5):
            await queue.claim_next(f"worker-{i}")

        past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
        await db[q.COLLECTION_NAME].update_many(
            {"status": q.STATUS_PROCESSING}, {"$set": {"lockedAt": past}}
        )
        # Force several passes: a batch of 2 cannot hold five expired claims.
        monkeypatch.setattr(q, "MAX_RECOVERY_BATCH", 2)
        recovered = await queue.recover_abandoned()
        rows = await db[q.COLLECTION_NAME].find({}).to_list(10)
        return recovered, rows

    recovered, rows = _run(_with_db(scenario))
    assert recovered == 5, "one call must drain a backlog larger than one batch"
    assert len(rows) == 5
    assert all(r["status"] == q.STATUS_RETRY for r in rows)
    assert all(r["leaseToken"] is None for r in rows)


def test_a_pass_where_nothing_can_be_recovered_terminates(monkeypatch):
    """The drain loop must stop when a batch wins no row, not spin.

    A claim that keeps renewing is exactly this case: it stays a candidate for ever inside
    one pass, so a loop that only ended on an empty batch would never end. The renewed
    candidate is classified NO_LONGER_EXPIRED -- skipped, never retried in the same pass.
    """
    async def scenario(db):
        _pid, queue, job = await _claimed(db)
        await _expire_lease(db, job)
        calls = {"n": 0}

        async def never_wins(_job, _cutoff):
            calls["n"] += 1
            return q._RecoveryOutcome.NO_LONGER_EXPIRED

        monkeypatch.setattr(queue, "_recover_one_expired_claim", never_wins)
        recovered = await queue.recover_abandoned()
        return recovered, calls["n"]

    recovered, attempts = _run(_with_db(scenario))
    assert recovered == 0
    assert attempts == 1, "a candidate that never yields must be looked at once, not retried"


def test_an_undecidable_candidate_is_not_retried_in_the_same_pass(monkeypatch):
    """An UNDECIDED row is stepped over ONCE -- never revisited inside the same pass.

    This is the termination guarantee for requirement 9, kept: a candidate whose state
    cannot be determined (a database error, or a row the transitions cannot move) must not
    make the drain loop revisit it. Looking again would repeat the same answer for ever.

    It is NOT a reason to end the sweep (that was the defect, see the starvation test
    below): the cursor steps strictly past the row, so "tried exactly once" and "the sweep
    still finishes" are both true at the same time. The assertion on the batch count is what
    proves the sweep did not stop dead at the undecidable row.
    """
    async def scenario(db):
        _pid_1, queue, job_1 = await _claimed(db, worker="worker-1")
        cat = await db.categories.find_one({})
        pid_2 = ObjectId()
        await db.products.insert_one({
            "_id": pid_2, "name": "gate valve", "slug": "gate-valve",
            "categoryId": cat["_id"], "isActive": True, "isDeleted": False,
            "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
        })
        await queue.enqueue(q.ENTITY_PRODUCT, str(pid_2), "product_updated")
        job_2 = await queue.claim_next("worker-2")
        assert await queue.acquire_product(job_2) is True

        past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
        await db[q.COLLECTION_NAME].update_many(
            {"status": q.STATUS_PROCESSING}, {"$set": {"lockedAt": past}}
        )

        calls = {"n": 0}

        async def undecidable(_job, _cutoff):
            calls["n"] += 1
            return q._RecoveryOutcome.UNDECIDED

        monkeypatch.setattr(queue, "_recover_one_expired_claim", undecidable)
        recovered = await queue.recover_abandoned()
        rows = await db[q.COLLECTION_NAME].find({}).to_list(10)
        return recovered, calls["n"], rows, (job_1, job_2)

    recovered, attempts, rows, _jobs = _run(_with_db(scenario))
    assert recovered == 0
    assert attempts == 2, (
        "each candidate is examined exactly once: the sweep steps over an undecidable row "
        "and continues, instead of retrying or aborting"
    )
    assert all(r["status"] == q.STATUS_PROCESSING for r in rows), (
        "a stub that never transitions anything leaves every row as it was"
    )


# ===================== an undecidable row must not starve the claims behind it
def test_an_undecidable_first_candidate_does_not_block_later_recovery(monkeypatch):
    """The row recovery cannot decide must not cost the rows behind it their recovery.

    THE DEFECT. The drain loop ended the whole sweep on the first ``UNDECIDED``. One row
    that can never be decided -- permanently unmovable, or hit by a transient database error
    while it happened to be first in ``(lockedAt, _id)`` order -- therefore starved every
    expired claim behind it, in every pass, for as long as it sorted first. The same
    starvation the batch rule caused, one level down.

    THE FIX UNDER TEST. An undecided candidate is counted and STEPPED OVER. The keyset
    cursor advances strictly past it, so it is not re-read in this pass (that is what would
    prevent termination), and the sweep keeps draining the backlog.

    THE SCENARIO. Five expired claims, ``MAX_RECOVERY_BATCH = 2``, explicit ``_id`` values so
    the order is stated rather than incidental:

        c1  lockedAt t0            -> first row of batch 1
        a   lockedAt t1, _id 0xaa  -> UNDECIDABLE, and the LAST row of batch 1
        b   lockedAt t1, _id 0xbb  -> SAME timestamp as ``a``, greater _id
        c   lockedAt t2
        d   lockedAt t2

    ``a`` sits on the batch boundary and ``b`` shares its timestamp. That is deliberate: it
    is the one arrangement where a timestamp-only cursor would step over ``a`` and silently
    skip ``b`` as well. ``b`` being recovered is therefore proof that the composite
    ``(lockedAt, _id)`` cursor -- not merely ``lockedAt`` -- carried the sweep past an
    undecided row correctly.

    ASSERTED. The call returns exactly 4; ``a`` is still PROCESSING with its own lease token
    and still owns its product (nothing was released without a proven win); every other claim
    is RETRY with its queue lease cleared and its product ownership released; the failure
    fired exactly once, so ``a`` was not retried in the pass; no successor token is cleared.
    No sleeps.
    """
    async def scenario(db):
        cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
        queue = q.SEORefreshQueue(db)
        monkeypatch.setattr(q, "MAX_RECOVERY_BATCH", 2)

        base = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 300)
        t0, t1, t2 = base, base + timedelta(seconds=60), base + timedelta(seconds=120)

        ids = {
            "c1": ObjectId("67000000000000000000c1c1"),
            "a": ObjectId("6700000000000000000000aa"),
            "b": ObjectId("6700000000000000000000bb"),
            "c": ObjectId("6700000000000000000000cc"),
            "d": ObjectId("6700000000000000000000dd"),
        }
        plan = [
            ("c1", t0, 101), ("a", t1, 102), ("b", t1, 103),
            ("c", t2, 104), ("d", t2, 105),
        ]
        seeded = {}
        for name, locked_at, seq in plan:
            seeded[name] = await _seed_expired_claim(
                db, slug=f"pump-{name}", owner_token=f"token-{name}",
                locked_at=locked_at, claim_seq=seq,
                category_id=cat.inserted_id, job_id=ids[name],
            )
        # The premise of the timestamp-tie assertion below, stated explicitly.
        assert seeded["a"]["locked_at"] == seeded["b"]["locked_at"]
        assert seeded["a"]["id"] < seeded["b"]["id"]

        fail = _FailingTransitions(queue, seeded["a"]["id"], times=1).start()
        try:
            recovered = await queue.recover_abandoned()
        finally:
            fail.stop()

        rows = {r["_id"]: r for r in await db[q.COLLECTION_NAME].find({}).to_list(10)}
        products = {r["_id"]: r for r in await db.products.find({}).to_list(10)}
        return recovered, fail.fired, seeded, rows, products

    recovered, fired, seeded, rows, products = _run(_with_db(scenario))

    assert recovered == 4, "the four decidable claims must all be recovered in one call"
    assert fired == 1, "the undecidable row is attempted ONCE, never retried in the pass"

    # the undecidable row: untouched, still alive, still the owner
    a_job = rows[seeded["a"]["id"]]
    assert a_job["status"] == q.STATUS_PROCESSING, "an undecided row is never transitioned"
    assert a_job["leaseToken"] == "token-a", "it keeps its own lease"
    # BSON stores datetimes at millisecond precision, so the expiry is compared at that
    # precision rather than at Python's microsecond precision.
    assert a_job["lockedAt"].replace(
        microsecond=(a_job["lockedAt"].microsecond // 1000) * 1000
    ) == seeded["a"]["locked_at"].replace(
        microsecond=(seeded["a"]["locked_at"].microsecond // 1000) * 1000
    ), "and its own expiry"
    assert products[seeded["a"]["product_id"]].get(q.PRODUCT_OWNER_TOKEN_FIELD) == "token-a", (
        "no product ownership is released without a proven queue-row win"
    )

    # the claim BEHIND it that shares its timestamp: recovered, so the cursor is composite
    b_job = rows[seeded["b"]["id"]]
    assert b_job["status"] == q.STATUS_RETRY, (
        "the equal-timestamp row after the undecided one must still be reached"
    )

    for name in ("c1", "b", "c", "d"):
        job = rows[seeded[name]["id"]]
        assert job["status"] == q.STATUS_RETRY, name
        assert job["leaseToken"] is None, name
        assert job["lockedAt"] is None, name
        assert job["lockedBy"] is None, name
        assert products[seeded[name]["product_id"]].get(q.PRODUCT_OWNER_TOKEN_FIELD) is None, (
            f"{name}: the recovered claim's ownership is released"
        )


def test_a_transient_database_error_is_stepped_over_then_heals(monkeypatch):
    """A transient error must neither loop nor block the pass -- and must heal next pass.

    Requirement 1 keeps its meaning: an error must not cause an infinite retry loop. The row
    is attempted once and stepped over, so the pass ends in a bounded number of reads. What
    changes is that the OTHER expired claims are still recovered in that same pass instead
    of being starved by the failing one, and that the next pass -- a fresh sweep with a fresh
    cutoff -- decides the row normally once the error is gone.

    The failure fires ONCE here, which is exactly what "transient" means: same code path,
    same call, one bad update, then the database is healthy again.
    """
    async def scenario(db):
        cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
        queue = q.SEORefreshQueue(db)
        monkeypatch.setattr(q, "MAX_RECOVERY_BATCH", 2)

        base = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 300)
        ids = {
            "a": ObjectId("6700000000000000000000aa"),
            "b": ObjectId("6700000000000000000000bb"),
            "c": ObjectId("6700000000000000000000cc"),
        }
        seeded = {}
        for i, name in enumerate(("a", "b", "c")):
            seeded[name] = await _seed_expired_claim(
                db, slug=f"pump-{name}", owner_token=f"token-{name}",
                # a first, then strictly later rows: the failing row leads the sweep.
                locked_at=base + timedelta(seconds=60 * i), claim_seq=110 + i,
                category_id=cat.inserted_id, job_id=ids[name],
            )

        fail = _FailingTransitions(queue, seeded["a"]["id"], times=1).start()
        try:
            first = await queue.recover_abandoned()
            after_first = await db[q.COLLECTION_NAME].find_one({"_id": seeded["a"]["id"]})
            # Second pass: the error has cleared.
            second = await queue.recover_abandoned()
        finally:
            fail.stop()

        rows = {r["_id"]: r for r in await db[q.COLLECTION_NAME].find({}).to_list(10)}
        products = {r["_id"]: r for r in await db.products.find({}).to_list(10)}
        return first, second, fail.fired, seeded, after_first, rows, products

    first, second, fired, seeded, after_first, rows, products = _run(_with_db(scenario))

    assert fired == 1, "a transient failure fires once and is not retried in the same pass"
    assert first == 2, (
        "the claims behind the failing one are still recovered by the same call"
    )
    assert after_first["status"] == q.STATUS_PROCESSING, (
        "the failing row is left for the next pass, not guessed at"
    )

    assert second == 1, "the next pass decides the row once the error has cleared"
    for name in ("a", "b", "c"):
        job = rows[seeded[name]["id"]]
        assert job["status"] == q.STATUS_RETRY, name
        assert job["leaseToken"] is None, name
        assert products[seeded[name]["product_id"]].get(q.PRODUCT_OWNER_TOKEN_FIELD) is None, (
            f"{name}: ownership released only after its queue row was won"
        )

# ============================================ the arbitration is per row, not global
def test_a_live_renewal_does_not_block_recovery_of_the_other_expired_claims():
    """The per-row order must not turn one live claim into a skipped sweep."""
    async def scenario(db):
        # claim 1 expires and stays expired; claim 2 renews during recovery.
        pid_1, queue, job_1 = await _claimed(db, worker="worker-1")
        cat = await db.categories.find_one({})
        pid_2 = ObjectId()
        await db.products.insert_one({
            "_id": pid_2, "name": "gate valve", "slug": "gate-valve",
            "categoryId": cat["_id"], "isActive": True, "isDeleted": False,
            "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
        })
        await queue.enqueue(q.ENTITY_PRODUCT, str(pid_2), "product_updated")
        job_2 = await queue.claim_next("worker-2")
        assert await queue.acquire_product(job_2) is True

        past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
        await db[q.COLLECTION_NAME].update_many(
            {"status": q.STATUS_PROCESSING}, {"$set": {"lockedAt": past}}
        )
        # Only claim 2 is alive again; claim 1 is left expired.
        await db[q.COLLECTION_NAME].update_one(
            {"_id": job_2["_id"]}, {"$set": {"lockedAt": datetime.now(timezone.utc)}}
        )

        recovered = await queue.recover_abandoned()
        row_1 = await db[q.COLLECTION_NAME].find_one({"_id": job_1["_id"]})
        row_2 = await db[q.COLLECTION_NAME].find_one({"_id": job_2["_id"]})
        product_1 = await db.products.find_one({"_id": pid_1})
        product_2 = await db.products.find_one({"_id": pid_2})
        return recovered, row_1, row_2, product_1, product_2, job_2

    recovered, row_1, row_2, product_1, product_2, job_2 = _run(_with_db(scenario))

    assert recovered == 1
    assert row_1["status"] == q.STATUS_RETRY
    assert product_1.get(q.PRODUCT_OWNER_TOKEN_FIELD) is None, "the dead claim is released"
    assert row_2["status"] == q.STATUS_PROCESSING, "the live claim keeps its job"
    assert product_2.get(q.PRODUCT_OWNER_TOKEN_FIELD) == job_2["leaseToken"], (
        "the live claim keeps its product"
    )


# ====================== keyset draining: a batch where EVERY candidate renews
# ====================== the whole first batch renews and claims beyond it still drain
def test_a_fully_renewed_batch_does_not_stop_later_expired_claims(monkeypatch):
    """The entire first batch renews: the sweep must still reach the claims behind it.

    THE DEFECT. Recovery drained in batches and ended the pass as soon as a batch recovered
    nothing. When every candidate of the current batch renewed between the candidate
    snapshot and its conditional arbitration, that batch LEGITIMATELY recovered nothing --
    and the sweep stopped, although expired claims remained beyond the batch bound. Those
    claims stayed unrecovered for as long as a live worker's renewals kept landing inside
    each pass.

    THE FIX UNDER TEST. The sweep walks a KEYSET CURSOR over (lockedAt, _id): rows it could
    not recover are stepped over, never used as a reason to stop.

    THE SCENARIO. Six expired claims, ``MAX_RECOVERY_BATCH = 2``:

      * the first two share an IDENTICAL ``lockedAt``, so only the ``_id`` tie-breaker gives
        them a defined order -- and the four later claims place them in the first batch
        without any reliance on insertion order;
      * the next four are strictly later, so they sit BEYOND the first batch;
      * the first batch is renewed inside the snapshot/arbitration window -- the exact
        instant the defect needed -- so all of its candidates stop being eligible.

    ASSERTED. The renewed claims stay PROCESSING with their own tokens and keep their product
    ownership (nothing successor-related is cleared); the four later claims ARE recovered by
    the same call; only the recovered claims' ownership is released; the count is exact.
    No sleeps: the interleaving is injected at a fixed point in the code, not timed.
    """
    async def scenario(db):
        cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
        queue = q.SEORefreshQueue(db)
        monkeypatch.setattr(q, "MAX_RECOVERY_BATCH", 2)

        expired_at = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 300)
        seeded = []
        for i in range(6):
            # Two equal timestamps first, then strictly later (and ascending) ones.
            locked_at = expired_at if i < 2 else expired_at + timedelta(seconds=60 * (i - 1))
            seeded.append(await _seed_expired_claim(
                db,
                slug=f"pump-{i}",
                owner_token=f"token-{i}",
                locked_at=locked_at,
                claim_seq=100 + i,
                category_id=cat.inserted_id,
            ))
        assert seeded[0]["locked_at"] == seeded[1]["locked_at"], "the tie must be real"

        renewed = {"job": [], "product": [], "ids": []}

        async def renew_every_candidate(rows):
            # The batch has been snapshotted; arbitration of these rows comes next.
            jobs = [dict(row, lockedBy=_LIVE_WORKER) for row in rows]
            renewed["ids"] = [row["_id"] for row in rows]
            renewed["job"] = [await queue.renew_lease(job) for job in jobs]
            renewed["product"] = [await queue.renew_product(job) for job in jobs]
            return None

        race = _Interleave(queue, renew_every_candidate).start()
        try:
            recovered = await queue.recover_abandoned()
        finally:
            race.stop()

        rows = {r["_id"]: r for r in await db[q.COLLECTION_NAME].find({}).to_list(10)}
        products = {r["_id"]: r for r in await db.products.find({}).to_list(10)}
        return recovered, race.snapshots, renewed, seeded, rows, products

    recovered, snapshots, renewed, seeded, rows, products = _run(_with_db(scenario))

    # ---------------------------------------------------------- the intercepted batch
    assert len(snapshots) >= 1, "the sweep must snapshot a candidate batch"
    first = snapshots[0]
    assert len(first) == 2, "a full batch of MAX_RECOVERY_BATCH candidates"
    assert first[0]["lockedAt"] == first[1]["lockedAt"], (
        "equal timestamps: only the _id tie-breaker can order these two"
    )
    assert first[0]["_id"] < first[1]["_id"], "_id ascending within one timestamp"
    assert {r["_id"] for r in first} == {seeded[0]["id"], seeded[1]["id"]}, (
        "the two earliest claims form the batch -- decided by lockedAt, not by insertion"
    )

    # ------------------------------------------- the renewed claims: alive, still owners
    assert renewed["job"] == [True, True], "the renewals won the queue rows"
    assert renewed["product"] == [True, True], "and the product deadlines"
    renewed_ids = set(renewed["ids"])
    renewed_seeds = [s for s in seeded if s["id"] in renewed_ids]
    assert len(renewed_seeds) == 2
    for seed in renewed_seeds:
        row = rows[seed["id"]]
        product = products[seed["product_id"]]
        assert row["status"] == q.STATUS_PROCESSING, "a renewed claim keeps its job"
        assert row["leaseToken"] == seed["token"], "and its own lease token"
        assert row["lockedAt"] > seed["locked_at"], "its renewal moved the lease forward"
        assert product[q.PRODUCT_OWNER_TOKEN_FIELD] == seed["token"], (
            "a renewal that wins must prevent recovery from releasing product ownership"
        )
        assert product[q.PRODUCT_OWNER_DEADLINE_FIELD] is not None
        assert product[q.PRODUCT_FENCE_FIELD] == seed["seq"], "its fence generation is untouched"

    # ------------------------ the claims BEYOND the renewed batch, in the SAME call
    later_seeds = [s for s in seeded if s["id"] not in renewed_ids]
    assert len(later_seeds) == 4, "four expired claims remain beyond the first batch"
    assert recovered == 4, (
        "a fully renewed first batch must not stop recovery of the expired claims behind it"
    )
    for seed in later_seeds:
        row = rows[seed["id"]]
        product = products[seed["product_id"]]
        assert row["status"] == q.STATUS_RETRY
        assert row["leaseToken"] is None
        assert row["lockedAt"] is None
        assert row["lastError"] == "LeaseExpired: worker did not finish"
        assert row["nextAttemptAt"] is not None, "a retry keeps its retry timestamp"
        assert product[q.PRODUCT_OWNER_TOKEN_FIELD] is None, (
            "the recovered claim's product ownership is released"
        )
        assert product[q.PRODUCT_OWNER_DEADLINE_FIELD] is None

    # ------------------------------- ownership accounting: exactly the recovered claims
    assert len(products) == len(seeded)
    surviving_tokens = sorted(
        (p.get(q.PRODUCT_OWNER_TOKEN_FIELD) or "") for p in products.values()
    )
    assert surviving_tokens == sorted(
        [s["token"] for s in renewed_seeds] + [""] * len(later_seeds)
    ), "only ownership belonging to successfully recovered claims is released"
    assert all(rows[s["id"]]["status"] != q.STATUS_PROCESSING for s in later_seeds)



# ==================================== the NAIVE client production actually uses
# `server.py` builds its client WITHOUT `tz_aware`, so datetimes come back NAIVE UTC while
# the sweep's cutoff is AWARE. Every test above connects with `tz_aware=True`, which is why
# the mismatch shipped: the suite was more forgiving than the caller. These two tests pin
# the production decoding, and the ordinary renewal race on it.
def test_live_renewal_under_a_naive_client_does_not_break_recovery():
    """THE DEFECT THIS HARNESS EXISTS FOR, on the production client configuration.

    A live worker renews a candidate between recovery's snapshot and its arbitration. Both
    transitions then match nothing (``lockedAt`` is no longer before the cutoff), so the row
    reaches the classification's date comparison -- which used to raise
    ``TypeError: can't compare offset-naive and offset-aware datetimes`` on a naive client
    and abort the whole sweep.

    Required now: no exception, an integer return, the renewed claim still PROCESSING with
    its own token, and its product ownership intact.
    """

    async def scenario(db):
        cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
        past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
        seed = await _seed_expired_claim(
            db,
            slug="naive-renewed",
            owner_token="tok-naive-renewed",
            locked_at=past,
            claim_seq=1,
            category_id=cat.inserted_id,
        )
        queue = q.SEORefreshQueue(db)

        async def renew_everything(rows):
            for row in rows:
                renewed = await queue.renew_lease(dict(row, lockedBy=_LIVE_WORKER))
                assert renewed, "the live worker's renewal must win"

        interleave = _Interleave(queue, renew_everything).start()
        try:
            recovered = await queue.recover_abandoned(lease_seconds=60)
        finally:
            interleave.stop()

        row = await db[q.COLLECTION_NAME].find_one({"_id": seed["id"]})
        product = await db.products.find_one({"_id": seed["product_id"]})
        return recovered, row, product

    recovered, row, product = _run(_with_naive_db(scenario))

    assert recovered == 0, "a claim that renewed is not recovered"
    assert isinstance(recovered, int)
    assert row["status"] == q.STATUS_PROCESSING, "a renewed claim is still processing"
    assert row["leaseToken"] == "tok-naive-renewed", "it keeps its own token"
    assert row["lockedAt"] is not None
    assert product[q.PRODUCT_OWNER_TOKEN_FIELD] == "tok-naive-renewed", (
        "the renewed claim must not lose its product ownership"
    )


def test_a_naive_client_recovery_still_recovers_an_expired_claim():
    """Control: the naive harness must still RECOVER a claim that really is expired.

    Without this, the test above would pass even if the sweep did nothing at all.
    """

    async def scenario(db):
        cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
        past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
        seed = await _seed_expired_claim(
            db,
            slug="naive-expired",
            owner_token="tok-naive-expired",
            locked_at=past,
            claim_seq=1,
            category_id=cat.inserted_id,
        )
        queue = q.SEORefreshQueue(db)
        recovered = await queue.recover_abandoned(lease_seconds=60)
        row = await db[q.COLLECTION_NAME].find_one({"_id": seed["id"]})
        product = await db.products.find_one({"_id": seed["product_id"]})
        return recovered, row, product

    recovered, row, product = _run(_with_naive_db(scenario))

    assert recovered == 1
    assert row["status"] == q.STATUS_RETRY
    assert row["leaseToken"] is None
    assert product[q.PRODUCT_OWNER_TOKEN_FIELD] is None


# ============================== a candidate that cannot be classified must be stepped over
def test_a_candidate_whose_classification_raises_does_not_stop_the_sweep():
    """One candidate's classification raising must not abandon the claims behind it.

    HOW THE CLASSIFICATION PATH IS REACHED: recovery first tries its two conditional queue
    transitions. Here a successor overwrites the candidate's ``leaseToken`` in the
    snapshot/arbitration window, so the stored token no longer matches the snapshot token
    recovery captured -- neither transition can match, and ``_recover_one_expired_claim``
    continues to the classification. The row is still PROCESSING and still before the cutoff,
    so the only remaining step is to re-read it, and that re-read raises on purpose.

    WHAT THIS PINS: the outcome is ``_RecoveryOutcome.UNDECIDED``, not an escaping exception.
    The drain loop counts it, steps over it, and still recovers the expired claim behind it in
    the SAME pass; the undecidable row keeps its status and its product ownership.

    SUPPLEMENTAL COVERAGE, NOT A PRE-FIX REPRODUCTION: the guard predating the timezone fix
    already caught a raise from this ``find_one``, because its ``try`` wrapped the read. The
    genuine pre-fix failure is demonstrated by
    ``test_live_renewal_under_a_naive_client_does_not_break_recovery``, where the naive
    timestamp reaches the comparison that sat outside that guard and aborts the sweep. This
    test runs on the production client shape (``tz_aware=False``) because the sweep has to
    work there; the raise is injected, so its outcome does not depend on that flag.
    """

    async def scenario(db):
        cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
        past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
        first = await _seed_expired_claim(
            db, slug="undecidable-first", owner_token="tok-first",
            locked_at=past, claim_seq=1, category_id=cat.inserted_id,
        )
        later = await _seed_expired_claim(
            db, slug="recoverable-second", owner_token="tok-second",
            locked_at=past + timedelta(seconds=1), claim_seq=2,
            category_id=cat.inserted_id,
        )
        queue = q.SEORefreshQueue(db)

        # Put the candidate in the state recovery classifies from: both transitions must
        # decline without raising. The successor overwrites the lease token in the race
        # window, so the stored token no longer matches the snapshot's and neither
        # conditional update can match -- while the row stays PROCESSING and stays expired.
        async def successor_takes_over(rows):
            await db[q.COLLECTION_NAME].update_one(
                {"_id": first["id"]}, {"$set": {"leaseToken": "tok-successor"}}
            )

        interleave = _Interleave(queue, successor_takes_over).start()
        failing = _FailingClassification(queue, first["id"]).start()
        try:
            recovered = await queue.recover_abandoned(lease_seconds=60)
        finally:
            failing.stop()
            interleave.stop()

        first_row = await db[q.COLLECTION_NAME].find_one({"_id": first["id"]})
        later_row = await db[q.COLLECTION_NAME].find_one({"_id": later["id"]})
        first_product = await db.products.find_one({"_id": first["product_id"]})
        later_product = await db.products.find_one({"_id": later["product_id"]})
        return recovered, failing.fired, first_row, later_row, first_product, later_product

    recovered, fired, first_row, later_row, first_product, later_product = _run(
        _with_naive_db(scenario)
    )

    assert fired == 1, "the classification really did raise, exactly once"
    assert recovered == 1, "the recoverable claim behind it is recovered in the same pass"
    assert later_row["status"] == q.STATUS_RETRY
    assert later_row["leaseToken"] is None
    assert later_product[q.PRODUCT_OWNER_TOKEN_FIELD] is None, (
        "only the recovered claim's ownership is released"
    )
    assert first_row["status"] == q.STATUS_PROCESSING, "an undecidable row is left alone"
    assert first_product[q.PRODUCT_OWNER_TOKEN_FIELD] == "tok-first", (
        "an undecidable row must not lose product ownership"
    )


def test_a_candidate_with_an_unusable_lockedAt_is_stepped_over():
    """A ``lockedAt`` recovery cannot interpret must neither raise nor lose the claim.

    The stored value is replaced with the string ``"not-a-datetime"``. A row like that cannot
    satisfy ``lockedAt < cutoff`` in recovery's own query, so it is never a candidate:
    recovery does not read it, does not classify it, and cannot raise on it. What this pins is
    therefore the sweep's robustness around a corrupted queue document -- the valid expired
    claim behind it is still recovered, and the wrecked row keeps its status and its product
    ownership because recovery never proved it won that row.

    SUPPLEMENTAL COVERAGE: this exercises the server-side filter, not the classification
    guard, and it does not fail against the pre-fix code. The demonstrated non-vacuous
    regression test is ``test_live_renewal_under_a_naive_client_does_not_break_recovery``.

    The name is kept for continuity: it describes the outcome (the row is left in place)
    rather than the mechanism (filtered out before classification).
    """

    async def scenario(db):
        cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
        past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
        bad = await _seed_expired_claim(
            db, slug="bad-locked-at", owner_token="tok-bad",
            locked_at=past, claim_seq=1, category_id=cat.inserted_id,
        )
        good = await _seed_expired_claim(
            db, slug="good-locked-at", owner_token="tok-good",
            locked_at=past + timedelta(seconds=1), claim_seq=2,
            category_id=cat.inserted_id,
        )
        # Wreck the stored value only. A string can never satisfy `lockedAt < cutoff`, so
        # this row drops out of recovery's candidate query -- it is never classified.
        await db[q.COLLECTION_NAME].update_one(
            {"_id": bad["id"]}, {"$set": {"lockedAt": "not-a-datetime"}}
        )
        queue = q.SEORefreshQueue(db)
        recovered = await queue.recover_abandoned(lease_seconds=60)
        bad_row = await db[q.COLLECTION_NAME].find_one({"_id": bad["id"]})
        good_row = await db[q.COLLECTION_NAME].find_one({"_id": good["id"]})
        bad_product = await db.products.find_one({"_id": bad["product_id"]})
        good_product = await db.products.find_one({"_id": good["product_id"]})
        return recovered, bad_row, good_row, bad_product, good_product

    recovered, bad_row, good_row, bad_product, good_product = _run(_with_naive_db(scenario))

    # The malformed row cannot satisfy `lockedAt < cutoff` server-side either, so it is not
    # a candidate at all -- the sweep must simply recover the valid one and not raise.
    assert recovered == 1
    assert good_row["status"] == q.STATUS_RETRY
    assert good_product[q.PRODUCT_OWNER_TOKEN_FIELD] is None
    assert bad_row["status"] == q.STATUS_PROCESSING
    assert bad_product[q.PRODUCT_OWNER_TOKEN_FIELD] == "tok-bad"


def test_locked_before_normalises_both_client_decodings():
    """The comparison itself, independent of any database: aware and naive both work."""

    cutoff = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    naive_before = datetime(2026, 12, 26, 11, 0, 0)
    naive_after = datetime(2026, 12, 26, 13, 0, 0)
    aware_before = datetime(2026, 12, 26, 11, 0, 0, tzinfo=timezone.utc)
    aware_after = datetime(2026, 12, 26, 13, 0, 0, tzinfo=timezone.utc)

    assert q._locked_before(naive_before, cutoff) is True
    assert q._locked_before(naive_after, cutoff) is False
    assert q._locked_before(aware_before, cutoff) is True
    assert q._locked_before(aware_after, cutoff) is False
    assert q._as_aware_utc(naive_before).tzinfo is not None

    with pytest.raises(ValueError):
        q._locked_before("not-a-datetime", cutoff)
    with pytest.raises(ValueError):
        q._locked_before(None, cutoff)
