"""
Cursor fencing on BOTH write paths (disposable MongoDB only).

Requirement B asks specifically whether an expired or replaced owner can write an
ADVANCING cursor and a PASS-BOUNDARY RESET. Both go through save_cursor, so both hit
the same fence. Proven here for each path separately, plus the acquire/renew/release
fencing that backs it.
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
from services import seo_refresh_reconciler as rec  # noqa: E402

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
        return await fn(db)
    finally:
        try:
            await client.drop_database(iso)
        finally:
            client.close()


async def _supersede(db, loser, winner_owner="B"):
    """Expire the stored lease and let a new owner take it.

    Returns the winner's lease. The loser's local token is left intact, so it still
    believes it holds the lease -- exactly the stale-owner situation.
    """
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db[rec.LEASE_COLLECTION].update_one(
        {"_id": rec.LEASE_KEY}, {"$set": {"expiresAt": past}}
    )
    winner = rec.ReconcilerLease(db, interval=300, owner=winner_owner)
    assert await winner.acquire() is True
    return winner


def test_expired_owner_cannot_write_an_advancing_cursor():
    async def scenario(db):
        loser = rec.ReconcilerLease(db, interval=1, owner="A")
        await loser.acquire()
        await _supersede(db, loser)
        raised = None
        try:
            await rec.save_cursor(db, ObjectId(), lease=loser)
        except rec.LeaseLostError as e:
            raised = e
        doc = await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY}) or {}
        return raised, doc

    raised, doc = _run(_with_db(scenario))
    assert raised is not None
    assert doc.get("afterId") is None, "no advancing write may land"


def test_expired_owner_cannot_write_a_pass_boundary_reset():
    """The wrap is the one unconditional $set; it must still be fenced."""
    async def scenario(db):
        loser = rec.ReconcilerLease(db, interval=1, owner="A")
        await loser.acquire()
        # Store a cursor first, so a reset would visibly destroy it.
        await rec.save_cursor(db, None)
        before = await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY})
        await _supersede(db, loser)
        raised = None
        try:
            await rec.save_cursor(db, None, lease=loser)
        except rec.LeaseLostError as e:
            raised = e
        after = await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY})
        return raised, before, after

    raised, before, after = _run(_with_db(scenario))
    assert raised is not None, "a stale owner must not be able to reset the cursor"
    assert after.get("lastPassAt") == before.get("lastPassAt"), "no wrap may be recorded"


def test_the_true_owner_can_write_both_paths():
    """Control: the fence is not simply always-fail."""
    async def scenario(db):
        owner = rec.ReconcilerLease(db, interval=300, owner="A")
        await owner.acquire()
        adv = await rec.save_cursor(db, ObjectId(), lease=owner)
        mid = (await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY}))["afterId"]
        wrap = await rec.save_cursor(db, None, lease=owner)
        end = await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY})
        return adv, mid, wrap, end

    adv, mid, wrap, end = _run(_with_db(scenario))
    assert adv is True and mid is not None
    assert wrap is True and end["afterId"] is None
    assert end.get("lastPassAt") is not None


def test_renew_after_takeover_clears_local_ownership():
    async def scenario(db):
        loser = rec.ReconcilerLease(db, interval=1, owner="A")
        await loser.acquire()
        await _supersede(db, loser)
        renewed = await loser.renew()
        return renewed, loser.held

    renewed, held = _run(_with_db(scenario))
    assert renewed is False
    assert held is False, "a failed renew must clear local ownership"


def test_release_after_takeover_does_not_free_the_new_owner():
    async def scenario(db):
        loser = rec.ReconcilerLease(db, interval=1, owner="A")
        await loser.acquire()
        winner = await _supersede(db, loser)
        released = await loser.release()
        return released, await winner.owner_of()

    released, holder = _run(_with_db(scenario))
    assert released is False, "a stale owner must not release another's lease"
    assert holder == "B"


def test_acquire_is_atomic_under_concurrency():
    """Only one contender may win, whatever the interleaving."""
    async def scenario(db):
        leases = [rec.ReconcilerLease(db, interval=300, owner="i%d" % i) for i in range(10)]
        results = await asyncio.gather(*(l.acquire() for l in leases))
        return results

    results = _run(_with_db(scenario))
    assert sum(1 for r in results if r) == 1, results


def test_a_lease_that_is_not_held_cannot_write_and_a_database_error_is_not_permission():
    """No lease, or a failing database, must never be read as permission to write.

    Both cursor paths are covered: with no lease token there is no ownership claim to
    verify, so the write is refused before it reaches MongoDB; and if the fenced
    update itself raises (connection dropped, primary stepped down) the exception
    propagates instead of being swallowed into a successful write.
    """
    async def scenario(db):
        not_held = rec.ReconcilerLease(db, interval=300, owner="A")   # never acquired
        raised = None
        try:
            await rec.save_cursor(db, ObjectId(), lease=not_held)
        except rec.LeaseLostError as e:
            raised = e
        advance_doc = await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY}) or {}

        # A reset by the same unheld lease must be refused too.
        reset_raised = None
        try:
            await rec.save_cursor(db, None, lease=not_held)
        except rec.LeaseLostError as e:
            reset_raised = e

        # Now a genuinely held lease, but the update itself fails.
        owner = rec.ReconcilerLease(db, interval=300, owner="A")
        await owner.acquire()
        before = await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY})

        class _BrokenCollection:
            def __getattr__(self, name):
                async def _boom(*a, **k):
                    raise RuntimeError("cannot confirm ownership")
                return _boom

        class _BrokenDb:
            def __getitem__(self, name):
                return _BrokenCollection()

        db_error = None
        try:
            await rec.save_cursor(_BrokenDb(), ObjectId(), lease=owner)
        except RuntimeError as e:
            db_error = e
        after = await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY})
        return raised, advance_doc, reset_raised, db_error, before, after

    raised, advance_doc, reset_raised, db_error, before, after = _run(_with_db(scenario))
    assert raised is not None, "an unheld lease must not be allowed to advance the cursor"
    assert advance_doc.get("afterId") is None
    assert reset_raised is not None, "an unheld lease must not be allowed to reset the cursor"
    assert db_error is not None, "a failing database call must not be read as success"
    assert after.get("afterId") == before.get("afterId"), "a failed write must change nothing"
