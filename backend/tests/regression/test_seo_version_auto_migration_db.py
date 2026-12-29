"""
Automatic version-driven SEO regeneration — disposable MongoDB only.

Raising the ONE authoritative ``SEO_VERSION`` (services/seo_service.py) must apply
itself: the reconciler finds every product whose applied SEO version is behind the
deployed version and enqueues it through the existing ``seo_refresh_jobs`` queue,
which the existing worker consumes. No script, no manual database update.

The version the tests "deploy" is injected by monkeypatching ``SEO_VERSION`` on its
owning module, because that is the single place a developer changes. Nothing here
writes the real constant.

Two independent facts are pinned:
  seoVersion          newest version whose generated SEO was APPROVED
  seoAttemptedVersion newest version we generated for, approved or not

Drives the REAL reconciler, REAL queue and REAL process_product_job.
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
    """Deploy a chosen SEO_VERSION by patching its single owner.

    ``seo_service.SEO_VERSION`` is the one authoritative constant. The reconciler
    reads it through ``_current_seo_version()`` and the worker imports it inside the
    job, so patching the owner reaches both without touching this module.
    """
    def deploy(version):
        import services.seo_service as seo_service
        monkeypatch.setattr(seo_service, "SEO_VERSION", version)
        return version
    return deploy


async def _category(db, name="Pumps", seo_version=1):
    cat_id = ObjectId()
    await db.categories.insert_one({"_id": cat_id, "name": name, "seoVersion": seo_version})
    return cat_id


async def _product(db, cat_id, *, name="Industrial Pump", seo_version=None, **extra):
    """A fully eligible product: healthy SEO markers, so only the version can make it stale."""
    doc = {
        "_id": ObjectId(), "name": name, "slug": "p-" + uuid.uuid4().hex[:8],
        "isActive": True, "categoryId": cat_id, "updatedAt": T, "seoFreshAt": T,
        "seoValidationStatus": "APPROVED", "seoCategoryVersion": 1,
    }
    if seo_version is not None:
        doc["seoVersion"] = seo_version
    doc.update(extra)
    await db.products.insert_one(doc)
    return doc["_id"]


async def _enqueued(db):
    """Product ids with an OPEN queue job (what a worker would still process)."""
    rows = await db.seo_refresh_jobs.find(
        {"status": {"$in": ["PENDING", "RETRY", "PROCESSING"]}}, {"dedupeKey": 1}
    ).to_list(None)
    return {r["dedupeKey"].split(":", 1)[1] for r in rows}


# ---------------------------------------------------------------------------
# 1 & 3. A raised version queues the outdated product, at the CURRENT version.
# ---------------------------------------------------------------------------
def test_v1_product_is_queued_when_v2_is_deployed(deployed_version):
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(db, cat, seo_version=1)
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), prod

    report, queued, prod = _run(_with_db(scenario))
    assert report["enqueued"] == 1
    assert queued == {str(prod)}


def test_v1_product_is_queued_for_v3_when_v3_is_deployed(deployed_version):
    """Jumping several versions queues the product once, for the deployed version."""
    deployed_version(3)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(db, cat, seo_version=1)
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), prod

    report, queued, prod = _run(_with_db(scenario))
    assert report["enqueued"] == 1, "one job per product, not one per skipped version"
    assert queued == {str(prod)}


# ---------------------------------------------------------------------------
# 2, 4, 10. A product already at the deployed version is never queued again.
# ---------------------------------------------------------------------------
def test_current_version_product_is_not_queued(deployed_version):
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        await _product(db, cat, seo_version=2, seoAttemptedVersion=2)
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db)

    report, queued = _run(_with_db(scenario))
    assert report["enqueued"] == 0
    assert queued == set()


def test_migrated_product_is_not_repeatedly_queued(deployed_version):
    """After a successful migration the product is no longer a candidate, run after run."""
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(db, cat, seo_version=1)
        first = await rec.reconcile(db, apply=True)
        # Drain: the worker's outcome is "generated, approved, stamped v2".
        await db.products.update_one(
            {"_id": prod},
            {"$set": {"seoVersion": 2, "seoAttemptedVersion": 2}},
        )
        await db.seo_refresh_jobs.update_many({}, {"$set": {"status": "COMPLETED"}})
        second = await rec.reconcile(db, apply=True)
        third = await rec.reconcile(db, apply=True)
        return first, second, third, await _enqueued(db)

    first, second, third, queued = _run(_with_db(scenario))
    assert first["enqueued"] == 1
    assert second["enqueued"] == 0, "a migrated product must not be queued again"
    assert third["enqueued"] == 0
    assert queued == set()


# ---------------------------------------------------------------------------
# 5. A product whose V2 text fails validation stays outdated and retryable,
#    but is not re-queued every tick at V2.
# ---------------------------------------------------------------------------
def test_rejected_product_stays_outdated_but_is_not_re_queued_at_same_version(deployed_version):
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        # Attempted v2 and the gate rejected it: seoVersion stayed at 1.
        prod = await _product(
            db, cat, seo_version=1, seoAttemptedVersion=2,
            seoValidationStatus="REJECTED",
        )
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), prod

    report, queued, prod = _run(_with_db(scenario))
    assert report["enqueued"] == 0, "a rejected product must not churn every tick"
    assert queued == set()


def test_rejected_product_is_retried_when_its_source_changes(deployed_version):
    """The retry path is the existing staleness rule, not a version loop."""
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(
            db, cat, seo_version=1, seoAttemptedVersion=2,
            seoValidationStatus="REJECTED",
        )
        # A real source edit moves updatedAt past seoFreshAt.
        await db.products.update_one(
            {"_id": prod},
            {"$set": {"updatedAt": datetime(2026, 12, 20, 13, 0, 0, tzinfo=timezone.utc)}},
        )
        report = await rec.reconcile(db, apply=True)
        return report, await _enqueued(db), prod

    report, queued, prod = _run(_with_db(scenario))
    assert report["enqueued"] == 1
    assert queued == {str(prod)}


def test_rejected_product_is_retried_when_a_newer_version_is_released(deployed_version):
    """A product rejected at v2 must be picked up again when v3 ships."""
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(
            db, cat, seo_version=1, seoAttemptedVersion=2,
            seoValidationStatus="REJECTED",
        )
        at_v2 = await rec.reconcile(db, apply=True)
        # Release v3 by changing the owner constant, exactly as a developer would.
        deployed_version(3)
        await db.seo_refresh_jobs.update_many({}, {"$set": {"status": "COMPLETED"}})
        at_v3 = await rec.reconcile(db, apply=True)
        return at_v2, at_v3, await _enqueued(db), prod

    at_v2, at_v3, queued, prod = _run(_with_db(scenario))
    assert at_v2["enqueued"] == 0, "already attempted at v2"
    assert at_v3["enqueued"] == 1, "a new version must retry it"
    assert queued == {str(prod)}


# ---------------------------------------------------------------------------
# 6, 7. Restarts and repeated runs.
# ---------------------------------------------------------------------------
def test_restart_recovers_outstanding_products(deployed_version):
    """A fresh process loses only in-memory state; the cursor and queue are durable."""
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        ids = [await _product(db, cat, seo_version=1, name=f"Pump {k}") for k in range(3)]
        # One bounded tick per "process start": the durable cursor continues the pass.
        reports, ticks = [], 0
        while True:
            rep = await rec.run_scheduled_tick(db, batch_size=2, max_enqueue=2)
            reports.append(rep)
            ticks += 1
            if rep["done"] or ticks > 10:
                break
        return reports, await _enqueued(db), ids

    reports, queued, ids = _run(_with_db(scenario))
    assert {str(i) for i in ids} <= queued, "every product must be recovered across ticks"
    assert reports[-1]["done"] is True


def test_repeated_apply_creates_no_duplicate_open_jobs(deployed_version):
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        cat = await _category(db)
        prod = await _product(db, cat, seo_version=1)
        await rec.reconcile(db, apply=True)
        await rec.reconcile(db, apply=True)
        await rec.reconcile(db, apply=True)
        jobs = await db.seo_refresh_jobs.find(
            {"dedupeKey": f"product:{prod}"}, {"status": 1}
        ).to_list(None)
        return jobs

    jobs = _run(_with_db(scenario))
    open_jobs = [j for j in jobs if j["status"] in ("PENDING", "RETRY", "PROCESSING")]
    assert len(open_jobs) == 1, f"expected one open job, got {len(open_jobs)}"


# ---------------------------------------------------------------------------
# 8. Products created after deployment receive the current version.
# ---------------------------------------------------------------------------
def test_new_product_receives_current_version_on_initial_generation(deployed_version):
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_worker as w
        cat = await _category(db)
        # No seoVersion at all: a product added after the release.
        prod = await _product(db, cat, seo_version=None)
        await w.process_product_job(db, {"entityId": str(prod), "sourceUpdatedAt": None})
        return await db.products.find_one({"_id": prod})

    doc = _run(_with_db(scenario))
    assert doc["seoAttemptedVersion"] == 2
    if doc["seoValidationStatus"] == "APPROVED":
        assert doc["seoVersion"] == 2


# ---------------------------------------------------------------------------
# The worker only advances seoVersion on approval.
# ---------------------------------------------------------------------------
def test_worker_does_not_advance_seo_version_when_validation_rejects(deployed_version):
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_worker as w
        cat = await _category(db)
        # A placeholder name cannot produce approvable SEO: generation succeeds,
        # validation rejects. This is the permanent quality-gate failure case.
        prod = await _product(db, cat, name="test", seo_version=1)
        await w.process_product_job(db, {"entityId": str(prod), "sourceUpdatedAt": None})
        return await db.products.find_one({"_id": prod})

    doc = _run(_with_db(scenario))
    assert doc["seoValidationStatus"] == "REJECTED", "fixture must actually be rejected"
    assert doc["seoVersion"] == 1, "a rejected generation must not advance seoVersion"
    assert doc["seoAttemptedVersion"] == 2, "the attempt is still recorded"


def test_worker_advances_seo_version_on_approval(deployed_version):
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_worker as w
        cat = await _category(db)
        prod = await _product(db, cat, name="Industrial Centrifugal Water Pump", seo_version=1)
        await w.process_product_job(db, {"entityId": str(prod), "sourceUpdatedAt": None})
        return await db.products.find_one({"_id": prod})

    doc = _run(_with_db(scenario))
    assert doc["seoValidationStatus"] == "APPROVED", "fixture must actually be approved"
    assert doc["seoVersion"] == 2
    assert doc["seoAttemptedVersion"] == 2


def test_manually_edited_seo_is_never_regenerated_or_reversioned(deployed_version):
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_worker as w
        cat = await _category(db)
        prod = await _product(
            db, cat, seo_version=1,
            seoManuallyEdited=True,
            seoTitle="Hand written title kept by the content team",
            seoDescription="Hand written description that must survive a version release.",
            seoContent="Hand written content. " * 40,
        )
        await w.process_product_job(db, {"entityId": str(prod), "sourceUpdatedAt": None})
        return await db.products.find_one({"_id": prod})

    doc = _run(_with_db(scenario))
    assert doc["seoTitle"] == "Hand written title kept by the content team"
    assert doc["seoVersion"] == 1, "manual SEO is not migrated by a version release"


def test_manually_edited_product_is_not_re_queued_on_every_tick(deployed_version):
    """A manual-edit product below the deployed version must settle after one attempt.

    The worker never regenerates manually edited SEO, so without recording the
    attempt on that run the product would look "never attempted" forever and be
    re-enqueued on every reconciliation tick.
    """
    deployed_version(2)

    async def scenario(db):
        from services import seo_refresh_reconciler as rec
        from services import seo_refresh_worker as w
        cat = await _category(db)
        prod = await _product(
            db, cat, seo_version=1, seoManuallyEdited=True,
            seoTitle="Hand written title", seoDescription="Hand written description.",
            seoContent="Hand written content. " * 20,
        )
        enqueued = []
        for _ in range(3):
            rep = await rec.reconcile(db, apply=True)
            enqueued.append(rep["enqueued"])
            for job in await db.seo_refresh_jobs.find({"status": "PENDING"}).to_list(None):
                await w.process_product_job(db, job)
                await db.seo_refresh_jobs.update_one(
                    {"_id": job["_id"]}, {"$set": {"status": "COMPLETED"}})
        doc = await db.products.find_one({"_id": prod})
        return enqueued, doc

    enqueued, doc = _run(_with_db(scenario))
    assert enqueued[0] == 1
    assert enqueued[1:] == [0, 0], f"manual SEO must settle, got {enqueued}"
    assert doc["seoTitle"] == "Hand written title", "manual SEO must be preserved"
    assert doc["seoVersion"] == 1, "manual SEO is not version-migrated"
    assert doc["seoAttemptedVersion"] == 2
