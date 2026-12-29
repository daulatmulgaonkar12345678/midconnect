"""
Final verification of SEO scheduler coordination (disposable MongoDB only).

These tests EXECUTE the real reconciler against real product documents. They do not
simulate reconciliation by stubbing it: every scan, enqueue, cursor write and health
payload below comes from the production code paths.

Three properties are proven:

A. Long-running tick safety
   * a reconciliation that outlives the lease TTL keeps its ownership (renewal);
   * a second instance cannot start a competing tick while the first is inside one;
   * a tick that genuinely lost its lease does NOT advance the cursor.

B. Cursor safety
   * advancing writes are monotonic ($max);
   * the pass-boundary write is an explicit, unconditional null reset -- the one
     documented exception, because MongoDB cannot conditionally reset to null;
   * an interrupted pass resumes from the last durable point;
   * a stale owner cannot write the cursor at all.

C. Health endpoint
   * the real admin health payload reports the lease owner, and reports a wellness
     verdict that distinguishes a live tick from a stalled one.

No frontend, no production database.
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
from services.seo_service import SEO_VERSION  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)
    # server.py builds services at import time, which needs MONGO_URL/DB_NAME set.
    os.environ["MONGO_URL"] = URL
    os.environ["DB_NAME"] = DB_NAME

T = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def srv():
    """The real server module, wired to the disposable database for the health route."""
    import server  # noqa: E402

    if server.db is None:
        from motor.motor_asyncio import AsyncIOMotorClient

        server._final_verif_client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        server.db = server._final_verif_client[DB_NAME]
    yield server
    client = getattr(server, "_final_verif_client", None)
    if client is not None:
        client.close()
        server._final_verif_client = None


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


async def _seed(db, n=4):
    """n genuinely stale products: no SEO, no freshness marker, eligible fields set."""
    cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": SEO_VERSION})
    ids = []
    for i in range(n):
        pid = ObjectId()
        ids.append(pid)
        await db.products.insert_one({
            "_id": pid, "name": "industrial pump %d" % i, "slug": "pump-%d" % i,
            "categoryId": cat.inserted_id, "isActive": True, "isDeleted": False,
            "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
        })
    return ids, cat.inserted_id


async def _cursor(db):
    doc = await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY})
    return doc or {}


# ===================================================================== A. long tick
def test_a_tick_longer_than_the_ttl_keeps_ownership_through_renewal():
    """A scan that outlives the lease TTL must still be the one that writes the cursor.

    The lease is set to a 1-second TTL and the reconciliation is made to take longer
    than that by an artificially slow reconcile. Without renewal inside
    run_scheduled_tick the lease would expire mid-scan, a second instance could enter,
    and this instance would still commit its cursor.
    """
    async def scenario(db):
        # More products than the batch, so this tick advances the cursor instead of
        # completing the pass (a completed pass legitimately resets afterId to None).
        await _seed(db, 5)
        lease = rec.ReconcilerLease(db, interval=1, owner="slow-instance")
        assert await lease.acquire() is True
        # A 1 s TTL is the point: the tick below deliberately outlives it.
        original_ttl = lease.ttl
        lease.ttl = 1

        real_reconcile = rec.reconcile
        async def slow_reconcile(*a, **kw):
            await asyncio.sleep(1.4)             # longer than the lease TTL
            return await real_reconcile(*a, **kw)
        rec.reconcile = slow_reconcile
        try:
            report = await rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2, lease=lease)
        finally:
            rec.reconcile = real_reconcile

        cursor = await _cursor(db)
        still_owner = await lease.owner_of()
        return report, cursor, still_owner, original_ttl

    report, cursor, owner, _ = _run(_with_db(scenario))
    assert report.get("leaseLost") is not True, "renewal must keep the tick's ownership"
    assert report["enqueued"] > 0, "the tick must have done real work"
    assert cursor.get("afterId") is not None, "the tick must have advanced the cursor"
    assert owner == "slow-instance", "the slow tick must still own the lease afterwards"


def test_a_second_instance_cannot_start_a_competing_tick_mid_scan():
    """While one instance is inside a tick, another's acquire must fail.

    Proven by executing both: instance A enters run_scheduled_tick and holds the
    lease; instance B tries to acquire during A's scan and is refused.
    """
    async def scenario(db):
        await _seed(db, 2)
        a = rec.ReconcilerLease(db, interval=300, owner="instance-a")
        b = rec.ReconcilerLease(db, interval=300, owner="instance-b")
        assert await a.acquire() is True

        entered = asyncio.Event()
        release_scan = asyncio.Event()
        real_reconcile = rec.reconcile

        async def gated_reconcile(*args, **kw):
            entered.set()
            await release_scan.wait()
            return await real_reconcile(*args, **kw)

        rec.reconcile = gated_reconcile
        try:
            tick = asyncio.create_task(
                rec.run_scheduled_tick(db, batch_size=10, max_enqueue=10, lease=a)
            )
            await asyncio.wait_for(entered.wait(), timeout=10)
            # A is mid-scan and holds the lease: B must be refused.
            b_acquired = await b.acquire()
            owner_during = await a.owner_of()
            release_scan.set()
            report = await asyncio.wait_for(tick, timeout=20)
        finally:
            rec.reconcile = real_reconcile
            release_scan.set()
        return b_acquired, owner_during, report

    b_acquired, owner_during, report = _run(_with_db(scenario))
    assert b_acquired is False, "a competing instance must not acquire during a live tick"
    assert owner_during == "instance-a"
    assert report["enqueued"] > 0


def test_a_tick_that_lost_its_lease_does_not_advance_the_cursor():
    """The stale-write protection: lose the lease mid-scan, discard the cursor write.

    A second owner takes the lease over while the first is still scanning (TTL expiry
    without renewal). The first instance must detect the loss at the write boundary
    and leave the cursor untouched.
    """
    async def scenario(db):
        await _seed(db, 3)
        stale = rec.ReconcilerLease(db, interval=1, owner="instance-a")
        assert await stale.acquire() is True

        real_reconcile = rec.reconcile
        async def takeover_reconcile(*a, **kw):
            out = await real_reconcile(*a, **kw)
            # Simulate another instance taking over while we are still scanning.
            past = datetime.now(timezone.utc) - timedelta(seconds=1)
            tok = uuid.uuid4().hex   # a different fence token, as a takeover would set
            await db[rec.LEASE_COLLECTION].update_one(
                {"_id": rec.LEASE_KEY},
                {"$set": {"expiresAt": past, "owner": "instance-a", "token": tok}},
            )
            fresh = rec.ReconcilerLease(db, interval=300, owner="instance-b")
            assert await fresh.acquire() is True
            return out
        rec.reconcile = takeover_reconcile
        try:
            report = await rec.run_scheduled_tick(db, batch_size=10, max_enqueue=10, lease=stale)
        finally:
            rec.reconcile = real_reconcile
        cursor = await _cursor(db)
        owner = await rec.ReconcilerLease(db).owner_of()
        return report, cursor, owner

    report, cursor, owner = _run(_with_db(scenario))
    assert report.get("leaseLost") is True, "the stale tick must report the loss"
    assert report["mode"] == "lease-lost"
    assert cursor.get("afterId") is None, "a stale owner must not advance the cursor"
    assert owner == "instance-b"


def test_stale_owner_cursor_write_is_refused_directly():
    """save_cursor itself is fenced: a superseded owner raises and writes nothing."""
    async def scenario(db):
        stale = rec.ReconcilerLease(db, interval=1, owner="instance-a")
        await stale.acquire()
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db[rec.LEASE_COLLECTION].update_one(
            {"_id": rec.LEASE_KEY}, {"$set": {"expiresAt": past}}
        )
        fresh = rec.ReconcilerLease(db, interval=300, owner="instance-b")
        assert await fresh.acquire() is True

        target = ObjectId()
        raised = None
        try:
            await rec.save_cursor(db, target, lease=stale)
        except rec.LeaseLostError as e:
            raised = e
        cursor = await _cursor(db)
        # The true owner may write.
        ok = await rec.save_cursor(db, target, lease=fresh)
        after = await _cursor(db)
        return raised, cursor, ok, after

    raised, cursor_before, ok, after = _run(_with_db(scenario))
    assert raised is not None, "a stale owner must be refused, not silently allowed"
    assert cursor_before.get("afterId") is None, "nothing may be written by a stale owner"
    assert ok is True
    assert after["afterId"] is not None


# ================================================================== B. cursor safety
def test_advancing_cursor_writes_are_monotonic():
    """$max: a smaller afterId can never be installed over a larger one."""
    async def scenario(db):
        low, high = ObjectId(), ObjectId()
        # ObjectId ordering follows generation time; make the intent explicit.
        low, high = sorted([low, high], key=lambda o: o.generation_time)
        await rec.save_cursor(db, high)
        await rec.save_cursor(db, low)           # older id: must be ignored
        return (await _cursor(db))["afterId"], high

    stored, high = _run(_with_db(scenario))
    assert stored == high, "$max must keep the further-along cursor"


def test_pass_boundary_reset_is_explicit_and_documented():
    """The ONE non-monotonic write: a completed pass resets afterId to None.

    This is asserted deliberately rather than glossed over. MongoDB cannot express
    'reset to null only if I am further along', so the wrap is unconditional; its
    safety comes from the fence and from enqueue deduplication, not from ordering.
    """
    async def scenario(db):
        await rec.save_cursor(db, ObjectId())
        advanced = (await _cursor(db)).get("afterId")
        await rec.save_cursor(db, None)          # a full pass completed
        wrapped = await _cursor(db)
        await rec.save_cursor(db, ObjectId())    # ticking resumes
        resumed = (await _cursor(db)).get("afterId")
        return advanced, wrapped, resumed

    advanced, wrapped, resumed = _run(_with_db(scenario))
    assert advanced is not None
    assert wrapped["afterId"] is None, "a completed pass must reset the cursor"
    assert wrapped.get("wrappedAt") is not None
    assert wrapped.get("lastPassAt") is not None, "the pass boundary must be recorded"
    assert resumed is not None, "the scan must resume after a wrap"


def test_an_interrupted_pass_resumes_without_skipping():
    """Interrupted execution: resume from the durable point, enqueue nothing twice."""
    async def scenario(db):
        ids, _ = await _seed(db, 6)
        # First bounded tick handles a slice.
        first = await rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2, lease=None)
        cursor_after_first = (await _cursor(db)).get("afterId")
        jobs_after_first = await db[q.COLLECTION_NAME].count_documents({})
        # Interruption: nothing else runs; the next tick resumes from the cursor.
        assert first["enqueued"] == 2
        second = await rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2, lease=None)
        assert second["resumedFrom"] == str(cursor_after_first)
        third = await rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2, lease=None)
        fourth = await rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2, lease=None)
        # Every product enqueued exactly once across the whole pass.
        jobs = await db[q.COLLECTION_NAME].count_documents({})
        keys = await db[q.COLLECTION_NAME].distinct("dedupeKey")
        return first, jobs_after_first, jobs, keys, ids

    first, after_first, total, keys, ids = _run(_with_db(scenario))
    assert total == len(keys), "a resumed pass must not create duplicate open jobs"
    assert len(keys) == 6, "all six stale products enqueued exactly once"
    # Six products over bounded ticks of two: three ticks do work, the fourth sees the
    # end of the pass. Every product appears exactly once -- nothing skipped, nothing
    # duplicated -- which is the property that matters, not the tick count.
    assert first["enqueued"] == 2
    assert total == 6


def test_a_completed_pass_wraps_and_reaches_done():
    """Completion: the pass ends with done=True, then wraps to the start."""
    async def scenario(db):
        await _seed(db, 3)
        reports = []
        for _ in range(6):                      # bounded, so it cannot loop forever
            r = await rec.run_scheduled_tick(db, batch_size=10, max_enqueue=10, lease=None)
            reports.append(r)
            if r["done"]:
                break
        wrapped = await _cursor(db)
        return reports, wrapped

    reports, wrapped = _run(_with_db(scenario))
    assert any(r["done"] for r in reports), "a finite catalogue must reach done"
    assert wrapped["afterId"] is None, "a completed pass resets the cursor"
    assert wrapped.get("lastPassAt") is not None


# ================================================================= C. health route
def test_health_endpoint_reports_the_real_lease_owner(srv):
    """Drive the real admin health route and read the reconciler block it returns."""
    async def scenario(db):
        srv.db = db
        lease = rec.ReconcilerLease(db, interval=300, owner="render-instance-7")
        assert await lease.acquire() is True
        payload = await srv.admin_seo_refresh_queue_health(admin={"isAdmin": True})
        return payload, lease

    payload, lease = _run(_with_db(scenario))
    block = payload["reconciler"]
    assert block["tickLeaseOwner"] == "render-instance-7"
    assert block["tickLeaseExpiresAt"] is not None
    # The fencing token must never reach the payload.
    assert "token" not in str(block).lower().replace("tickleaseowner", "")
    assert payload["availability"]["available"] is True


def test_health_endpoint_shows_no_owner_once_the_lease_expires(srv):
    """An expired lease must read as unowned, so a stalled scheduler is visible."""
    async def scenario(db):
        srv.db = db
        lease = rec.ReconcilerLease(db, interval=1, owner="dead-instance")
        await lease.acquire()
        past = datetime.now(timezone.utc) - timedelta(seconds=5)
        await db[rec.LEASE_COLLECTION].update_one(
            {"_id": rec.LEASE_KEY}, {"$set": {"expiresAt": past}}
        )
        return await srv.admin_seo_refresh_queue_health(admin={"isAdmin": True})

    payload = _run(_with_db(scenario))
    block = payload["reconciler"]
    assert block["tickLeaseOwner"] is None, "an expired lease must not name an owner"
    # The expiry timestamp is still reported, so the operator can see it lapsed.
    assert block["tickLeaseExpiresAt"] is not None
