"""Queue availability gate (disposable MongoDB only).

The unique partial index ``uniq_open_dedupeKey`` is the only database-level guarantee
that one entity has at most one open job. When it cannot be built, the application must
keep serving while refusing to *claim* that guarantee in code:

* the queue is marked unavailable (``duplicates`` or ``failed``);
* enqueue is deferred without writing anything;
* the worker claims nothing and no lease is released;
* every existing record is left byte-identical;
* a later successful verification restores normal operation without a restart.

These tests drive the real queue, worker, reconciler and admin health payload.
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
from services import seo_refresh_reconciler as rec  # noqa: E402

from bson import ObjectId

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)
    os.environ["MONGO_URL"] = URL
    os.environ["DB_NAME"] = DB_NAME


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def srv():
    import server  # noqa: E402

    if server.db is None:
        from motor.motor_asyncio import AsyncIOMotorClient

        server._avail_test_client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        server.db = server._avail_test_client[DB_NAME]
    yield server
    client = getattr(server, "_avail_test_client", None)
    if client is not None:
        client.close()
        server._avail_test_client = None


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000, tz_aware=True)
    db = client[iso]
    try:
        return await fn(db)
    finally:
        q.reset_queue_availability(db)
        try:
            await client.drop_database(iso)
        finally:
            client.close()


def _job(dedupe, status, **over):
    now = datetime.now(timezone.utc)
    doc = {
        "dedupeKey": dedupe,
        "entityType": "product",
        "entityId": dedupe.split(":", 1)[1],
        "eventType": "product_updated",
        "status": status,
        "priority": 5,
        "attempts": 0,
        "maxAttempts": 5,
        "sourceVersion": 1,
        "sourceUpdatedAt": now,
        "createdAt": now,
        "updatedAt": now,
        "nextAttemptAt": now - timedelta(seconds=1),
        "lockedAt": None,
        "lockedBy": None,
    }
    doc.update(over)
    return doc


async def _block_with_duplicates(db):
    """Legacy state: a non-unique dedupe index plus two open jobs for one entity."""
    coll = db[q.COLLECTION_NAME]
    await coll.create_index([("dedupeKey", 1)], name="legacy_dedupe", unique=False)
    await coll.insert_many([
        _job("product:aaa", q.STATUS_PENDING),
        _job("product:aaa", q.STATUS_RETRY),
        _job("product:bbb", q.STATUS_PENDING),
    ])
    return await q.verify_indexes(db, force=True)


async def _snapshot(db):
    coll = db[q.COLLECTION_NAME]
    return sorted(
        [(d["dedupeKey"], d["status"], str(d["_id"]), d.get("attempts"))
         async for d in coll.find({})]
    )


# =========================================================== duplicate conflicts
def test_duplicate_conflict_marks_the_queue_unavailable():
    async def scenario(db):
        state = await _block_with_duplicates(db)
        return state, q.queue_availability(db), q.is_queue_available(db)

    state, view, available = _run(_with_db(scenario))
    assert state["state"] == q.STATE_DUPLICATES
    assert state["available"] is False
    assert state["indexStatus"] == "duplicates"
    assert "dedupeKey" in (state["reason"] or "")
    assert view["available"] is False, "the registry must agree with the verdict"
    assert view["verifiedAt"] is not None
    assert available is False


def test_duplicate_conflict_reason_names_the_index():
    async def scenario(db):
        return await _block_with_duplicates(db)

    state = _run(_with_db(scenario))
    assert q.DEDUPE_INDEX_NAME in state["reason"]


# ====================================================== infrastructure failures
def test_infrastructure_failure_marks_the_queue_unavailable(monkeypatch):
    async def boom(self):
        raise RuntimeError("connection reset by peer")

    monkeypatch.setattr(q.SEORefreshQueue, "ensure_indexes", boom)

    async def scenario(db):
        return await q.verify_indexes(db, force=True)

    state = _run(_with_db(scenario))
    assert state["state"] == q.STATE_FAILED
    assert state["available"] is False
    assert "connection reset" in (state["reason"] or "")
    assert state["conflictCount"] == 0


# ============================================================== blocked enqueue
def test_blocked_enqueue_defers_and_writes_nothing():
    async def scenario(db):
        await _block_with_duplicates(db)
        before = await _snapshot(db)
        result = await q.SEORefreshQueue(db).enqueue(
            q.ENTITY_PRODUCT, "ccc", "product_updated"
        )
        after = await _snapshot(db)
        count = await db[q.COLLECTION_NAME].count_documents({})
        return result, before, after, count

    result, before, after, count = _run(_with_db(scenario))
    assert result["deferred"] is True
    assert result["status"] == "unavailable"
    assert result["queueState"] == q.STATE_DUPLICATES
    assert result["reason"]
    assert before == after, "a deferred enqueue must not modify any record"
    assert count == 3, "a deferred enqueue must not insert a record"


def test_blocked_enqueue_never_raises_for_write_paths():
    """Every caller of the module-level helpers must keep working while degraded."""

    async def scenario(db):
        await _block_with_duplicates(db)
        # none of these may raise into a product/seller write handler
        await q.enqueue_for_product(db, str(ObjectId()), "product_updated")
        await q.enqueue_for_seller(db, ObjectId(), "seller_updated")
        return await db[q.COLLECTION_NAME].count_documents({})

    count = _run(_with_db(scenario))
    assert count == 3


# ========================================================== blocked worker work
def test_blocked_queue_claims_nothing():
    async def scenario(db):
        await _block_with_duplicates(db)
        queue = q.SEORefreshQueue(db)
        claimed = await queue.claim_next("worker-1")
        recovered = await queue.recover_abandoned()
        before = await _snapshot(db)
        return claimed, recovered, before

    claimed, recovered, before = _run(_with_db(scenario))
    assert claimed is None, "no job may be claimed while the queue is unavailable"
    assert recovered == 0, "lease recovery rewrites status, so it must be skipped"
    assert all(status in (q.STATUS_PENDING, q.STATUS_RETRY) for _, status, _, _ in before)
    assert all(attempts == 0 for *_, attempts in before), "attempts must not increment"


def test_blocked_queue_worker_run_once_returns_none():
    from services.seo_refresh_worker import SEORefreshWorker

    async def scenario(db):
        await _block_with_duplicates(db)
        worker = SEORefreshWorker(db, worker_id="w-avail")
        outcome = await worker.run_once()
        return outcome, await _snapshot(db)

    outcome, snap = _run(_with_db(scenario))
    assert outcome is None
    assert all(status in (q.STATUS_PENDING, q.STATUS_RETRY) for _, status, _, _ in snap)


def test_blocked_queue_worker_start_does_not_raise_and_idles():
    from services.seo_refresh_worker import SEORefreshWorker

    async def scenario(db):
        await _block_with_duplicates(db)
        worker = SEORefreshWorker(db, worker_id="w-start")
        await worker.start()          # must not raise
        started = worker.running
        outcome = await worker.run_once()
        await worker.stop(timeout=5)
        return started, outcome

    started, outcome = _run(_with_db(scenario))
    assert started is True
    assert outcome is None


# ==================================================== reconciler under blockage
def test_reconciler_tick_is_skipped_while_unavailable():
    async def scenario(db):
        await _block_with_duplicates(db)
        await rec.save_cursor(db, ObjectId())
        cursor_before = await rec.load_cursor(db)
        report = await rec.run_scheduled_tick(db, batch_size=10, max_enqueue=10)
        cursor_after = await rec.load_cursor(db)
        return report, cursor_before, cursor_after

    report, before, after = _run(_with_db(scenario))
    assert report.get("skipped") is True
    assert report["mode"] == "skipped"
    assert report["enqueued"] == 0
    assert before == after, "a skipped tick must not move the cursor"


def test_reconciler_does_not_advance_past_a_deferred_enqueue():
    """The no-skip property must survive the queue being unavailable."""
    from services.seo_service import SEO_VERSION

    async def scenario(db):
        cat = await db.categories.insert_one({"name": "C", "seoVersion": SEO_VERSION})
        ids = []
        for _ in range(3):
            oid = ObjectId()
            ids.append(oid)
            await db.products.insert_one({
                "_id": oid, "isActive": True, "isDeleted": False, "deletedAt": None,
                "updatedAt": None, "seoFreshAt": None, "seoValidationStatus": "APPROVED",
                "categoryId": cat.inserted_id, "seoCategoryVersion": SEO_VERSION,
                "seoVersion": 0, "seoAttemptedVersion": 0,
            })
        await _block_with_duplicates(db)
        await db[q.COLLECTION_NAME].delete_many({"dedupeKey": {"$in": ["product:aaa", "product:bbb"]}})
        report = await rec.reconcile(db, apply=True, batch_size=10, max_enqueue=10, after_id=None)
        jobs = await db[q.COLLECTION_NAME].count_documents({})
        return report, jobs, ids

    report, jobs, ids = _run(_with_db(scenario))
    assert report["enqueued"] == 0
    assert report["queueUnavailable"] is True
    assert report["nextAfterId"] is None, "the cursor must not pass a deferred product"
    assert jobs == 0


def test_seller_fanout_reports_only_what_was_queued():
    """The return value is "products enqueued", so deferred ones must not count."""

    async def scenario(db):
        await _block_with_duplicates(db)
        seller = ObjectId()
        for pid in (ObjectId(), ObjectId(), ObjectId()):
            await db.sellerListings.insert_one({"sellerId": seller, "productId": pid})
        return await q.enqueue_for_seller(db, seller, "seller_updated")

    assert _run(_with_db(scenario)) == 0


def test_backfill_batch_does_not_advance_past_a_deferred_product():
    from services import seo_backfill

    async def scenario(db):
        from services.seo_service import SEO_VERSION
        for _ in range(3):
            await db.products.insert_one({
                "isActive": True, "isDeleted": False, "seoVersion": 0,
                "seoValidationStatus": None,
            })
        await _block_with_duplicates(db)
        await db[q.COLLECTION_NAME].delete_many({"dedupeKey": {"$in": ["product:aaa", "product:bbb"]}})
        report = await seo_backfill.execute_batch(db, batch_size=10, max_enqueue=10)
        return report, await db[q.COLLECTION_NAME].count_documents({})

    report, jobs = _run(_with_db(scenario))
    assert report["enqueued"] == 0
    assert report["queueUnavailable"] is True
    assert report["nextAfterId"] is None
    assert jobs == 0


def test_category_fanout_pauses_instead_of_completing():
    from services import seo_category_events as ce

    async def scenario(db):
        cat = ObjectId()
        for _ in range(3):
            await db.products.insert_one({"categoryId": cat})
        await _block_with_duplicates(db)
        await db[q.COLLECTION_NAME].delete_many({"dedupeKey": {"$in": ["product:aaa", "product:bbb"]}})
        event = {"_id": ObjectId(), "categoryId": cat, "status": ce.EVENT_APPLIED,
                 "productsEnqueued": 0, "fanoutCursor": None}
        await db[ce.EVENTS_COLLECTION].insert_one(dict(event))
        result = await ce.fan_out_event(db, await db[ce.EVENTS_COLLECTION].find_one({"_id": event["_id"]}))
        stored = await db[ce.EVENTS_COLLECTION].find_one({"_id": event["_id"]})
        return result, stored

    result, stored = _run(_with_db(scenario))
    assert stored["status"] == ce.EVENT_APPLIED, "the event must stay resumable, not complete"
    assert stored.get("fanoutCursor") is None
    assert stored["status"] != ce.EVENT_COMPLETE


# ================================================================== recovery
def test_recovery_after_successful_initialization():
    async def scenario(db):
        blocked = await _block_with_duplicates(db)
        deferred = await q.SEORefreshQueue(db).enqueue(q.ENTITY_PRODUCT, "ccc", "product_updated")
        # an operator resolves the duplicate by retiring one of the two jobs
        await db[q.COLLECTION_NAME].update_one(
            {"dedupeKey": "product:aaa", "status": q.STATUS_RETRY},
            {"$set": {"status": q.STATUS_COMPLETED}},
        )
        recovered = await q.verify_indexes(db, force=True)
        index = await db[q.COLLECTION_NAME].index_information()
        written = await q.SEORefreshQueue(db).enqueue(q.ENTITY_PRODUCT, "ccc", "product_updated")
        claimed = await q.SEORefreshQueue(db).claim_next("worker-2")
        return blocked, deferred, recovered, index, written, claimed

    blocked, deferred, recovered, index, written, claimed = _run(_with_db(scenario))
    assert blocked["available"] is False
    assert deferred["deferred"] is True
    assert recovered["state"] == q.STATE_AVAILABLE
    assert recovered["available"] is True
    assert recovered["reason"] is None
    assert index[q.DEDUPE_INDEX_NAME]["unique"] is True
    assert "deferred" not in written
    assert written["dedupeKey"] == "product:ccc"
    # Claiming resumes. Which job comes first is the queue's own priority/age order,
    # so only the fact that a claim succeeds is asserted here.
    assert claimed is not None
    assert claimed["status"] == q.STATUS_PROCESSING
    assert claimed["dedupeKey"] in {"product:aaa", "product:bbb", "product:ccc"}


def test_recovery_is_reachable_without_force_after_reset():
    """A fresh process (registry cleared) must reach AVAILABLE on its own."""

    async def scenario(db):
        await _block_with_duplicates(db)
        q.reset_queue_availability(db)
        await db[q.COLLECTION_NAME].update_many(
            {"dedupeKey": "product:aaa"}, {"$set": {"status": q.STATUS_COMPLETED}}
        )
        return await q.verify_indexes(db)

    state = _run(_with_db(scenario))
    assert state["state"] == q.STATE_AVAILABLE


# ========================================================== normal operation
def test_normal_operation_when_the_index_already_exists():
    async def scenario(db):
        first = await q.verify_indexes(db)
        second = await q.verify_indexes(db)          # must use the fast path
        result = await q.SEORefreshQueue(db).enqueue(q.ENTITY_PRODUCT, "zzz", "product_updated")
        return first, second, result

    calls = {"n": 0}
    real = q.SEORefreshQueue.initialize_indexes

    async def counting(self):
        calls["n"] += 1
        return await real(self)

    q.SEORefreshQueue.initialize_indexes = counting
    try:
        first, second, result = _run(_with_db(scenario))
    finally:
        q.SEORefreshQueue.initialize_indexes = real

    assert first["state"] == q.STATE_AVAILABLE
    assert second["state"] == q.STATE_AVAILABLE
    assert calls["n"] == 1, "an available queue must not rebuild its indexes"
    assert "deferred" not in result


def test_unverified_queue_stays_permissive():
    """UNKNOWN (never checked in this process) must not block library callers."""

    async def scenario(db):
        return q.queue_availability(db), q.is_queue_available(db)

    view, available = _run(_with_db(scenario))
    assert view["state"] == q.STATE_UNKNOWN
    assert available is True
    assert view["reason"] is None


# =============================================================== no race
def test_verify_indexes_is_single_flight():
    """Concurrent verification must not interleave two index builds."""
    state = {"active": 0, "max": 0, "calls": 0}

    async def slow(self):
        state["active"] += 1
        state["calls"] += 1
        state["max"] = max(state["max"], state["active"])
        try:
            await asyncio.sleep(0.05)
            return {"status": "created", "dedupeIndex": True, "conflictCount": 0,
                    "conflicts": [], "error": None}
        finally:
            state["active"] -= 1

    async def scenario(db):
        return await asyncio.gather(
            q.verify_indexes(db, force=True),
            q.verify_indexes(db, force=True),
            q.verify_indexes(db, force=True),
        )

    real = q.SEORefreshQueue.initialize_indexes
    q.SEORefreshQueue.initialize_indexes = slow
    try:
        results = _run(_with_db(scenario))
    finally:
        q.SEORefreshQueue.initialize_indexes = real

    assert state["max"] == 1, "only one index build may run at a time"
    assert all(r["available"] for r in results)


def test_availability_record_carries_the_raw_status_for_existing_readers():
    """The startup initializer logs ``status["status"]``.

    An availability record without a ``status`` key makes that access raise KeyError,
    which the initializer's except-block then reports as "failed" -- masking a
    duplicate-conflict verdict as an infrastructure failure. The record must therefore
    carry the raw status under the name existing readers use.
    """

    async def scenario(db):
        return await _block_with_duplicates(db)

    record = _run(_with_db(scenario))
    assert record["status"] == "duplicates"
    assert record["status"] == record["indexStatus"] == record["state"]


# ============================================================ health payload
def test_health_reports_availability_and_reason(srv):
    async def healthy(db):
        srv.db = db
        await q.verify_indexes(db)
        return await srv.admin_seo_refresh_queue_health(admin={"role": "admin"})

    healthy_payload = _run(_with_db(healthy))
    assert healthy_payload["availability"]["available"] is True
    assert healthy_payload["availability"]["state"] == q.STATE_AVAILABLE
    assert healthy_payload["availability"]["reason"] is None
    assert healthy_payload["availability"]["indexStatus"] == "created"

    async def degraded(db):
        srv.db = db
        await _block_with_duplicates(db)
        return await srv.admin_seo_refresh_queue_health(admin={"role": "admin"})

    degraded_payload = _run(_with_db(degraded))
    avail = degraded_payload["availability"]
    assert avail["available"] is False
    assert avail["state"] == q.STATE_DUPLICATES
    assert "dedupeKey" in avail["reason"]
    assert avail["conflictCount"] == 1
    assert avail["verifiedAt"] is not None
    # the block the startup initializer stores verbatim must stay coherent
    assert degraded_payload["dedupeIndex"]["status"] == "duplicates"
    assert degraded_payload["dedupeIndex"]["conflicts"][0]["dedupeKey"] == "product:aaa"
