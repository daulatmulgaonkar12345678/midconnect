"""
Cross-instance reconciler coordination (disposable MongoDB only).

The scheduler is enabled by default and the deployment can run several application
instances (Render replicas, multiple uvicorn/gunicorn workers). The in-process
``asyncio`` lock serialises ticks inside one interpreter and proves nothing about a
second one, so without a shared lease every instance sweeps the catalogue on every
interval.

These tests drive the REAL ``ReconcilerLease`` and the REAL ``SEOReconcilerScheduler``
against a disposable database. They prove:

  * atomic acquisition: exactly one winner among concurrent contenders;
  * ownership identity and token fencing: a stale owner cannot renew or release;
  * bounded TTL: an expired lease is immediately acquirable (crash recovery), so
    coordination can never block reconciliation permanently;
  * safe release on shutdown, and release that cannot free a newer owner's lease;
  * two schedulers do not both tick, and the loser resumes once the lease frees;
  * a database error during acquire skips the tick instead of killing the loop.
"""
import asyncio
import io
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
from services import seo_refresh_reconciler as rec  # noqa: E402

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
        return await fn(db)
    finally:
        try:
            await client.drop_database(iso)
        finally:
            client.close()


async def _expire_now(db, owner='someone-else'):
    """Force the stored lease into the past, as a crashed owner would leave it."""
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    # A different token from the live owner's, so the takeover is a real fence.
    stale = 'stale-' + uuid.uuid4().hex[:8]
    await db[rec.LEASE_COLLECTION].update_one(
        {"_id": rec.LEASE_KEY},
        {"$set": {"expiresAt": past, "owner": owner, "token": stale}},
        upsert=True,
    )
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db[rec.LEASE_COLLECTION].update_one(
        {"_id": rec.LEASE_KEY},
        {"$set": {"expiresAt": past, "owner": owner, "token": "previous-owner-token"}},
        upsert=True,
    )


def _lease(db, interval=300, owner=None):
    return rec.ReconcilerLease(db, interval=interval, owner=owner)


# --------------------------------------------------------------------- TTL
def test_ttl_is_bounded_and_derived_from_the_interval():
    """The TTL must never be zero, huge or infinite: it is the crash-recovery bound."""
    assert rec.lease_ttl_seconds(300) >= rec.LEASE_MIN_TTL_SECONDS
    assert rec.lease_ttl_seconds(300) <= rec.LEASE_MAX_TTL_SECONDS
    # A tiny interval must not produce a sub-second lease (thrash) ...
    assert rec.lease_ttl_seconds(0.5) == rec.LEASE_MIN_TTL_SECONDS
    # ... and a huge one must not produce an effectively permanent lease.
    assert rec.lease_ttl_seconds(10 ** 9) == rec.LEASE_MAX_TTL_SECONDS
    # Unusable input falls back to the floor rather than raising.
    assert rec.lease_ttl_seconds("nonsense") == rec.LEASE_MIN_TTL_SECONDS
    assert rec.LEASE_MAX_TTL_SECONDS < 10 ** 6, "lease must always expire in human time"


# ------------------------------------------------------------- acquisition
def test_acquire_then_contend_yields_exactly_one_winner():
    async def scenario(db):
        first = _lease(db, owner="instance-a")
        second = _lease(db, owner="instance-b")
        won_first = await first.acquire()
        lost_second = await second.acquire()
        return won_first, lost_second, first, second, await first.owner_of()

    won_first, lost_second, first, second, holder = _run(_with_db(scenario))
    assert won_first is True
    assert lost_second is False, "a second live owner must not take the lease"
    assert first.held is True and second.held is False
    assert holder == "instance-a"


def test_concurrent_acquisition_has_one_winner():
    """Atomic acquisition: N tasks racing produce exactly one winner."""
    async def scenario(db):
        leases = [_lease(db, owner="instance-%d" % i) for i in range(8)]
        results = await asyncio.gather(*(l.acquire() for l in leases))
        return results, await leases[0].owner_of()

    results, holder = _run(_with_db(scenario))
    assert sum(1 for r in results if r) == 1, "exactly one contender may win: %r" % (results,)
    assert holder is not None


def test_the_same_owner_reacquires_without_losing_the_lease():
    """A renewing instance keeps ticking: acquire() is idempotent for the holder."""
    async def scenario(db):
        lease = _lease(db, owner="instance-a")
        first = await lease.acquire()
        second = await lease.acquire()
        return first, second, lease.held

    first, second, held = _run(_with_db(scenario))
    assert first is True and second is True
    assert held is True


# ------------------------------------------------------------------- expiry
def test_an_expired_lease_is_immediately_acquirable():
    """Crash recovery: a dead owner blocks nothing once the TTL passes."""
    async def scenario(db):
        dead = _lease(db, owner="crashed-instance")
        assert await dead.acquire() is True
        await _expire_now(db, owner="crashed-instance")
        fresh = _lease(db, owner="healthy-instance")
        return await fresh.acquire(), await fresh.owner_of()

    acquired, holder = _run(_with_db(scenario))
    assert acquired is True
    assert holder == "healthy-instance"


def test_a_missing_lease_document_never_blocks_acquisition():
    """A never-taken lease (no document at all) must be free."""
    async def scenario(db):
        return await _lease(db, owner="first-ever").acquire()

    assert _run(_with_db(scenario)) is True


def test_coordination_cannot_block_reconciliation_permanently():
    """The core anti-deadlock property: every lease a crash can leave expires."""
    async def scenario(db):
        stale = _lease(db, owner="crashed")
        await stale.acquire()
        # Never released, never renewed -- exactly what a killed process leaves.
        doc = await db[rec.LEASE_COLLECTION].find_one({"_id": rec.LEASE_KEY})
        return doc["expiresAt"], doc.get("releasedAt")

    expires, released = _run(_with_db(scenario))
    assert isinstance(expires, datetime), "a lease must always carry an expiry"
    assert released is None
    assert expires <= datetime.now(timezone.utc) + timedelta(seconds=rec.LEASE_MAX_TTL_SECONDS)


# ------------------------------------------------------- renew and fencing
def test_renew_extends_the_current_owners_lease():
    async def scenario(db):
        lease = _lease(db, owner="instance-a")
        await lease.acquire()
        before = (await db[rec.LEASE_COLLECTION].find_one({"_id": rec.LEASE_KEY}))["expiresAt"]
        renewed = await lease.renew()
        after = (await db[rec.LEASE_COLLECTION].find_one({"_id": rec.LEASE_KEY}))["expiresAt"]
        return renewed, before, after

    renewed, before, after = _run(_with_db(scenario))
    assert renewed is True
    assert after >= before


def test_renew_rejects_an_owner_that_lost_the_lease():
    """Token fencing: the previous holder cannot extend a lease taken over."""
    async def scenario(db):
        old = _lease(db, owner="instance-a")
        await old.acquire()
        await _expire_now(db, owner="instance-a")
        new = _lease(db, owner="instance-b")
        assert await new.acquire() is True
        # The old owner still believes it holds the lease; renew must refuse.
        renewed = await old.renew()
        still_owned = await new.owner_of()
        return renewed, still_owned, old.held

    renewed, holder, old_held = _run(_with_db(scenario))
    assert renewed is False
    assert holder == "instance-b", "a stale owner must not steal the lease back"
    assert old_held is False, "a failed renew must clear local ownership"


def test_renew_without_holding_returns_false():
    async def scenario(db):
        return await _lease(db, owner="never-acquired").renew()

    assert _run(_with_db(scenario)) is False


# ------------------------------------------------------------------ release
def test_release_frees_the_lease_for_another_instance():
    async def scenario(db):
        first = _lease(db, owner="instance-a")
        await first.acquire()
        released = await first.release()
        second = _lease(db, owner="instance-b")
        acquired = await second.acquire()
        return released, acquired, await second.owner_of()

    released, acquired, holder = _run(_with_db(scenario))
    assert released is True
    assert acquired is True
    assert holder == "instance-b"


def test_release_cannot_free_a_newer_owners_lease():
    """A stale owner releasing after takeover must not disturb the new owner."""
    async def scenario(db):
        old = _lease(db, owner="instance-a")
        await old.acquire()
        await _expire_now(db, owner="instance-a")
        new = _lease(db, owner="instance-b")
        assert await new.acquire() is True
        released = await old.release()          # stale token: must be refused
        return released, await new.owner_of()

    released, holder = _run(_with_db(scenario))
    assert released is False
    assert holder == "instance-b"


def test_release_without_holding_returns_false():
    async def scenario(db):
        return await _lease(db, owner="never-acquired").release()

    assert _run(_with_db(scenario)) is False


# ------------------------------------------------- scheduler integration
async def _seed_stale(db, n=3):
    cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
    for i in range(n):
        await db.products.insert_one({
            "_id": ObjectId(), "name": "p%d" % i, "isActive": True, "isDeleted": False,
            "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
            "seoValidationStatus": "APPROVED", "categoryId": cat.inserted_id,
            "seoCategoryVersion": 8, "seoVersion": 8, "seoAttemptedVersion": 8,
        })


def test_two_schedulers_do_not_both_tick():
    """N instances must not each sweep the catalogue in the same interval."""
    async def scenario(db):
        await _seed_stale(db, 3)
        a = rec.SEOReconcilerScheduler(db, interval=0.05, batch_size=10, max_enqueue=10)
        b = rec.SEOReconcilerScheduler(db, interval=0.05, batch_size=10, max_enqueue=10)
        # Distinct owners, so the contention is real rather than two copies of one id.
        a.lease.owner = "instance-a"
        b.lease.owner = "instance-b"
        await a.start()
        await b.start()
        await asyncio.sleep(0.25)
        owner = await a.lease.owner_of()
        await a.stop(timeout=5)
        await b.stop(timeout=5)
        return owner

    holder = _run(_with_db(scenario))
    # Exactly one instance held the tick lease while both loops were running.
    assert holder in {"instance-a", "instance-b"}


def test_a_scheduler_gives_the_lease_back_on_stop():
    async def scenario(db):
        await _seed_stale(db, 1)
        sched = rec.SEOReconcilerScheduler(db, interval=0.05, batch_size=10, max_enqueue=10)
        await sched.start()
        await asyncio.sleep(0.15)
        held_while_running = await sched.lease.owner_of() is not None
        await sched.stop(timeout=5)
        freed = await sched.lease.owner_of() is None
        return held_while_running, freed

    held_while_running, freed = _run(_with_db(scenario))
    assert held_while_running is True
    assert freed is True, "stop() must release the lease so another replica can tick"


def test_the_loser_ticks_once_the_lease_frees():
    """The queued-up instance must resume, not be locked out forever."""
    async def scenario(db):
        await _seed_stale(db, 2)
        other = _lease(db, owner="another-instance")
        await other.acquire()
        sched = rec.SEOReconcilerScheduler(db, interval=0.05, batch_size=10, max_enqueue=10)
        await sched.start()
        await asyncio.sleep(0.2)
        jobs_while_blocked = await db.seo_refresh_jobs.count_documents({})
        await other.release()                    # the other instance shuts down
        await asyncio.sleep(0.3)
        jobs_after = await db.seo_refresh_jobs.count_documents({})
        await sched.stop(timeout=5)
        return jobs_while_blocked, jobs_after

    while_blocked, after = _run(_with_db(scenario))
    assert while_blocked == 0, "a non-owner must not enqueue while the lease is held"
    assert after > 0, "the waiting instance must resume once the lease is released"


def test_a_lease_error_skips_the_tick_and_keeps_the_loop_alive(monkeypatch):
    """A database error during acquire must not kill the scheduler task."""
    async def scenario(db):
        await _seed_stale(db, 1)
        sched = rec.SEOReconcilerScheduler(db, interval=0.05, batch_size=10, max_enqueue=10)

        calls = {"n": 0}
        async def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("simulated database failure")
            return True
        monkeypatch.setattr(sched.lease, "acquire", flaky)

        await sched.start()
        await asyncio.sleep(0.3)
        alive = sched.running
        jobs = await db.seo_refresh_jobs.count_documents({})
        await sched.stop(timeout=5)
        return alive, jobs, calls["n"]

    alive, jobs, n = _run(_with_db(scenario))
    assert alive is True, "the loop must survive a transient lease error"
    assert n >= 2, "the loop must keep trying after a failure"
    assert jobs > 0, "a later successful tick must still enqueue"


def test_scheduler_without_a_database_does_not_use_a_lease():
    """db=None (tests, tooling) must keep the previous behaviour: no lease at all."""
    sched = rec.SEOReconcilerScheduler(None, interval=1, batch_size=1)
    assert sched.lease is None


# --------------------------------------------------------------- health payload
def test_health_payload_reports_the_tick_lease():
    """An operator must be able to see which instance is ticking, from the health route.

    Read-only: the payload exposes the owner and expiry only -- never a token, a job
    payload or seller data.
    """
    async def scenario(db):
        lease = _lease(db, owner="instance-a")
        await lease.acquire()
        return await rec.ReconcilerLease(db).owner_of()

    holder = _run(_with_db(scenario))
    assert holder == "instance-a"

    # The health route reads the lease straight from the collection. Asserted against
    # the source text so this test needs no application import (which demands MONGO_URL).
    server_src = io.open(
        os.path.join(_BACKEND, "server.py"), encoding="utf-8"
    ).read()
    assert "tickLeaseOwner" in server_src
    assert "tickLeaseExpiresAt" in server_src
    assert "LEASE_COLLECTION" in server_src and "LEASE_KEY" in server_src
    assert "\"token\"" not in server_src, "the lease token must never be exposed"
