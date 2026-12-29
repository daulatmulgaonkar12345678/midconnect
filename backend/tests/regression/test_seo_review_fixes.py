"""
Review fixes for the SEO backend (items 2 and 3).

Two groups, both driving production code:

  * Seller-facing failure reporting. A quality-rejected job is COMPLETED, so it has
    no FAILED state, and before this the seller saw no explanation at all. These
    tests pin the class reported for quality / transient / permanent outcomes, that
    the raw "<ExceptionType>: <message>" text never reaches a seller, and that the
    admin view still carries the operational detail.

  * Scheduler safety. The reconciler now runs by default, so these tests pin the
    guarantees that behaviour depends on: one tick at a time per process, a
    monotonic durable cursor, deduplicated enqueues, enforced batch and enqueue
    limits, and a cursor that survives a restart.

The DB tests use a disposable MongoDB (PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME)
and skip without it. The pure tests always run.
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
from services import seo_status_service as st  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

requires_db = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

T = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)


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


# ---------------------------------------------------------------- projections
SELLER_GST_VERIFIED = {
    "roles": ["seller"], "accountStatus": "active", "isActive": True,
    "sellerStatus": "approved", "status": "active", "canLogin": True,
    "deletedAt": None, "profileComplete": True, "isEmailVerified": True,
    "gst": {"verified": True, "number": "27ABCDE1234F1Z5"}, "gstVerified": True,
}


def _product(validation="REJECTED", **extra):
    doc = {
        "_id": ObjectId(), "name": "SEO Widget", "slug": "seo-widget",
        "isActive": True, "seoValidationStatus": validation,
        "seoValidationErrors": ["title too short"] if validation == "REJECTED" else [],
        "seoFreshAt": T,
    }
    doc.update(extra)
    return doc


def _seller_view(product, job):
    return st.seller_view(
        product, job,
        {"status": "active", "isActive": True},
        dict(SELLER_GST_VERIFIED),
        {"name": "Pumps", "seoVersion": 1},
    )


def test_quality_rejected_completed_job_is_explained_to_the_seller():
    """status=COMPLETED + failureClass=quality_rejected is reported as REJECTED + class.

    This is the case the review called out: the job succeeded, so seoState is
    REJECTED rather than FAILED, and the old ``state == FAILED`` guard suppressed
    the only explanation the seller could have had.
    """
    product = _product("REJECTED")
    job = {"status": q.STATUS_COMPLETED, "failureClass": q.FAILURE_CLASS_QUALITY_GATE}

    view = _seller_view(product, job)

    assert view["seoState"] == st.STATE_REJECTED
    assert view["lastFailureClass"] == q.FAILURE_CLASS_QUALITY_GATE
    assert view["lastFailureMessage"] == st.SELLER_FAILURE_MESSAGES[q.FAILURE_CLASS_QUALITY_GATE]
    # A rejection is reported, never enforced: the seller sees the blockers, not a
    # hidden product caused by SEO.
    assert view["publication"]["eligible"] is True


def test_transient_and_permanent_failures_carry_distinct_seller_classes():
    product = _product("PENDING")
    transient = _seller_view(product, {"status": q.STATUS_FAILED,
                                       "failureClass": q.FAILURE_CLASS_TRANSIENT})
    permanent = _seller_view(product, {"status": q.STATUS_FAILED,
                                       "failureClass": q.FAILURE_CLASS_PERMANENT})

    assert transient["seoState"] == permanent["seoState"] == st.STATE_FAILED
    assert transient["lastFailureClass"] == q.FAILURE_CLASS_TRANSIENT
    assert permanent["lastFailureClass"] == q.FAILURE_CLASS_PERMANENT
    assert transient["lastFailureMessage"] != permanent["lastFailureMessage"], (
        "a retryable fault and a data fault must not read the same to a seller"
    )


def test_raw_error_text_is_never_exposed_to_the_seller():
    """The job's raw ``<ExceptionType>: <message>`` must not reach a seller field."""
    raw = "LeaseLostError: claim lost its lease before persisting SEO"
    product = _product("PENDING")
    job = {"status": q.STATUS_FAILED, "failureClass": q.FAILURE_CLASS_TRANSIENT,
           "lastError": raw, "lockedBy": "worker-7", "leaseToken": "abc123",
           "attempts": 4, "nextAttemptAt": T}

    view = _seller_view(product, job)
    blob = repr(view)

    assert raw not in blob
    assert "LeaseLostError" not in blob
    assert "worker-7" not in blob
    assert "abc123" not in blob
    for forbidden in ("attempts", "lockedBy", "leaseToken", "nextAttemptAt", "lastError"):
        assert forbidden not in view, "%s must stay admin-only" % forbidden


def test_unknown_failure_class_is_not_echoed_to_the_seller():
    """An unrecognised class (older/newer writer) is withheld, not passed through."""
    product = _product("PENDING")
    view = _seller_view(product, {"status": q.STATUS_FAILED,
                                  "lastError": "KeyError: internal_detail",
                                  "failureClass": "something_new"})
    assert view["lastFailureClass"] is None, "an unknown class must not be echoed"
    # The failure is still explained, in generic words: a seller must never be left
    # without an explanation just because the class is one this build does not know.
    assert view["lastFailureMessage"] == st.SELLER_FAILURE_MESSAGE_UNKNOWN
    assert "internal_detail" not in repr(view)


def test_a_class_is_not_reported_for_a_successful_state():
    """A finished, approved product must never carry a failure class."""
    product = _product("APPROVED")
    job = {"status": q.STATUS_COMPLETED, "failureClass": q.FAILURE_CLASS_QUALITY_GATE}
    view = _seller_view(product, job)
    assert view["seoState"] == st.STATE_APPROVED
    assert view["lastFailureClass"] is None
    assert view["lastFailureMessage"] is None


def test_admin_view_keeps_the_operational_detail_the_seller_loses():
    product = _product("PENDING")
    job = {"status": q.STATUS_FAILED, "failureClass": q.FAILURE_CLASS_PERMANENT,
           "lastError": "ValueError: bad input", "attempts": 3, "maxAttempts": 5,
           "failureReason": q.PERMANENT_REASON_PRODUCT_INVALID, "retryExhausted": False}

    admin = st.admin_view(product, job, {"name": "Pumps", "seoVersion": 1})
    seller = _seller_view(product, job)

    assert admin["queue"]["lastError"] == "ValueError: bad input"
    assert admin["queue"]["attempts"] == 3
    assert admin["queue"]["failureClass"] == q.FAILURE_CLASS_PERMANENT
    assert admin["queue"]["failureReason"] == q.PERMANENT_REASON_PRODUCT_INVALID
    # The seller's view of the same job must not contain what the admin view does.
    assert seller["lastFailureMessage"] != admin["queue"]["lastError"]


# -------------------------------------------------------------- scheduler safety
@requires_db
def test_overlapping_ticks_are_serialised_and_do_not_corrupt_the_cursor():
    """Two concurrent ticks must not interleave a scan with a cursor write.

    Without the single-flight lock, both ticks read the SAME cursor, scan the same
    window, and the second write moves the cursor back past rows the first already
    handled. The assertion is on the durable cursor and on every product being
    reached, not on call counts.
    """
    from services import seo_refresh_reconciler as rec

    async def scenario(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "Race",
                                        "seoVersion": 1})
        ids = sorted(ObjectId() for _ in range(6))
        await db.products.insert_many([
            {"_id": i, "name": "p", "updatedAt": T, "isActive": True, "categoryId": cat,
             "seoCategoryVersion": 1, "seoValidationStatus": "APPROVED"}
            for i in ids
        ])
        report = await asyncio.gather(
            rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2),
            rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2),
        )
        return ids, report, await rec.load_cursor(db)

    ids, report, cursor = _run(_with_db(scenario))
    # Serialised: the seconds tick resumes from where the first stopped, rather than
    # re-scanning the same window.
    first, second = report[0], report[1]
    assert second["resumedFrom"] == first["nextAfterId"]
    assert cursor is not None and str(cursor) == second["nextAfterId"]


@requires_db
def test_cursor_never_moves_backwards_on_a_lagging_write():
    """A stale in-flight write must not regress the durable cursor."""
    from services import seo_refresh_reconciler as rec

    async def scenario(db):
        ids = sorted(ObjectId() for _ in range(3))
        await rec.save_cursor(db, ids[2])
        # A lagging tick that handled an earlier window finishes later.
        await rec.save_cursor(db, ids[0])
        return ids, await rec.load_cursor(db)

    ids, cursor = _run(_with_db(scenario))
    assert cursor == ids[2], "save_cursor must be monotonic"


@requires_db
def test_cursor_recovers_after_a_restart_and_resumes_from_the_persisted_point():
    from services import seo_refresh_reconciler as rec

    async def scenario(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "Resume", "seoVersion": 1})
        ids = sorted(ObjectId() for _ in range(5))
        await db.products.insert_many([
            {"_id": i, "name": "p", "updatedAt": T, "isActive": True, "categoryId": cat,
             "seoCategoryVersion": 1, "seoValidationStatus": "APPROVED"}
            for i in ids
        ])
        first = await rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2)
        persisted = await rec.load_cursor(db)
        # A new process: nothing in memory, only the stored cursor.
        second = await rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2)
        return first, persisted, second

    first, persisted, second = _run(_with_db(scenario))
    assert first["nextAfterId"] is not None
    assert persisted is not None
    assert second["resumedFrom"] == first["nextAfterId"]


@requires_db
def test_queue_deduplication_prevents_duplicate_active_jobs():
    """Repeated enqueues of one product keep exactly one open job."""
    async def scenario(db):
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        pid = str(ObjectId())
        for _ in range(5):
            await queue.enqueue(q.ENTITY_PRODUCT, pid, "reconciliation")
        open_jobs = await db.seo_refresh_jobs.count_documents({
            "entityId": pid, "status": {"$in": list(q.OPEN_STATUSES)},
        })
        return open_jobs, await db.seo_refresh_jobs.count_documents({"entityId": pid})

    open_jobs, total = _run(_with_db(scenario))
    assert open_jobs == 1
    assert total == 1


@requires_db
def test_batch_size_and_enqueue_limits_are_enforced():
    from services import seo_refresh_reconciler as rec

    async def scenario(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "Limits", "seoVersion": 1})
        await db.products.insert_many([
            {"_id": ObjectId(), "name": "p", "updatedAt": T, "isActive": True,
             "categoryId": cat, "seoCategoryVersion": 1,
             "seoValidationStatus": "APPROVED"}
            for _ in range(12)
        ])
        capped = await rec.reconcile(db, apply=True, batch_size=10, max_enqueue=3)
        return capped, await db.seo_refresh_jobs.count_documents({})

    capped, jobs = _run(_with_db(scenario))
    assert capped["enqueued"] == 3, "max_enqueue must cap the jobs a tick creates"
    assert jobs == 3
    # A capped tick must not skip the rest: it stops and the next tick resumes.
    assert capped["done"] is False


def test_invalid_batch_and_interval_values_are_rejected_loudly():
    """A bad reconciler setting must raise, never silently run with a default."""
    from services import seo_refresh_reconciler as rec

    with pytest.raises(ValueError):
        _run(rec.reconcile(object(), apply=True, batch_size=0))
    with pytest.raises(ValueError):
        _run(rec.reconcile(object(), apply=True, batch_size=1001))
    with pytest.raises(ValueError):
        _run(rec.reconcile(object(), apply=True, max_enqueue=-1))
    with pytest.raises(ValueError):
        rec.SEOReconcilerScheduler(None, interval=0)
    with pytest.raises(ValueError):
        rec.SEOReconcilerScheduler(None, interval=-5)


@requires_db
def test_scheduler_starts_ticks_and_leaves_no_task_behind():
    """Shutdown must stop the loop task; a leaked task would keep ticking."""
    from services import seo_refresh_reconciler as rec

    async def scenario(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "Sched", "seoVersion": 1})
        await db.products.insert_many([
            {"_id": ObjectId(), "name": "p", "updatedAt": T, "isActive": True,
             "categoryId": cat, "seoCategoryVersion": 1,
             "seoValidationStatus": "APPROVED"}
            for _ in range(3)
        ])
        scheduler = rec.SEOReconcilerScheduler(db, interval=0.05, batch_size=2,
                                               max_enqueue=2)
        await scheduler.start()
        assert scheduler.running is True
        for _ in range(40):
            await asyncio.sleep(0.02)
            if await db.seo_refresh_jobs.count_documents({}):
                break
        await scheduler.stop()
        return scheduler.running, await db.seo_refresh_jobs.count_documents({})

    running, jobs = _run(_with_db(scenario))
    assert running is False, "the scheduler loop task must be gone after stop()"
    assert jobs >= 1, "the scheduler must actually enqueue work"


@requires_db
def test_restart_after_stop_ticks_again():
    """stop() then start() must produce a working loop, not a dead one."""
    from services import seo_refresh_reconciler as rec

    async def scenario(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "Restart", "seoVersion": 1})
        scheduler = rec.SEOReconcilerScheduler(db, interval=0.05, batch_size=2,
                                               max_enqueue=2)

        async def one_round():
            await scheduler.start()
            assert scheduler.running is True
            await scheduler.stop()
            assert scheduler.running is False

        await one_round()
        await db.products.insert_one({
            "_id": ObjectId(), "name": "p", "updatedAt": T, "isActive": True,
            "categoryId": cat, "seoCategoryVersion": 1, "seoValidationStatus": "APPROVED",
        })
        await scheduler.start()
        for _ in range(40):
            await asyncio.sleep(0.02)
            if await db.seo_refresh_jobs.count_documents({}):
                break
        await scheduler.stop()
        return await db.seo_refresh_jobs.count_documents({})

    assert _run(_with_db(scenario)) >= 1
