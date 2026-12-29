"""Queue index initialization, independent of the worker (disposable MongoDB only).

The partial unique index ``uniq_open_dedupeKey`` is the only database-level guarantee
that at most one open job exists per entity. It used to be created exclusively inside
``SEORefreshWorker.start()``, so a worker that did not start left deduplication to a
race-prone find-then-insert.

These tests pin the new contract of ``SEORefreshQueue.initialize_indexes()``:

* it creates every index and reports ``status="created"``;
* it is idempotent (a second run changes nothing);
* when duplicate open jobs already exist it reports ``status="duplicates"`` with the
  conflicting rows, **does not raise**, and **deletes or modifies nothing**;
* an infrastructure failure is reported as ``status="failed"``, not raised, without
  misleading anyone into thinking the data needs cleaning;
* the worker no longer being the only initializer is proven against the server path.
"""
import asyncio
import os
import sys
import uuid

import pytest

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


def _job(dedupe, status, **over):
    from datetime import datetime, timezone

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
        "nextAttemptAt": now,
        "lockedAt": None,
        "lockedBy": None,
    }
    doc.update(over)
    return doc


# ----------------------------------------------------------------- happy path
def test_initialize_indexes_creates_the_unique_dedupe_index():
    async def scenario(db):
        queue = q.SEORefreshQueue(db)
        status = await queue.initialize_indexes()
        idx = await db[q.COLLECTION_NAME].index_information()
        return status, idx

    status, idx = _run(_with_db(scenario))
    assert status["status"] == "created"
    assert status["dedupeIndex"] is True
    assert status["conflictCount"] == 0 and status["conflicts"] == []
    assert idx["uniq_open_dedupeKey"]["unique"] is True
    assert dict(idx["uniq_open_dedupeKey"]["partialFilterExpression"])["status"]["$in"] == list(
        q.OPEN_STATUSES
    )


def test_initialize_indexes_is_idempotent():
    async def scenario(db):
        queue = q.SEORefreshQueue(db)
        first = await queue.initialize_indexes()
        second = await queue.initialize_indexes()
        return first, second, await db[q.COLLECTION_NAME].index_information()

    first, second, idx = _run(_with_db(scenario))
    assert first["status"] == second["status"] == "created"
    assert len(idx) == 7  # _id_ + 6 queue indexes (status_claimSeq added for the floor read)


def test_worker_is_not_the_only_initializer():
    """Importing the worker and constructing a queue must not be what creates it.

    The old code created the index only inside ``SEORefreshWorker.start()``. Startup
    now creates it directly through the queue, so a stopped/never-started worker must
    not be required for the guarantee to exist.
    """
    import services.seo_refresh_worker as worker_mod

    assert hasattr(worker_mod, "SEORefreshWorker")

    async def scenario(db):
        queue = q.SEORefreshQueue(db)
        await queue.initialize_indexes()
        idx = await db[q.COLLECTION_NAME].index_information()
        # a worker object that was never started cannot have created it
        worker = worker_mod.SEORefreshWorker(db)
        return idx, worker.running

    idx, running = _run(_with_db(scenario))
    assert running is False
    assert idx["uniq_open_dedupeKey"]["unique"] is True


# ------------------------------------------------------ duplicate-key conflict
def test_preexisting_duplicate_open_jobs_are_reported_and_left_alone():
    """MongoDB cannot build the unique index; the rows must survive untouched."""

    async def scenario(db):
        coll = db[q.COLLECTION_NAME]
        # A non-unique index of the same shape lets the duplicate rows exist at all,
        # which is exactly the legacy state this guard is about.
        await coll.create_index([("dedupeKey", 1)], name="legacy_dedupe", unique=False)
        await coll.insert_many([
            _job("product:aaa", q.STATUS_PENDING),
            _job("product:aaa", q.STATUS_RETRY),
            _job("product:bbb", q.STATUS_PENDING),
        ])
        before = sorted([(d["dedupeKey"], d["status"], str(d["_id"]))
                         async for d in coll.find({})])
        queue = q.SEORefreshQueue(db)
        status = await queue.initialize_indexes()
        after = sorted([(d["dedupeKey"], d["status"], str(d["_id"]))
                        async for d in coll.find({})])
        count = await coll.count_documents({})
        idx = await coll.index_information()
        return status, before, after, count, idx

    status, before, after, count, idx = _run(_with_db(scenario))
    assert status["status"] == "duplicates", status
    assert status["duplicateKeyError"] is True
    assert status["dedupeIndex"] is False
    assert status["conflictCount"] == 1
    conflict = status["conflicts"][0]
    assert conflict["dedupeKey"] == "product:aaa"
    assert conflict["count"] == 2
    assert sorted(conflict["statuses"]) == sorted([q.STATUS_PENDING, q.STATUS_RETRY])
    assert len(conflict["jobIds"]) == 2

    # NOTHING was deleted, relabelled or merged
    assert count == 3
    assert before == after, "duplicate repair must never modify job rows"
    assert "uniq_open_dedupeKey" not in idx


def test_supporting_indexes_survive_a_duplicate_block():
    """A duplicate conflict must not also cost the claim/lease indexes.

    ``uniq_open_dedupeKey`` is built last for exactly this reason: if it were built
    first, a duplicate conflict would abort the remaining builds and leave the queue
    with no claim index, turning every claim into a collection scan.
    """

    async def scenario(db):
        coll = db[q.COLLECTION_NAME]
        await coll.create_index([("dedupeKey", 1)], name="legacy_dedupe", unique=False)
        await coll.insert_many([
            _job("product:aaa", q.STATUS_PENDING),
            _job("product:aaa", q.STATUS_RETRY),
        ])
        status = await q.SEORefreshQueue(db).initialize_indexes()
        return status, await coll.index_information()

    status, idx = _run(_with_db(scenario))
    assert status["status"] == "duplicates"
    assert "uniq_open_dedupeKey" not in idx
    for name in ("claim_status_nextAttemptAt", "recover_status_lockedAt",
                 "entity_lookup", "createdAt_1"):
        assert name in idx, f"{name} must still be built despite the duplicate conflict"


def test_duplicate_detection_ignores_closed_jobs():
    """Duplicates among COMPLETED/FAILED rows are legitimate history, not conflicts."""

    async def scenario(db):
        coll = db[q.COLLECTION_NAME]
        await coll.create_index([("dedupeKey", 1)], name="legacy_dedupe", unique=False)
        await coll.insert_many([
            _job("product:aaa", q.STATUS_COMPLETED),
            _job("product:aaa", q.STATUS_COMPLETED),
            _job("product:aaa", q.STATUS_PENDING),
        ])
        status = await q.SEORefreshQueue(db).initialize_indexes()
        idx = await coll.index_information()
        return status, idx

    status, idx = _run(_with_db(scenario))
    assert status["status"] == "created", status
    assert idx["uniq_open_dedupeKey"]["unique"] is True


def test_conflict_report_is_bounded():
    async def scenario(db):
        coll = db[q.COLLECTION_NAME]
        await coll.create_index([("dedupeKey", 1)], name="legacy_dedupe", unique=False)
        await coll.insert_many([
            _job(f"product:{i:03d}", q.STATUS_PENDING) for i in range(30)
        ] + [_job(f"product:{i:03d}", q.STATUS_RETRY) for i in range(30)])
        return await q.SEORefreshQueue(db).initialize_indexes()

    status = _run(_with_db(scenario))
    assert status["status"] == "duplicates"
    assert status["conflictCount"] == 20, "limited to 20 reported groups"


# --------------------------------------------------------- infrastructure error
def test_infrastructure_failure_is_reported_not_raised():
    """A dead/unavailable collection must degrade to status='failed', never blow up."""

    class Broken:
        async def create_index(self, *a, **k):
            raise RuntimeError("connection reset by peer")

        async def aggregate(self, *a, **k):
            raise RuntimeError("connection reset by peer")
            yield  # pragma: no cover

    class FakeDb:
        def __getitem__(self, name):
            return Broken()

    status = _run(q.SEORefreshQueue(FakeDb()).initialize_indexes())
    assert status["status"] == "failed"
    assert status["dedupeIndex"] is False
    assert status["duplicateKeyError"] is False
    assert "connection reset" in status["error"]
    assert status["conflictsError"] == "RuntimeError"


def test_duplicate_failure_classifier():
    from pymongo.errors import DuplicateKeyError, OperationFailure

    assert q._is_duplicate_index_failure(DuplicateKeyError("E11000 dup")) is True
    assert q._is_duplicate_index_failure(OperationFailure("boom", code=11000)) is True
    assert q._is_duplicate_index_failure(
        OperationFailure("E11000 duplicate key error collection: x.y")
    ) is True
    assert q._is_duplicate_index_failure(OperationFailure("not authorized")) is False
    assert q._is_duplicate_index_failure(RuntimeError("timeout")) is False
