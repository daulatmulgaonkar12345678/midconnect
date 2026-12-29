"""Reconciler health timestamps (disposable MongoDB only).

Pins the two distinct signals an operator needs:

* ``lastTickAt`` -- written by EVERY successful tick (liveness).
* ``lastPassAt`` -- written ONLY when the cursor wraps, i.e. a full sweep of the
  catalogue finished (completeness).

Before this correction ``lastPassAt`` was fed from ``wrappedAt``, which only a wrap
ever wrote, so an operator saw "last full pass: never" indefinitely on a healthy
scheduler. These tests drive the real ``save_cursor`` / ``load_cursor`` and the real
``seo_reconciler_runtime_status()`` health payload.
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
from services import seo_refresh_reconciler as rec  # noqa: E402

from bson import ObjectId

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

# `server` builds its Motor client at import time from these two names, and an earlier
# test module in the same session may already have imported it. They must be set at
# collection time, not inside a fixture, or the import sees a missing MONGO_URL and the
# module-level router factories fail on `db = None`.
if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)
    os.environ["MONGO_URL"] = URL
    os.environ["DB_NAME"] = DB_NAME


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def srv():
    """The application module, bound to a disposable database."""
    import server  # noqa: E402

    # Another module may have run the app's shutdown event, which sets db = None.
    if server.db is None:
        from motor.motor_asyncio import AsyncIOMotorClient

        server._health_test_client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        server.db = server._health_test_client[DB_NAME]

    yield server

    client = getattr(server, "_health_test_client", None)
    if client is not None:
        client.close()
        server._health_test_client = None


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
    db = client[iso]
    try:
        return await fn(db)
    finally:
        try:
            await client.drop_database(iso)
        finally:
            client.close()


async def _doc(db):
    return await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY}) or {}


# --------------------------------------------------------------- production code
def test_advance_tick_records_lastTickAt_and_not_lastPassAt():
    """A normal advance tick is liveness only: it must NOT claim a completed pass."""

    async def scenario(db):
        await rec.save_cursor(db, ObjectId())
        doc = await _doc(db)
        assert isinstance(doc.get("lastTickAt"), datetime)
        assert "lastPassAt" not in doc, "an advance tick must not fake a completed pass"
        return doc

    doc = _run(_with_db(scenario))
    assert doc["lastTickAt"].tzinfo is not None


def test_wrap_records_both_timestamps():
    """The wrap is the one write that both ticks and completes a pass."""

    async def scenario(db):
        await rec.save_cursor(db, ObjectId())
        await rec.save_cursor(db, None)
        return await _doc(db)

    doc = _run(_with_db(scenario))
    assert isinstance(doc.get("lastTickAt"), datetime)
    assert isinstance(doc.get("lastPassAt"), datetime)
    assert doc.get("afterId") is None
    assert isinstance(doc.get("wrappedAt"), datetime)
    # same instant: the wrap is one event seen through two field names
    assert doc["lastPassAt"] == doc["wrappedAt"]


def test_lastPassAt_is_preserved_across_advancing_ticks():
    """Completeness must not be erased by the ticks that follow it."""

    async def scenario(db):
        await rec.save_cursor(db, None)          # a pass completed
        passed = (await _doc(db))["lastPassAt"]
        await asyncio.sleep(0.01)
        await rec.save_cursor(db, ObjectId())    # ticks advance afterwards
        doc = await _doc(db)
        return passed, doc

    passed, doc = _run(_with_db(scenario))
    assert doc["lastPassAt"] == passed
    assert doc["lastTickAt"] > passed, "the later tick must move lastTickAt forward"


def test_lastTickAt_advances_on_every_successful_tick():
    async def scenario(db):
        await rec.save_cursor(db, ObjectId())
        first = (await _doc(db))["lastTickAt"]
        await asyncio.sleep(0.01)
        await rec.save_cursor(db, ObjectId())
        second = (await _doc(db))["lastTickAt"]
        return first, second

    first, second = _run(_with_db(scenario))
    assert second > first


def test_health_reports_tick_and_pass_separately(srv):
    """The admin payload must expose both, and not conflate them."""

    async def scenario(db):
        srv.db = db
        # no cursor at all
        empty = await srv.seo_reconciler_runtime_status()
        # one advancing tick
        await rec.save_cursor(db, ObjectId())
        ticking = await srv.seo_reconciler_runtime_status()
        # a wrap
        await rec.save_cursor(db, None)
        wrapped = await srv.seo_reconciler_runtime_status()
        return empty, ticking, wrapped

    empty, ticking, wrapped = _run(_with_db(scenario))
    assert empty["lastTickAt"] is None and empty["lastPassAt"] is None
    assert ticking["lastTickAt"] is not None
    assert ticking["lastPassAt"] is None, "ticking is not a completed pass"
    assert ticking["cursorPresent"] is True
    assert wrapped["lastPassAt"] is not None
    assert wrapped["lastPassAt"] <= wrapped["lastTickAt"]


def test_health_reads_legacy_documents_written_before_lastPassAt(srv):
    """A document with only ``wrappedAt`` still reports a pass time."""

    async def scenario(db):
        srv.db = db
        legacy = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        await db[rec.CURSOR_COLLECTION].update_one(
            {"_id": rec.CURSOR_KEY},
            {"$set": {"afterId": None, "wrappedAt": legacy}},
            upsert=True,
        )
        return await srv.seo_reconciler_runtime_status()

    status = _run(_with_db(scenario))
    assert status["lastPassAt"] == "2026-01-02T03:04:05+00:00"


def test_legacy_lastPassAt_none_falls_back_to_wrappedAt(srv):
    """A document holding ``lastPassAt: None`` must still report the older value.

    ``doc.get("lastPassAt", default)`` returns None here because the key EXISTS, so the
    health payload would claim "no pass ever completed" for a document that recorded
    one in ``wrappedAt``. The fallback must be ``or``, not a default argument.
    """

    async def scenario(db):
        srv.db = db
        legacy = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
        await db[rec.CURSOR_COLLECTION].update_one(
            {"_id": rec.CURSOR_KEY},
            {"$set": {"afterId": None, "lastPassAt": None, "wrappedAt": legacy}},
            upsert=True,
        )
        return await srv.seo_reconciler_runtime_status()

    status = _run(_with_db(scenario))
    assert status["lastPassAt"] == "2026-03-04T05:06:07+00:00"
    assert status["lastTickAt"] is None


def test_timestamps_are_timezone_aware_utc():
    async def scenario(db):
        await rec.save_cursor(db, None)
        return await _doc(db)

    doc = _run(_with_db(scenario))
    for field in ("lastTickAt", "lastPassAt", "updatedAt"):
        assert doc[field].tzinfo is not None, f"{field} must be tz-aware, not naive"
        assert doc[field].utcoffset().total_seconds() == 0


# ---------------------------------------------------------------------------
# Tick-lease liveness under the PRODUCTION client configuration
#
# The application creates its Motor client WITHOUT ``tz_aware`` (server.py), so a
# datetime read back from MongoDB is NAIVE UTC while ``datetime.now(timezone.utc)``
# is AWARE. Every helper in this module above uses ``tz_aware=True``, so none of
# them could observe that mismatch.
#
# The admin health payload compared the stored ``expiresAt`` with an aware ``now``
# directly. Under the production client that raises ``TypeError``, which the
# surrounding ``except`` turns into ``tickLeaseError`` -- so a perfectly healthy
# scheduler was reported as "no instance is ticking". These tests use a real
# ``tz_aware=False`` client, which is what makes them non-vacuous: they fail
# against the pre-fix comparison and pass against the normalised one.
# ---------------------------------------------------------------------------
async def _with_naive_db(fn):
    """Run against a client configured exactly like the application's own."""
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=False)
    db = client[iso]
    try:
        return await fn(db)
    finally:
        try:
            await client.drop_database(iso)
        finally:
            client.close()


def test_health_reports_the_tick_lease_owner_with_a_naive_client(srv):
    """A live lease must be reported as held under the production client config.

    Regression: the payload reported ``tickLeaseOwner: None`` plus
    ``tickLeaseError: TypeError`` for a healthy lease, because the stored naive
    ``expiresAt`` was compared with an aware ``now``.
    """

    async def scenario(db):
        srv.db = db
        now = datetime.now(timezone.utc)
        await db[rec.LEASE_COLLECTION].update_one(
            {"_id": rec.LEASE_KEY},
            {"$set": {
                "owner": "instance-a",
                "token": "instance-a-token",
                "acquiredAt": now,
                "expiresAt": now + timedelta(seconds=300),
            }},
            upsert=True,
        )
        status = await srv.seo_reconciler_runtime_status()
        stored = await db[rec.LEASE_COLLECTION].find_one({"_id": rec.LEASE_KEY})
        return status, stored

    status, stored = _run(_with_naive_db(scenario))
    # The precondition: the client really does hand back a naive datetime here.
    assert stored["expiresAt"].tzinfo is None, "tz_aware=False client must yield a naive value"
    assert "tickLeaseError" not in status, status.get("tickLeaseError")
    assert status["tickLeaseOwner"] == "instance-a"
    assert status["tickLeaseExpiresAt"] is not None


def test_health_reports_no_owner_for_an_expired_lease_with_a_naive_client(srv):
    """Expiry semantics are unchanged by the normalisation: expired still means free."""

    async def scenario(db):
        srv.db = db
        now = datetime.now(timezone.utc)
        await db[rec.LEASE_COLLECTION].update_one(
            {"_id": rec.LEASE_KEY},
            {"$set": {
                "owner": "instance-a",
                "token": "instance-a-token",
                "expiresAt": now - timedelta(seconds=300),
            }},
            upsert=True,
        )
        return await srv.seo_reconciler_runtime_status()

    status = _run(_with_naive_db(scenario))
    assert "tickLeaseError" not in status
    assert status["tickLeaseOwner"] is None
    assert status["tickLeaseExpiresAt"] is not None, "the raw value is still reported"


def test_health_tolerates_unusable_lease_expiry_values(srv):
    """Missing/null/corrupt ``expiresAt`` must mean "nobody holds it", never an error."""

    async def scenario(db):
        srv.db = db
        await db[rec.LEASE_COLLECTION].update_one(
            {"_id": rec.LEASE_KEY}, {"$set": {"owner": "instance-a"}}, upsert=True,
        )
        out = [await srv.seo_reconciler_runtime_status()]
        for value in (None, "garbage", 5):
            await db[rec.LEASE_COLLECTION].update_one(
                {"_id": rec.LEASE_KEY}, {"$set": {"expiresAt": value}},
            )
            out.append(await srv.seo_reconciler_runtime_status())
        return out

    for status in _run(_with_naive_db(scenario)):
        assert "tickLeaseError" not in status, f"unexpected error: {status.get('tickLeaseError')}"
        assert status["tickLeaseOwner"] is None


def test_owner_of_reads_the_lease_with_a_naive_client():
    """``owner_of`` is documented "never raises" and must survive the naive client.

    Regression: the aware comparison raised ``TypeError`` out of the method, violating
    its own contract, and its value would be lost to any production caller.
    """

    async def scenario(db):
        now = datetime.now(timezone.utc)
        coll = db[rec.LEASE_COLLECTION]
        await coll.update_one(
            {"_id": rec.LEASE_KEY},
            {"$set": {"owner": "instance-a", "expiresAt": now + timedelta(seconds=300)}},
            upsert=True,
        )
        live = await rec.ReconcilerLease(db).owner_of()
        await coll.update_one(
            {"_id": rec.LEASE_KEY}, {"$set": {"expiresAt": now - timedelta(seconds=300)}},
        )
        expired = await rec.ReconcilerLease(db).owner_of()
        out = [live, expired]
        for value in (None, "garbage", 5):
            await coll.update_one({"_id": rec.LEASE_KEY}, {"$set": {"expiresAt": value}})
            out.append(await rec.ReconcilerLease(db).owner_of())
        return out

    live, expired, *unusable = _run(_with_naive_db(scenario))
    assert live == "instance-a"
    assert expired is None
    assert unusable == [None, None, None]
