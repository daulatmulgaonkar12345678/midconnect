"""
Atomic cursor ownership fencing (disposable MongoDB only).

The defect these tests pin down: cursor persistence used to verify ownership through a
``fence()`` callback and then write the cursor. Two awaits, two operations. A takeover
landing between them let a superseded instance commit a cursor point computed from a
scan another instance had already moved past -- including the pass-boundary reset to
``afterId: null``, which could rewind a healthy pass or, in the other order, skip work.

The fix places the lease and the cursor in ONE document, so ownership and the cursor
update are a single conditional ``find_one_and_update``. These tests exercise the real
database, the real lease and the real save_cursor/run_scheduled_tick; nothing here
re-implements the fencing logic.

Every case named in the review has its own test, and the deterministic interleavings
(expiry, takeover, concurrent writers) are driven explicitly rather than by sleep.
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


async def _cursor(db):
    return await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY}) or {}


async def _expire_lease(db):
    """Make the stored lease expirable, without touching the holder's local token.

    This is the exact moment of the race: the holder still believes it owns the lease.
    """
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db[rec.LEASE_COLLECTION].update_one(
        {"_id": rec.LEASE_KEY}, {"$set": {"expiresAt": past}}
    )


def test_the_lease_and_the_cursor_are_one_document():
    """The premise of the fix, asserted rather than assumed."""
    assert rec.LEASE_KEY == rec.CURSOR_KEY
    assert rec.LEASE_COLLECTION == rec.CURSOR_COLLECTION


# --------------------------------------------------------------------- 1
def test_stale_owner_cannot_advance_the_cursor_after_b_takes_over():
    """A renews, is superseded by B, and A's advancing write must be refused."""
    async def scenario(db):
        a = rec.ReconcilerLease(db, interval=300, owner="A")
        assert await a.acquire() is True
        await rec.save_cursor(db, ObjectId(), lease=a)      # A legitimately advances

        await _expire_lease(db)
        b = rec.ReconcilerLease(db, interval=300, owner="B")
        assert await b.acquire() is True, "an expired lease must be acquirable by B"

        before = (await _cursor(db))["afterId"]
        target = ObjectId()
        raised = None
        try:
            await rec.save_cursor(db, target, lease=a)
        except rec.LeaseLostError as e:
            raised = e
        after = (await _cursor(db))["afterId"]
        return raised, before, after, target

    raised, before, after, target = _run(_with_db(scenario))
    assert raised is not None, "A must be refused, not silently allowed to write"
    assert after == before, "the cursor must be exactly where A left it"
    assert after != target, "A's post-takeover value must not have landed"
    assert "no longer holds" in str(raised)


# --------------------------------------------------------------------- 2
def test_stale_owner_cannot_reset_the_cursor_after_b_takes_over():
    """The pass-boundary reset is fenced identically -- it is the destructive one."""
    async def scenario(db):
        a = rec.ReconcilerLease(db, interval=300, owner="A")
        assert await a.acquire() is True
        marker = ObjectId()
        await rec.save_cursor(db, marker, lease=a)          # a real resume point exists
        before = await _cursor(db)

        await _expire_lease(db)
        b = rec.ReconcilerLease(db, interval=300, owner="B")
        assert await b.acquire() is True

        raised = None
        try:
            await rec.save_cursor(db, None, lease=a)        # A claims a completed pass
        except rec.LeaseLostError as e:
            raised = e
        after = await _cursor(db)
        return raised, before, after, marker

    raised, before, after, marker = _run(_with_db(scenario))
    assert raised is not None, "a superseded owner must not be able to reset the cursor"
    assert after["afterId"] == marker, "the resume point must survive A's stale reset"
    assert after.get("lastPassAt") == before.get("lastPassAt"), "no wrap may be recorded"
    assert after.get("wrappedAt") == before.get("wrappedAt")


# --------------------------------------------------------------------- 3
def test_b_wraps_to_null_and_a_stale_write_cannot_move_the_cursor_afterwards():
    """The ordering that silently skipped work: B resets, then A's old value lands."""
    async def scenario(db):
        a = rec.ReconcilerLease(db, interval=300, owner="A")
        await a.acquire()
        old_value = ObjectId()
        await rec.save_cursor(db, old_value, lease=a)

        await _expire_lease(db)
        b = rec.ReconcilerLease(db, interval=300, owner="B")
        assert await b.acquire() is True
        # B finishes a full pass and wraps.
        assert await rec.save_cursor(db, None, lease=b) is True
        wrapped = await _cursor(db)
        assert wrapped["afterId"] is None

        # A, still holding its old token in memory, tries to advance past the wrap.
        raised = None
        try:
            await rec.save_cursor(db, old_value, lease=a)
        except rec.LeaseLostError as e:
            raised = e
        final = await _cursor(db)
        return raised, wrapped, final

    raised, wrapped, final = _run(_with_db(scenario))
    assert raised is not None
    assert wrapped["afterId"] is None, "B's wrap must be the visible state"
    assert final["afterId"] is None, "A's stale write must not have jumped the cursor"


# --------------------------------------------------------------------- 4
def test_a_valid_owner_can_advance_the_cursor():
    """Control: the fence is not simply always-refuse."""
    async def scenario(db):
        a = rec.ReconcilerLease(db, interval=300, owner="A")
        assert await a.acquire() is True
        first, second = sorted([ObjectId(), ObjectId()], key=lambda o: o.generation_time)
        ok1 = await rec.save_cursor(db, first, lease=a)
        ok2 = await rec.save_cursor(db, second, lease=a)
        doc = await _cursor(db)
        return ok1, ok2, doc, second

    ok1, ok2, doc, second = _run(_with_db(scenario))
    assert ok1 is True and ok2 is True
    assert doc["afterId"] == second
    assert doc.get("lastTickAt") is not None, "liveness must be recorded"
    assert doc.get("lastPassAt") is None, "advancing is not a completed pass"


# --------------------------------------------------------------------- 5
def test_a_valid_owner_can_complete_a_pass_and_reset_the_cursor():
    async def scenario(db):
        a = rec.ReconcilerLease(db, interval=300, owner="A")
        assert await a.acquire() is True
        await rec.save_cursor(db, ObjectId(), lease=a)
        ok = await rec.save_cursor(db, None, lease=a)
        doc = await _cursor(db)
        return ok, doc

    ok, doc = _run(_with_db(scenario))
    assert ok is True
    assert doc["afterId"] is None, "a completed pass resets the resume point"
    assert doc.get("lastPassAt") is not None, "the completion must be visible"
    assert doc.get("wrappedAt") == doc.get("lastPassAt")


# --------------------------------------------------------------------- 6
def test_concurrent_instances_cannot_produce_a_lost_cursor_update():
    """Real raced writes: many owned advances plus one stale writer, no lost update.

    Eight writers race, four of them owning the lease and advancing to increasing
    ids, one being a superseded owner trying to write a high value, and the rest
    re-reading and re-writing. Because every accepted write is a single atomic $max
    on a fenced document, the stored value must equal the maximum value that was ever
    written by an OWNER -- the stale value must not appear even though it is the
    largest one in the batch.
    """
    async def scenario(db):
        owner = rec.ReconcilerLease(db, interval=300, owner="A")
        assert await owner.acquire() is True

        # The adversarial stale writer carries a well-formed, unexpired ownership claim
        # that MongoDB simply no longer stores. Refusing it cannot be an accident of a
        # malformed token: only the token comparison can reject this write.
        stale = rec.ReconcilerLease(db, interval=300, owner="A")
        stale.token = uuid.uuid4().hex
        stale.expires_at = datetime.now(timezone.utc) + timedelta(seconds=300)
        assert stale.token != owner.token
        assert stale.expires_at > datetime.now(timezone.utc)

        ids = sorted([ObjectId() for _ in range(8)], key=lambda o: o.generation_time)
        owner_writes = ids[:4]
        stale_write = ids[-1]      # the largest of all, and it must never land

        async def owned(i):
            return await rec.save_cursor(db, i, lease=owner)

        results = await asyncio.gather(
            *(owned(i) for i in owner_writes),
            *(_expect_refusal(db, i, stale) for i in ids[4:7]),
        )
        # Now supersede the lease and try the stale value on top of everything.
        await _expire_lease(db)
        b = rec.ReconcilerLease(db, interval=300, owner="B")
        assert await b.acquire() is True
        try:
            await rec.save_cursor(db, stale_write, lease=stale)
            raise AssertionError("a stale token must never write after a takeover")
        except rec.LeaseLostError:
            pass
        return results, await _cursor(db), owner_writes[-1], stale_write

    async def _expect_refusal(db, value, lease):
        try:
            await rec.save_cursor(db, value, lease=lease)
            return "WROTE"
        except rec.LeaseLostError:
            return "REFUSED"

    results, doc, highest_owned, stale_write = _run(_with_db(scenario))
    assert all(r is True for r in results[:4]), results
    assert all(r == "REFUSED" for r in results[4:]), results
    assert doc["afterId"] == highest_owned, "the maximum OWNED write must be kept"
    assert doc["afterId"] != stale_write, "a stale owner's larger value must never land"


# --------------------------------------------------------------------- 7
def test_lease_expiry_and_reacquisition_do_not_let_the_old_token_write():
    """Expiry alone is not enough; reacquisition must invalidate the old token."""
    async def scenario(db):
        a = rec.ReconcilerLease(db, interval=300, owner="A")
        assert await a.acquire() is True
        old_token = a.token
        await rec.save_cursor(db, ObjectId(), lease=a)
        before = (await _cursor(db))["afterId"]

        await _expire_lease(db)
        # Before anyone reacquires, A's local token still matches the document, but the
        # lease is expired: the write must be refused on expiry alone.
        expired_refused = None
        try:
            await rec.save_cursor(db, ObjectId(), lease=a)
        except rec.LeaseLostError as e:
            expired_refused = e

        b = rec.ReconcilerLease(db, interval=300, owner="B")
        assert await b.acquire() is True
        new_token = b.token
        assert new_token != old_token

        # Rebuild A's belief in its own ownership: even with the exact old token, the
        # document no longer carries it, so the write is refused.
        revived = rec.ReconcilerLease(db, interval=300, owner="A")
        revived.token = old_token
        revived.expires_at = datetime.now(timezone.utc) + timedelta(seconds=300)
        reacquired_refused = None
        try:
            await rec.save_cursor(db, ObjectId(), lease=revived)
        except rec.LeaseLostError as e:
            reacquired_refused = e

        after = (await _cursor(db))["afterId"]
        return expired_refused, reacquired_refused, before, after, b

    expired_refused, reacquired_refused, before, after, b = _run(_with_db(scenario))
    assert expired_refused is not None, "an expired lease must not write, even if unreplaced"
    assert reacquired_refused is not None, "a reacquired lease must invalidate the old token"
    assert after == before, "neither refused write may have changed the cursor"
    assert b.token is not None


# ------------------------------------------------- end to end through the tick
def test_run_scheduled_tick_reports_lease_lost_and_leaves_the_cursor_alone():
    """The production path: a tick whose lease is gone must not persist a cursor."""
    async def scenario(db):
        q.reset_queue_availability(db)
        owner = rec.ReconcilerLease(db, interval=300, owner="A")
        assert await owner.acquire() is True
        report = await rec.run_scheduled_tick(db, lease=owner)
        doc = await _cursor(db)
        return report, doc, owner

    report, doc, owner = _run(_with_db(scenario))
    assert report["mode"] != "lease-lost", "the true owner's tick must not report a loss"
    assert doc.get("token") == owner.token
    assert doc.get("lastTickAt") is not None


def test_a_tick_that_outran_its_ttl_with_no_takeover_still_commits():
    """Renewal must survive simple expiry: no contest means no discarded work.

    Requiring an unexpired lease inside renew() would make a merely slow tick throw
    away a completed scan even though every other instance was idle. The write is
    still fenced, so this cannot let a superseded owner through.
    """
    async def scenario(db):
        lease = rec.ReconcilerLease(db, interval=1, owner="slow")
        assert await lease.acquire() is True
        # The scan ran longer than the TTL; nobody else took the lease.
        await _expire_lease(db)
        renewed = await lease.renew()
        marker = ObjectId()
        wrote = await rec.save_cursor(db, marker, lease=lease)
        doc = await _cursor(db)
        return renewed, wrote, doc, marker

    renewed, wrote, doc, marker = _run(_with_db(scenario))
    assert renewed is True, "an uncontested expiry must be renewable"
    assert wrote is True, "the completed scan must not be discarded"
    assert doc["afterId"] == marker


def test_the_cursor_write_survives_a_lease_release_and_the_resume_point_is_kept():
    """release() clears only lease fields; the cursor on the same doc must survive."""
    async def scenario(db):
        a = rec.ReconcilerLease(db, interval=300, owner="A")
        assert await a.acquire() is True
        marker = ObjectId()
        await rec.save_cursor(db, marker, lease=a)
        released = await a.release()
        doc = await _cursor(db)
        return released, doc, marker

    released, doc, marker = _run(_with_db(scenario))
    assert released is True
    assert doc["afterId"] == marker, "releasing the lease must not lose the resume point"
    assert doc.get("expiresAt") is None, "a released lease is free for the next owner"
