"""Recovery, identity and worker-gate audit (disposable MongoDB only).

Covers the final review questions:

* an event paused mid-fan-out is rediscovered by ``recover_events`` and completes with
  one open job per product (item 1);
* a backfill deferred by an unavailable queue resumes without skipping a product and
  without creating duplicate open jobs (item 2);
* the availability registry is scoped by client identity, so two deployments sharing a
  database name cannot share a verdict or a verification lock (item 3);
* a new client cannot inherit a stale AVAILABLE verdict (item 5);
* no worker claims while the verdict is UNKNOWN, duplicates or failed (item 4).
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
from services import seo_category_events as ce  # noqa: E402
from services import seo_backfill  # noqa: E402

from bson import ObjectId

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)
    os.environ.setdefault("MONGO_URL", URL)
    os.environ.setdefault("DB_NAME", DB_NAME)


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
        q.reset_queue_availability(db)
        try:
            await client.drop_database(iso)
        finally:
            client.close()


def _job(dedupe, status, **over):
    now = datetime.now(timezone.utc)
    doc = {
        "dedupeKey": dedupe, "entityType": "product", "entityId": dedupe.split(":", 1)[1],
        "eventType": "product_updated", "status": status, "priority": 5, "attempts": 0,
        "maxAttempts": 5, "sourceVersion": 1, "sourceUpdatedAt": now, "createdAt": now,
        "updatedAt": now, "nextAttemptAt": now - timedelta(seconds=1),
        "lockedAt": None, "lockedBy": None,
    }
    doc.update(over)
    return doc


async def _block_with_duplicates(db):
    coll = db[q.COLLECTION_NAME]
    await coll.create_index([("dedupeKey", 1)], name="legacy_dedupe", unique=False)
    await coll.insert_many([
        _job("product:dup-a", q.STATUS_PENDING),
        _job("product:dup-a", q.STATUS_RETRY),
    ])
    return await q.verify_indexes(db, force=True)


async def _resolve_duplicates(db):
    """What an operator does: retire one open job, then let verification re-run."""
    await db[q.COLLECTION_NAME].update_one(
        {"dedupeKey": "product:dup-a", "status": q.STATUS_RETRY},
        {"$set": {"status": q.STATUS_COMPLETED}},
    )
    return await q.verify_indexes(db, force=True)


async def _jobs_by_product(db):
    out = {}
    async for d in db[q.COLLECTION_NAME].find({}, {"entityId": 1, "status": 1, "dedupeKey": 1}):
        out.setdefault(d["entityId"], []).append(d)
    return out


# ================================================== item 1: paused fan-out resumes
def test_paused_fanout_is_rediscovered_and_completes_exactly_once():
    """Defer mid-page, keep the event APPLIED, then recover and enqueue each product once."""

    async def scenario(db):
        cat_id = ObjectId()
        product_ids = [ObjectId() for _ in range(5)]
        for pid in product_ids:
            await db.products.insert_one({"_id": pid, "categoryId": cat_id})

        # The queue is genuinely unavailable, so the deferred branch is the real one.
        await _block_with_duplicates(db)
        await db[q.COLLECTION_NAME].delete_many({"dedupeKey": "product:dup-a"})

        event = {
            "_id": ObjectId(), "categoryId": cat_id, "status": ce.EVENT_APPLIED,
            "targetVersion": 9, "productsEnqueued": 0, "fanoutCursor": None,
            "createdAt": datetime.now(timezone.utc),
        }
        await db[ce.EVENTS_COLLECTION].insert_one(dict(event))

        paused = await ce.fan_out_event(db, dict(event))
        stored = await db[ce.EVENTS_COLLECTION].find_one({"_id": event["_id"]})
        jobs_while_blocked = await _jobs_by_product(db)

        # Operator fixes the data; the queue becomes available again.
        restored = await _resolve_duplicates(db)

        recovery = await ce.recover_events(db)
        final_event = await db[ce.EVENTS_COLLECTION].find_one({"_id": event["_id"]})
        jobs_after = await _jobs_by_product(db)

        return {
            "paused": paused, "stored": stored, "jobs_while_blocked": jobs_while_blocked,
            "restored": restored, "recovery": recovery, "final_event": final_event,
            "jobs_after": jobs_after, "product_ids": product_ids,
        }

    r = _run(_with_db(scenario))
    pid = {str(p) for p in r["product_ids"]}

    # while blocked: the event stayed resumable and the cursor did not move
    assert r["stored"]["status"] == ce.EVENT_APPLIED
    assert r["stored"].get("fanoutCursor") is None
    assert r["jobs_while_blocked"] == {}, "nothing may be enqueued while unverified"

    # after restoration: verified, then the same event resumed to completion
    assert r["restored"]["state"] == q.STATE_AVAILABLE
    assert r["recovery"]["resumed"] == 1
    assert r["final_event"]["status"] == ce.EVENT_COMPLETE
    assert r["final_event"]["productsEnqueued"] == 5

    # exactly one open job per eligible product, and no product skipped
    assert set(r["jobs_after"]) == pid, "every eligible product must be enqueued"
    for product, jobs in r["jobs_after"].items():
        assert len(jobs) == 1, f"product {product} has {len(jobs)} jobs, expected 1"
        assert jobs[0]["status"] == q.STATUS_PENDING


def test_fanout_cursor_never_passes_the_deferred_product():
    """Deferring on the Nth product must leave the cursor before it, not after."""

    async def scenario(db):
        cat_id = ObjectId()
        products = [ObjectId() for _ in range(4)]
        for p in products:
            await db.products.insert_one({"_id": p, "categoryId": cat_id})

        real = q.SEORefreshQueue.enqueue
        state = {"calls": 0}

        async def defer_on_third(self, entity_type, entity_id, event_type, **kw):
            state["calls"] += 1
            if state["calls"] >= 3:
                return {"deferred": True, "status": "unavailable",
                        "queueState": q.STATE_DUPLICATES, "reason": "injected"}
            return await real(self, entity_type, entity_id, event_type, **kw)

        await q.verify_indexes(db)
        q.SEORefreshQueue.enqueue = defer_on_third
        try:
            event = {
                "_id": ObjectId(), "categoryId": cat_id, "status": ce.EVENT_APPLIED,
                "targetVersion": 9, "productsEnqueued": 0, "fanoutCursor": None,
                "createdAt": datetime.now(timezone.utc),
            }
            await db[ce.EVENTS_COLLECTION].insert_one(dict(event))
            await ce.fan_out_event(db, dict(event))
        finally:
            q.SEORefreshQueue.enqueue = real

        stored = await db[ce.EVENTS_COLLECTION].find_one({"_id": event["_id"]})
        jobs = await _jobs_by_product(db)
        return stored, jobs, [str(p) for p in products]

    stored, jobs, products = _run(_with_db(scenario))
    assert stored["status"] == ce.EVENT_APPLIED
    # The page never completed, so the cursor is still unset: it cannot have passed
    # the deferred product or any product after it.
    assert stored.get("fanoutCursor") is None
    assert len(jobs) == 2, "only the products enqueued before the deferral may exist"
    for product in products[2:]:
        assert product not in jobs, "a product at or after the deferral must not be queued"


# ============================================ item 2: backfill resumes, no skips
def test_backfill_deferred_batch_resumes_without_skip_or_duplicate():
    async def scenario(db):
        products = [ObjectId() for _ in range(5)]
        for p in products:
            await db.products.insert_one({"_id": p, "seoVersion": 0})

        await _block_with_duplicates(db)
        await db[q.COLLECTION_NAME].delete_many({"dedupeKey": "product:dup-a"})
        blocked = await seo_backfill.execute_batch(db, batch_size=10, max_enqueue=10)
        jobs_blocked = await _jobs_by_product(db)

        await _resolve_duplicates(db)
        resumed = await seo_backfill.execute_batch(db, batch_size=10, max_enqueue=10)
        jobs_after = await _jobs_by_product(db)

        # a third pass over the whole catalogue must not duplicate anything
        repeat = await seo_backfill.execute_batch(db, batch_size=10, max_enqueue=10)
        jobs_repeat = await _jobs_by_product(db)
        return {
            "blocked": blocked, "resumed": resumed, "repeat": repeat,
            "jobs_blocked": jobs_blocked, "jobs_after": jobs_after,
            "jobs_repeat": jobs_repeat, "products": [str(p) for p in products],
        }

    r = _run(_with_db(scenario))
    expected = set(r["products"])

    # deferred: cursor held, nothing written
    assert r["blocked"]["queueUnavailable"] is True
    assert r["blocked"]["enqueued"] == 0
    assert r["blocked"]["nextAfterId"] is None
    assert r["jobs_blocked"] == {}

    # resumed: no product skipped
    assert r["resumed"]["queueUnavailable"] is False
    assert set(r["jobs_after"]) == expected
    for product, jobs in r["jobs_after"].items():
        assert len(jobs) == 1

    # repeated processing: still exactly one open job per product
    assert set(r["jobs_repeat"]) == expected
    for product, jobs in r["jobs_repeat"].items():
        assert len(jobs) == 1, f"a re-run created {len(jobs)} jobs for {product}"


# ================================== item 3: registry key is deployment-scoped
def test_two_clients_with_the_same_database_name_do_not_share_state():
    """Same database name on two client objects = two independent deployments."""

    async def scenario(db_a):
        from motor.motor_asyncio import AsyncIOMotorClient

        # a second client with its own pool, addressed at the same database name
        client_b = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        db_b = client_b[db_a.name]
        try:
            assert db_a.name == db_b.name
            assert db_a.client is not db_b.client

            await _block_with_duplicates(db_a)
            verdict_a = q.queue_availability(db_a)
            verdict_b = q.queue_availability(db_b)
            keys_differ = q._queue_key(db_a) != q._queue_key(db_b)

            # B is unverified, not "unavailable because A said so"
            return verdict_a, verdict_b, keys_differ, q._queue_key(db_a), q._queue_key(db_b)
        finally:
            q.reset_queue_availability(db_b)
            client_b.close()

    verdict_a, verdict_b, keys_differ, key_a, key_b = _run(_with_db(scenario))
    assert verdict_a["state"] == q.STATE_DUPLICATES
    assert verdict_b["state"] == q.STATE_UNKNOWN, "state must not leak across clients"
    assert keys_differ is True
    # the key carries no host, port, URI or credential
    for secret in ("mongodb://", "127.0.0.1", "27117", "@"):
        assert secret not in key_a and secret not in key_b


def test_distinct_clients_that_compare_equal_get_distinct_tokens():
    """pymongo clients compare EQUAL by connection settings, not by identity.

    A registry keyed by the client object would therefore hand a second client the
    first client's token, and with it a stale AVAILABLE verdict. Keying by object
    identity with a re-check is what makes the two truly separate.
    """

    async def scenario(db):
        from motor.motor_asyncio import AsyncIOMotorClient

        client_b = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        try:
            db_b = client_b[db.name]
            underlying_a, underlying_b = q._client_of(db), q._client_of(db_b)
            compares_equal = underlying_a == underlying_b
            same_object = underlying_a is underlying_b
            return (
                compares_equal, same_object,
                q._queue_key(db), q._queue_key(db_b),
            )
        finally:
            client_b.close()

    compares_equal, same_object, key_a, key_b = _run(_with_db(scenario))
    assert compares_equal is True, "precondition: pymongo compares these clients equal"
    assert same_object is False, "precondition: they are different objects"
    assert key_a != key_b, "equal-by-value clients must NOT share a registry key"


def test_verification_locks_are_per_client():
    """Two clients must not contend on one lock: each needs its own."""

    async def scenario(db):
        from motor.motor_asyncio import AsyncIOMotorClient

        client_b = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        db_b = client_b[db.name]
        try:
            return q._lock_for(q._queue_key(db)) is q._lock_for(q._queue_key(db_b))
        finally:
            client_b.close()

    assert _run(_with_db(scenario)) is False


def test_queue_key_falls_back_safely_for_fake_handles():
    class FakeDb:
        name = "midconnect"
        client = None

    key = q._queue_key(FakeDb())
    assert "midconnect" in key
    assert "@" not in key and "mongodb" not in key


# ================================ item 5: a new client inherits nothing
def test_new_client_does_not_inherit_a_stale_available_verdict():
    async def scenario(db_a):
        from motor.motor_asyncio import AsyncIOMotorClient

        fresh_a = await q.verify_indexes(db_a)
        client_b = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        db_b = client_b[db_a.name]
        try:
            inherited = q.queue_availability(db_b)
            # and B can establish its own verdict independently
            own = await q.verify_indexes(db_b)
            return fresh_a, inherited, own
        finally:
            q.reset_queue_availability(db_b)
            client_b.close()

    fresh_a, inherited, own = _run(_with_db(scenario))
    assert fresh_a["state"] == q.STATE_AVAILABLE
    assert inherited["state"] == q.STATE_UNKNOWN, "a new client starts unverified"
    assert inherited["verifiedAt"] is None
    assert own["state"] == q.STATE_AVAILABLE


def test_two_handles_to_the_same_database_share_one_verdict():
    """The same client + name must resolve to one key, whichever handle is used.

    ``db`` and a freshly obtained ``client[name]`` are different Python objects, so the
    identity must come from the client behind them, not from the handle.
    """

    async def scenario(db):
        await q.verify_indexes(db)
        again = db.client[db.name] if hasattr(db, "client") and hasattr(db.client, "__getitem__") else None
        return (
            q.queue_availability(db)["state"],
            q.queue_availability(again)["state"] if again is not None else None,
            q._queue_key(db) == q._queue_key(again) if again is not None else None,
        )

    state_a, state_b, keys_equal = _run(_with_db(scenario))
    assert state_a == q.STATE_AVAILABLE
    if state_b is not None:
        assert keys_equal is True, "handles of one client+name must share a key"
        assert state_b == q.STATE_AVAILABLE


# ==================================== item 4: no worker claim without AVAILABLE
def test_worker_cannot_claim_while_duplicates():
    from services.seo_refresh_worker import SEORefreshWorker

    async def scenario(db):
        await db[q.COLLECTION_NAME].insert_one(_job("product:w1", q.STATUS_PENDING))
        await _block_with_duplicates(db)
        # the two duplicate rows were removed by _block's insert; keep one runnable job
        await db[q.COLLECTION_NAME].insert_one(_job("product:w1", q.STATUS_PENDING))
        await q.verify_indexes(db, force=True)
        worker = SEORefreshWorker(db, worker_id="w-gate")
        outcome = await worker.run_once()
        doc = await db[q.COLLECTION_NAME].find_one({"dedupeKey": "product:w1"})
        return q.queue_availability(db)["state"], outcome, doc

    state, outcome, doc = _run(_with_db(scenario))
    assert state == q.STATE_DUPLICATES
    assert outcome is None
    assert doc["status"] == q.STATUS_PENDING
    assert doc["attempts"] == 0


def test_worker_cannot_claim_while_failed(monkeypatch):
    from services.seo_refresh_worker import SEORefreshWorker

    async def scenario(db):
        await db[q.COLLECTION_NAME].insert_one(_job("product:w2", q.STATUS_PENDING))
        await q.verify_indexes(db)                       # start from AVAILABLE
        real = q.SEORefreshQueue.ensure_indexes

        async def boom(self):
            raise RuntimeError("connection reset by peer")

        monkeypatch.setattr(q.SEORefreshQueue, "ensure_indexes", boom)
        await q.verify_indexes(db, force=True)           # now FAILED
        worker = SEORefreshWorker(db, worker_id="w-fail")
        outcome = await worker.run_once()
        doc = await db[q.COLLECTION_NAME].find_one({"dedupeKey": "product:w2"})
        return q.queue_availability(db)["state"], outcome, doc

    state, outcome, doc = _run(_with_db(scenario))
    assert state == q.STATE_FAILED
    assert outcome is None
    assert doc["status"] == q.STATUS_PENDING
    assert doc["attempts"] == 0


def test_worker_resolves_unknown_before_claiming():
    """UNKNOWN is never treated as permission: it is verified first."""

    async def scenario(db):
        from services.seo_refresh_worker import SEORefreshWorker

        await db[q.COLLECTION_NAME].insert_one(_job("product:w3", q.STATUS_PENDING))
        # Unknown in the worker, but the data really is broken.
        await db[q.COLLECTION_NAME].create_index(
            [("dedupeKey", 1)], name="legacy_dedupe", unique=False
        )
        await db[q.COLLECTION_NAME].insert_one(_job("product:w3", q.STATUS_RETRY))
        q.reset_queue_availability(db)
        before = q.queue_availability(db)["state"]
        worker = SEORefreshWorker(db, worker_id="w-unknown")
        outcome = await worker.run_once()
        after = q.queue_availability(db)["state"]
        docs = [d async for d in db[q.COLLECTION_NAME].find({"dedupeKey": "product:w3"})]
        return before, outcome, after, docs

    before, outcome, after, docs = _run(_with_db(scenario))
    assert before == q.STATE_UNKNOWN
    assert after == q.STATE_DUPLICATES, "the worker must resolve UNKNOWN, not assume it"
    assert outcome is None
    assert all(d["status"] in (q.STATUS_PENDING, q.STATUS_RETRY) for d in docs)


def test_worker_claims_normally_when_available():
    async def scenario(db):
        from services.seo_refresh_worker import SEORefreshWorker

        await q.verify_indexes(db)
        await db[q.COLLECTION_NAME].insert_one(_job("product:w4", q.STATUS_PENDING))
        worker = SEORefreshWorker(db, worker_id="w-ok")
        outcome = await worker.run_once()
        doc = await db[q.COLLECTION_NAME].find_one({"dedupeKey": "product:w4"})
        return outcome, doc

    outcome, doc = _run(_with_db(scenario))
    assert outcome is not None, "an available queue must allow a claim"
    assert doc["attempts"] == 1


def test_library_callers_stay_permissive_only_for_unknown():
    """Enqueue keeps working for UNKNOWN (library/migration), not for bad verdicts."""

    async def scenario(db):
        unknown = await q.SEORefreshQueue(db).enqueue(q.ENTITY_PRODUCT, "lib1", "evt")
        await _block_with_duplicates(db)
        blocked = await q.SEORefreshQueue(db).enqueue(q.ENTITY_PRODUCT, "lib2", "evt")
        return unknown, blocked

    unknown, blocked = _run(_with_db(scenario))
    assert "deferred" not in unknown, "UNKNOWN must stay permissive for library callers"
    assert blocked["deferred"] is True
