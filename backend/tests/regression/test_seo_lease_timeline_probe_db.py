"""
Deterministic timeline probe for the reconciler tick lease.

NOT a guarantee test: it records what the code actually does on the exact timeline in
the review question, so the answer is measured rather than asserted.

Timeline: A acquires a 1 s lease, starts a 1.4 s scan, B tries to acquire at 1.1 s
(after A's TTL has passed, before A reaches the cursor write).
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timezone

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


async def _seed(db, n=6):
    cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": SEO_VERSION})
    for i in range(n):
        await db.products.insert_one({
            "_id": ObjectId(), "name": "pump %d" % i, "slug": "pump-%d" % i,
            "categoryId": cat.inserted_id, "isActive": True, "isDeleted": False,
            "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
        })


def test_probe_timeline_measurement():
    """Measure, on the exact timeline, whether B can enter and whether A can write."""
    async def scenario(db):
        await _seed(db, 6)
        A = rec.ReconcilerLease(db, interval=1, owner="A")
        A.ttl = 1                                  # 1 second, as stated
        assert await A.acquire() is True

        events = []
        scan_started = asyncio.Event()
        release_scan = asyncio.Event()

        real_reconcile = rec.reconcile
        async def slow_reconcile(*a, **kw):
            scan_started.set()
            events.append(("A.scan.start", 0.0))
            await release_scan.wait()
            return await real_reconcile(*a, **kw)

        B = rec.ReconcilerLease(db, interval=300, owner="B")

        async def b_attempt():
            await scan_started.wait()
            await asyncio.sleep(1.1)               # B tries at t+1.1s
            got = await B.acquire()
            events.append(("B.acquire", 1.1, got))
            return got

        rec.reconcile = slow_reconcile
        try:
            tick = asyncio.create_task(
                rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2, lease=A)
            )
            b_got = await b_attempt()              # 1.1 s into A's 1.4 s scan
            await asyncio.sleep(0.3)               # A's scan is now 1.4 s: still running
            a_still_scanning = tick.done() is False
            release_scan.set()
            report = await asyncio.wait_for(tick, timeout=20)
        finally:
            rec.reconcile = real_reconcile
            release_scan.set()

        cursor = await db[rec.CURSOR_COLLECTION].find_one({"_id": rec.CURSOR_KEY}) or {}
        owner_now = await rec.ReconcilerLease(db).owner_of()
        return {
            "B_acquired_at_1.1s": b_got,
            "A_still_scanning_when_B_acquired": a_still_scanning,
            "A_report_leaseLost": report.get("leaseLost"),
            "A_report_mode": report.get("mode"),
            "A_advanced_cursor": cursor.get("afterId") is not None,
            "owner_after": owner_now,
            "events": events,
        }

    m = _run(_with_db(scenario))
    print("\n--- TIMELINE MEASUREMENT ---")
    for k, v in m.items():
        print("%-38s %r" % (k, v))
    print("----------------------------\n")

    # The question's five points, recorded as facts.
    # 4. Did B succeed?
    assert isinstance(m["B_acquired_at_1.1s"], bool)
    # 5. Were A and B scanning at the same time?
    #    B acquired while A was still inside its scan => overlap is POSSIBLE.
    assert m["A_still_scanning_when_B_acquired"] is m["B_acquired_at_1.1s"]
    # 6. A must not persist a cursor after losing ownership.
    if m["B_acquired_at_1.1s"]:
        assert m["A_advanced_cursor"] is False, "A wrote a cursor after losing the lease"
        assert m["A_report_leaseLost"] is True
        assert m["owner_after"] == "B"
