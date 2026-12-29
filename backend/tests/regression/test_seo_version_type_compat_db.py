"""
D2 / D3 hardening — disposable MongoDB only.

D2: a stored ``seoVersion`` may be a number (int/double) or a numeric string,
because version stamps are written by more than one code path and legacy documents
predate the numeric contract. MongoDB ``$lt`` sorts by BSON type rank BEFORE value,
so every string sorts above every number: a product holding ``"1"`` was never
``< SEO_VERSION`` and was silently stranded, forever. The reconciler now compares a
``$convert``-normalised numeric view with explicit ``onError``/``onNull``.

D3: permanent failures, transient failures and quality-gate rejections are recorded
distinctly (``failureClass``), and the retry policy itself is unchanged.

Every test drives the REAL reconciler, the REAL queue and the REAL worker.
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

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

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


@pytest.fixture
def deployed_version(monkeypatch):
    """Deploy a chosen SEO_VERSION by patching its single owner (seo_service)."""
    def deploy(version):
        import services.seo_service as seo_service
        monkeypatch.setattr(seo_service, "SEO_VERSION", version)
        return version
    return deploy


async def _category(db, name="Pumps", seo_version=1):
    cat_id = ObjectId()
    await db.categories.insert_one({"_id": cat_id, "name": name, "seoVersion": seo_version})
    return cat_id


async def _product(db, cat_id, *, name="Industrial Pump", **extra):
    """A fully fresh, APPROVED product: only the version fields can make it stale."""
    doc = {
        "_id": ObjectId(), "name": name, "slug": "p-" + uuid.uuid4().hex[:8],
        "isActive": True, "categoryId": cat_id, "updatedAt": T, "seoFreshAt": T,
        "seoValidationStatus": "APPROVED", "seoCategoryVersion": 1,
    }
    doc.update(extra)
    await db.products.insert_one(doc)
    return doc["_id"]


async def _enqueued(db):
    rows = await db.seo_refresh_jobs.find(
        {"status": {"$in": ["PENDING", "RETRY", "PROCESSING"]}}, {"dedupeKey": 1}
    ).to_list(None)
    return {r["dedupeKey"].split(":", 1)[1] for r in rows}


# ===========================================================================
# D2 — non-numeric seoVersion compatibility (``"1"`` repaired, ``"8"`` respected)
# ===========================================================================
def test_string_version_one_is_treated_as_outdated(deployed_version):
    """D2 BEFORE: a string "1" sorted above the number 8 and was never queued."""
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(db, cat, seoVersion="1", seoAttemptedVersion="1")
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), prod

    report, queued, prod = _run(_with_db(scenario))
    assert report["enqueued"] == 1, "a numeric string below the deployed version must migrate"
    assert queued == {str(prod)}


def test_string_version_eight_is_not_treated_as_outdated(deployed_version):
    """D2: "8" is the deployed version, not an outdated one."""
    deployed_version(8)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(db, cat, seoVersion="8", seoAttemptedVersion="8")
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), prod

    report, queued, prod = _run(_with_db(scenario))
    assert report["enqueued"] == 0
    assert queued == set()


def test_invalid_string_version_is_handled_safely(deployed_version):
    """A malformed version must not fail the query; it is treated as never versioned."""
    deployed_version(8)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(db, cat, seoVersion="not-a-version", seoAttemptedVersion="??")
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), prod

    report, queued, prod = _run(_with_db(scenario))
    assert report["enqueued"] == 1, "an unparseable version is fail-closed: never migrated"
    assert queued == {str(prod)}


def test_null_version_is_treated_as_never_versioned(deployed_version):
    deployed_version(8)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(db, cat, seoVersion=None, seoAttemptedVersion=None)
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), prod

    report, queued, prod = _run(_with_db(scenario))
    assert report["enqueued"] == 1
    assert queued == {str(prod)}


def test_missing_version_is_treated_as_never_versioned(deployed_version):
    """Legacy behaviour retained: absent fields still migrate."""
    deployed_version(8)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(db, cat)  # no seoVersion / seoAttemptedVersion at all
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), prod

    report, queued, prod = _run(_with_db(scenario))
    assert report["enqueued"] == 1
    assert queued == {str(prod)}


def test_decimal_numeric_version_is_compared_by_value(deployed_version):
    """A floating-point stamp below the deployed version is outdated."""
    deployed_version(8)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        below = await _product(db, cat, seoVersion=2.5, seoAttemptedVersion=2.5)
        equal = await _product(db, cat, seoVersion=8.0, seoAttemptedVersion=8.0)
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), below, equal

    report, queued, below, equal = _run(_with_db(scenario))
    assert queued == {str(below)}, "a decimal below the version must migrate; 8.0 must not"
    assert report["enqueued"] == 1


def test_future_version_is_never_treated_as_outdated(deployed_version):
    """A version above the deployed one (a rollback) is not outdated."""
    deployed_version(8)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(db, cat, seoVersion=99, seoAttemptedVersion=99)
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), prod

    report, queued, prod = _run(_with_db(scenario))
    assert report["enqueued"] == 0
    assert queued == set()


def test_string_version_product_is_actually_regenerated_by_the_worker(deployed_version):
    """D2 end to end: the queued string-version product is regenerated, not skipped.

    ``should_regenerate_seo`` compares the stored version in Python, where a string
    against an int raises TypeError, so this pins the worker-side normalisation too.
    """
    deployed_version(8)

    async def scenario(db):
        from services import seo_refresh_worker as w
        cat = await _category(db)
        prod = await _product(
            db, cat, name="Industrial Centrifugal Water Pump",
            seoVersion="1", seoAttemptedVersion="1",
        )
        summary = await w.process_product_job(db, {"entityId": str(prod), "sourceUpdatedAt": None})
        return summary, await db.products.find_one({"_id": prod})

    summary, doc = _run(_with_db(scenario))
    assert summary["regenerated"] is True
    assert doc["seoVersion"] == 8, "an approved migration advances the numeric version"
    assert doc["seoAttemptedVersion"] == 8


def test_reconciliation_never_rewrites_version_types(deployed_version):
    """D2: the fix is read-only. A string stamp stays a string on the document."""
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(db, cat, seoVersion="1", seoAttemptedVersion="1")
        await rec.reconcile(db, apply=True)  # enqueues only; no product write
        return await db.products.find_one({"_id": prod})

    doc = _run(_with_db(scenario))
    assert doc["seoVersion"] == "1", "reconciliation must not normalise product documents"
    assert doc["seoAttemptedVersion"] == "1"


# ===========================================================================
# D2 — the pure Python normaliser used by should_regenerate_seo
# ===========================================================================
def test_seo_version_number_accepts_every_stored_shape():
    from services.seo_service import seo_version_number as f

    assert f(1) == 1.0
    assert f(8) == 8.0
    assert f("1") == 1.0
    assert f(" 8 ") == 8.0
    assert f(2.5) == 2.5
    assert f(None) == 0.0
    assert f("not-a-version") == 0.0
    assert f("") == 0.0
    assert f([]) == 0.0
    assert f({}) == 0.0
    assert f(True) == 0.0, "a bool must not read as version 1"


def test_seo_version_number_rejects_every_unusable_shape():
    """D4: NaN, infinities, negatives, bools and unsupported types all read as 0.0.

    Each case is a value that previously slipped through as itself (NaN, inf,
    -3, True) or was already handled. 0.0 is the fail-closed "never versioned"
    state, so the product is migrated rather than stranded.
    """
    from services.seo_service import seo_version_number as f

    # Non-finite strings. float() parses these to NaN/Inf; the gate must not.
    assert f("nan") == 0.0
    assert f("NaN") == 0.0
    assert f("NAN") == 0.0
    assert f("inf") == 0.0
    assert f("Inf") == 0.0
    assert f("infinity") == 0.0
    assert f("-inf") == 0.0
    assert f("-Infinity") == 0.0
    assert f("1e999") == 0.0, "a float that overflows to inf is not a version"

    # Non-finite floats.
    assert f(float("nan")) == 0.0
    assert f(float("inf")) == 0.0
    assert f(float("-inf")) == 0.0

    # Negative versions are nonsense, not merely old.
    assert f(-3) == 0.0
    assert f(-0.5) == 0.0
    assert f("-3") == 0.0

    # Booleans are ints in Python; they must never read as version 1 / 0.
    assert f(True) == 0.0
    assert f(False) == 0.0

    # Missing, null, malformed, unsupported.
    assert f(None) == 0.0
    assert f("") == 0.0
    assert f("   ") == 0.0
    assert f("abc") == 0.0
    assert f("8 versions") == 0.0
    assert f("v8") == 0.0
    assert f([]) == 0.0
    assert f({}) == 0.0
    assert f(()) == 0.0
    assert f(object()) == 0.0

    # Valid shapes still convert.
    assert f(0) == 0.0
    assert f(1) == 1.0
    assert f(8) == 8.0
    assert f(8.0) == 8.0
    assert f(2.5) == 2.5
    assert f("1") == 1.0
    assert f(" 8 ") == 8.0
    assert f("8.0") == 8.0
    assert f("1e1") == 10.0
    assert f("+4") == 4.0
    assert f(".5") == 0.5


def test_seo_version_number_rejects_strings_python_accepts_but_bson_does_not():
    """Python's float() is looser than MongoDB's $convert; the gate must agree.

    ``float("1_0")`` is 10.0 in Python and an error in BSON, so an unguarded
    conversion would let the worker and the reconciler disagree about the same
    document. ASCII-only digits and no underscores closes the gap.
    """
    from services.seo_service import seo_version_number as f

    assert f("1_0") == 0.0
    assert f("\u06f1\u06f0") == 0.0, "non-ASCII digits are not a BSON number"
    assert f("1,5") == 0.0


def test_python_and_mongodb_agree_on_every_version_shape():
    """The Python gate and the reconciler's aggregation must read a value identically.

    This is the parity the review asked for: the SAME value table is written to a
    product and read back through the real ``_version_number_expr`` projection, then
    compared with the real ``seo_version_number``. A drift means a product the worker
    believes is current while the reconciler re-queues it forever, or the reverse.
    """
    from services.seo_service import seo_version_number
    from services.seo_refresh_reconciler import _version_number_expr

    values = [
        None, "nan", "NaN", "inf", "Infinity", "-inf", "-Infinity", "1", " 1 ", "1 ",
        "1.5", "-3", "-0.5", "", "   ", "abc", "abc  ", "1_0", "1e3", "1e309", "+1",
        ".5", "5.", "0", "00", "\t1\n", "1,5", "\u06f1", True, False,
        0, 1, 1.5, -3, 8, 9, float("nan"), float("inf"), float("-inf"),
        [1], {"a": 1}, "8.0",
    ]
    doc_id = ObjectId()

    async def scenario(db):
        await db.products.insert_one({"_id": doc_id, "name": "parity"})
        rows = []
        for value in values:
            await db.products.update_one({"_id": doc_id}, {"$set": {"seoVersion": value}})
            doc = await db.products.find_one(
                {"_id": doc_id}, {"n": _version_number_expr("seoVersion")}
            )
            rows.append((value, doc["n"], seo_version_number(value)))
        return rows

    rows = _run(_with_db(scenario))
    mismatched = [
        (v, mongo_value, python_value)
        for v, mongo_value, python_value in rows
        if mongo_value != python_value
    ]
    assert not mismatched, "Python and MongoDB disagree on: %r" % (mismatched,)


def test_non_finite_and_boolean_versions_are_migrated_not_stranded():
    """A NaN, infinite or boolean stamp must be re-queued instead of disappearing.

    Before D4 a bare ``$convert`` turned ``"nan"``/``"inf"`` into NaN/Infinity,
    which compare False against everything, so ``$lt`` was never true and the
    product was never migrated. ``true`` became 1.0, indistinguishable from a real
    version-1 stamp. Each of these must now count as unversioned at SEO_VERSION 1.
    """
    import services.seo_service as seo_service

    async def scenario(db, value):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        await db.products.insert_one({
            "_id": ObjectId(), "name": "Odd Version", "isActive": True,
            "categoryId": cat, "seoVersion": value, "seoAttemptedVersion": value,
            "seoValidationStatus": "APPROVED", "seoFreshAt": T,
        })
        return await rec.reconcile(db, apply=False)

    original = seo_service.SEO_VERSION
    try:
        # Deploy SEO_VERSION 1: only the VERSION FIELD can make this product stale,
        # so a wrong reading of the field is visible as stale == 0.
        seo_service.SEO_VERSION = 1
        for value in ("nan", "inf", "-inf", float("nan"), float("inf"), float("-inf"), True):
            report = _run(_with_db(lambda db, v=value: scenario(db, v)))
            assert report["stale"] == 1, "%r must count as unversioned" % (value,)
    finally:
        seo_service.SEO_VERSION = original


def test_should_regenerate_seo_never_raises_on_a_string_version(deployed_version):
    """D2 BEFORE: ``"1" < 8`` raised TypeError inside the worker."""
    deployed_version(8)
    from services.seo_service import seo_service

    product = {"name": "Industrial Pump", "seoVersion": "1", "seoTitle": "x" * 60}
    assert seo_service.should_regenerate_seo(product) is True


# ===========================================================================
# D1 / D3 — rejected products stay outdated but are conditionally retryable
# ===========================================================================
def test_rejected_product_is_not_re_enqueued_every_tick(deployed_version):
    deployed_version(8)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(
            db, cat, seoVersion=1, seoAttemptedVersion=8, seoValidationStatus="REJECTED",
        )
        first = await rec.reconcile(db, apply=True)
        for _ in range(3):
            later = await rec.reconcile(db, apply=True)
            assert later["enqueued"] == 0, "a rejected product must not churn every tick"
        return first, prod

    first, prod = _run(_with_db(scenario))
    assert first["enqueued"] == 0


def test_rejected_string_version_product_is_also_suppressed(deployed_version):
    """D2 + D1: the string form must not defeat the attempted-version suppression."""
    deployed_version(8)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(
            db, cat, seoVersion="1", seoAttemptedVersion="8", seoValidationStatus="REJECTED",
        )
        return await rec.reconcile(db, apply=True)

    report = _run(_with_db(scenario))
    assert report["enqueued"] == 0


def test_a_newer_version_after_rejection_makes_it_eligible_again(deployed_version):
    deployed_version(9)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(
            db, cat, seoVersion="1", seoAttemptedVersion="8", seoValidationStatus="REJECTED",
        )
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), prod

    report, queued, prod = _run(_with_db(scenario))
    assert report["enqueued"] == 1
    assert queued == {str(prod)}


# ===========================================================================
# D3 — failure classification
# ===========================================================================
def test_missing_product_is_a_permanent_failure_with_a_reason():
    async def scenario(db):
        from services import seo_refresh_queue as q
        from services import seo_refresh_worker as w
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        gone = ObjectId()
        await queue.enqueue(q.ENTITY_PRODUCT, str(gone), "product_updated")
        worker = w.SEORefreshWorker(db, worker_id="t-d3-1")
        outcome = await worker.run_once()
        job = await db.seo_refresh_jobs.find_one({"dedupeKey": q.dedupe_key(q.ENTITY_PRODUCT, str(gone))})
        return outcome, job

    outcome, job = _run(_with_db(scenario))
    from services import seo_refresh_queue as q

    assert outcome == q.STATUS_FAILED
    assert job["failureClass"] == q.FAILURE_CLASS_PERMANENT
    assert job["failureReason"] == q.PERMANENT_REASON_PRODUCT_MISSING
    assert job["nextAttemptAt"] is None, "a permanent failure is never rescheduled"
    assert job["failedAt"] is not None


def test_not_found_is_permanent_after_one_attempt():
    """A deleted product must not burn the retry budget."""
    async def scenario(db):
        from services import seo_refresh_queue as q
        from services import seo_refresh_worker as w
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        gone = ObjectId()
        await queue.enqueue(q.ENTITY_PRODUCT, str(gone), "product_updated", max_attempts=5)
        worker = w.SEORefreshWorker(db, worker_id="t-d3-2")
        await worker.run_once()
        return await db.seo_refresh_jobs.find_one(
            {"dedupeKey": q.dedupe_key(q.ENTITY_PRODUCT, str(gone))})

    job = _run(_with_db(scenario))
    assert job["attempts"] == 1, "permanent failures are not retried"


def test_malformed_product_id_is_classified_permanent():
    async def scenario(db):
        from services import seo_refresh_queue as q
        from services import seo_refresh_worker as w
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        await queue.enqueue(q.ENTITY_PRODUCT, "not-an-object-id", "product_updated")
        worker = w.SEORefreshWorker(db, worker_id="t-d3-3")
        outcome = await worker.run_once()
        job = await db.seo_refresh_jobs.find_one(
            {"dedupeKey": q.dedupe_key(q.ENTITY_PRODUCT, "not-an-object-id")})
        return outcome, job

    outcome, job = _run(_with_db(scenario))
    from services import seo_refresh_queue as q

    assert outcome == q.STATUS_FAILED
    assert job["failureClass"] == q.FAILURE_CLASS_PERMANENT
    assert job["failureReason"] == q.PERMANENT_REASON_PRODUCT_INVALID


def test_transient_failure_keeps_the_bounded_retry_policy(monkeypatch):
    """A real infrastructure error is still RETRY with the unchanged backoff."""
    async def scenario(db):
        from services import seo_refresh_queue as q
        from services import seo_refresh_worker as w
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        cat = await _category(db)
        prod = await _product(db, cat, name="Industrial Pump")

        import services.seo_refresh_worker as worker_mod

        async def boom(*_a, **_k):
            raise RuntimeError("connection reset by peer")

        monkeypatch.setattr(worker_mod, "process_product_job", boom)
        await queue.enqueue(q.ENTITY_PRODUCT, str(prod), "product_updated")
        worker = w.SEORefreshWorker(db, worker_id="t-d3-4")
        outcome = await worker.run_once()
        job = await db.seo_refresh_jobs.find_one(
            {"dedupeKey": q.dedupe_key(q.ENTITY_PRODUCT, str(prod))})
        return outcome, job

    outcome, job = _run(_with_db(scenario))
    from services import seo_refresh_queue as q

    assert outcome == q.STATUS_RETRY
    assert job["failureClass"] == q.FAILURE_CLASS_TRANSIENT
    assert job["nextAttemptAt"] is not None
    assert job["retryExhausted"] is False


def test_transient_failure_is_terminal_at_max_attempts():
    async def scenario(db):
        from services import seo_refresh_queue as q
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        cat = await _category(db)
        prod = await _product(db, cat)
        await queue.enqueue(q.ENTITY_PRODUCT, str(prod), "product_updated", max_attempts=1)
        job = await queue.claim_next("t-d3-5")
        outcome = await queue.fail_retryable(job, RuntimeError("db down"))
        stored = await db.seo_refresh_jobs.find_one({"_id": job["_id"]})
        return outcome, stored

    outcome, stored = _run(_with_db(scenario))
    from services import seo_refresh_queue as q

    assert outcome == q.STATUS_FAILED
    assert stored["failureClass"] == q.FAILURE_CLASS_TRANSIENT
    assert stored["retryExhausted"] is True


def test_quality_rejection_is_recorded_as_its_own_class(deployed_version):
    """A rejected generation COMPLETES the job, and is classified quality_rejected."""
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_queue as q
        from services import seo_refresh_worker as w
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        cat = await _category(db)
        # A placeholder name cannot produce approvable SEO: generation runs, the gate
        # rejects. That is a content outcome, not an infrastructure failure.
        prod = await _product(db, cat, name="test", seoVersion=1)
        await queue.enqueue(q.ENTITY_PRODUCT, str(prod), "product_updated")
        worker = w.SEORefreshWorker(db, worker_id="t-d3-6")
        outcome = await worker.run_once()
        job = await db.seo_refresh_jobs.find_one(
            {"dedupeKey": q.dedupe_key(q.ENTITY_PRODUCT, str(prod))})
        doc = await db.products.find_one({"_id": prod})
        return outcome, job, doc

    outcome, job, doc = _run(_with_db(scenario))
    from services import seo_refresh_queue as q

    assert outcome == q.STATUS_COMPLETED, "a quality rejection is not a job failure"
    assert job["failureClass"] == q.FAILURE_CLASS_QUALITY_GATE
    assert job["outcome"] == "QUALITY_REJECTED"
    assert doc["seoValidationStatus"] == "REJECTED"
    assert doc["seoVersion"] == 1, "a rejected generation must not advance seoVersion"
    assert doc["seoAttemptedVersion"] == 2, "the attempted version is still recorded"


def test_soft_deleted_product_is_closed_without_creating_jobs(deployed_version):
    """D3: a soft-deleted product stops being selected and its job closes quietly."""
    deployed_version(8)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        from services import seo_refresh_queue as q
        from services import seo_refresh_worker as w
        cat = await _category(db)
        prod = await _product(db, cat, seoVersion=1, isDeleted=True)
        report = await rec.reconcile(db, apply=True)
        assert await _enqueued(db) == set(), "a soft-deleted product must not be enqueued"

        # A job that was already open when the product was deleted completes cleanly.
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        await queue.enqueue(q.ENTITY_PRODUCT, str(prod), "product_updated")
        worker = w.SEORefreshWorker(db, worker_id="t-d3-7")
        outcome = await worker.run_once()
        job = await db.seo_refresh_jobs.find_one(
            {"dedupeKey": q.dedupe_key(q.ENTITY_PRODUCT, str(prod))})
        return report, outcome, job

    report, outcome, job = _run(_with_db(scenario))
    from services import seo_refresh_queue as q

    assert report["enqueued"] == 0
    assert outcome == q.STATUS_COMPLETED
    assert job["outcome"] == "SOURCE_SOFT_DELETED"
    # The closure is classified as a soft delete, NOT as a missing product: the
    # document still exists, and conflating the two would mislabel a successful job.
    assert job["closureReason"] == q.CLOSURE_REASON_SOURCE_SOFT_DELETED
    assert job["closureReason"] != q.PERMANENT_REASON_PRODUCT_MISSING
    assert "failureClass" not in job, "a completed job must not carry a failure class"


def test_admin_view_exposes_the_failure_class():
    """The classification reaches the admin status view (read-only reporting)."""
    async def scenario(db):
        from services import seo_refresh_queue as q
        from services import seo_refresh_worker as w
        from services import seo_status_service as sss
        queue = q.SEORefreshQueue(db)
        await queue.ensure_indexes()
        gone = ObjectId()
        await queue.enqueue(q.ENTITY_PRODUCT, str(gone), "product_updated")
        await w.SEORefreshWorker(db, worker_id="t-d3-8").run_once()
        job = await db.seo_refresh_jobs.find_one(
            {"dedupeKey": q.dedupe_key(q.ENTITY_PRODUCT, str(gone))})
        product = {"_id": gone, "isActive": True}
        return sss.admin_view(product, job, None)

    view = _run(_with_db(scenario))
    from services import seo_refresh_queue as q

    assert view["queue"]["failureClass"] == q.FAILURE_CLASS_PERMANENT
    assert view["queue"]["failureReason"] == q.PERMANENT_REASON_PRODUCT_MISSING
