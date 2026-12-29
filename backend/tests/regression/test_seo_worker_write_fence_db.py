"""
Atomic product-write fence (disposable MongoDB only).

Requirement: ``process_product_job`` must not persist generated SEO or freshness
markers once its queue claim has been superseded -- including when the claim is lost
BETWEEN the ownership check (``_fence``/``owns_lease``) and the ``db.products`` write.

That window is what these tests target. The pre-fix code did:

    await _fence()                      # asks the queue
    await db.products.update_one(...)   # unconditional once the check had passed

so a takeover landing between those two lines still let the superseded claim write.
The fix publishes the claim's identity on the product (``seoClaimFence``) with ``$max``
and requires equality in the very same conditional update, so the product write itself
is fenced. The fence is published by the worker immediately after the claim, and again
by ``process_product_job`` before it writes.

Two distinct windows are covered, deliberately separated:

  A. takeover AFTER B published its fence (the generation-time race) -- proven with
     ``owns_lease=None``, so nothing but the fence can be doing the blocking;
  B. takeover BEFORE the superseded claim published anything (the claim-time race) --
     the later stamp wins because ``$max`` never lowers a value.

Covered: generated SEO + version markers, freshness-only markers (manual SEO), lease
expiry with no takeover, manual SEO untouched, source change still blocking, and cache
invalidation not running for a claim that no longer owns the job.
"""

import asyncio
import contextlib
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
from services import seo_cache_invalidation  # noqa: E402
from services.seo_content_validation import (  # noqa: E402
    SEO_STATUS_APPROVED,
    content_version,
)
from services import seo_refresh_queue as q  # noqa: E402
from services import seo_refresh_worker as w  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)

T = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

# A genuine seller-written SEO block that PASSES the quality gate, so the freshness
# path is exercised as "manual SEO kept, markers written" rather than "text rejected".
MANUAL_TITLE = "Centrifugal Pump: Industrial Buying Guide for Plant Engineers"
MANUAL_DESCRIPTION = (
    "Choose the right centrifugal pump for your plant: flow rate, head, seal type and "
    "motor sizing explained by our pump specialists."
)
MANUAL_CONTENT = " ".join(
    ["Centrifugal pump selection for industrial plants."] * 60
    + ["FAQ: how do I size a centrifugal pump for my plant?"] * 5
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
        await q.verify_indexes(db, force=True)
        return await fn(db)
    finally:
        q.reset_queue_availability(db)
        try:
            await client.drop_database(iso)
        finally:
            client.close()


async def _ready(db, *, manual=False):
    """One claimable job for one product whose SEO has never been generated."""
    cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
    pid = ObjectId()
    doc = {
        "_id": pid, "name": "centrifugal pump", "slug": "centrifugal-pump",
        "categoryId": cat.inserted_id, "isActive": True, "isDeleted": False,
        "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
    }
    if manual:
        doc["seoManuallyEdited"] = True
        doc["seoTitle"] = MANUAL_TITLE
        doc["seoDescription"] = MANUAL_DESCRIPTION
        doc["seoContent"] = MANUAL_CONTENT
    await db.products.insert_one(doc)
    queue = q.SEORefreshQueue(db)
    await queue.enqueue(q.ENTITY_PRODUCT, str(pid), "product_updated")
    return pid, queue


async def _expire_product_ownership(db):
    """Push every product ownership deadline into the past (an abandoned owner)."""
    past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
    await db.products.update_many({}, {"$set": {q.PRODUCT_OWNER_DEADLINE_FIELD: past}})


async def _expire_the_lease(db, job_id=None):
    """Force a claim's lease into the past, exactly as a dead worker leaves it."""
    past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
    selector = {"_id": job_id} if job_id is not None else {"status": q.STATUS_PROCESSING}
    await db[q.COLLECTION_NAME].update_many(selector, {"$set": {"lockedAt": past}})


async def _take_over(db, queue, worker_id="worker-B"):
    """Expire the live claim, recover it, let ``worker-B`` claim it -- a real takeover.

    Returns B's claimed job. The real queue is used for every step, so this is the
    same path a second process takes after a lease expires.
    """
    await _expire_the_lease(db)
    # A real successor must also be able to acquire the PRODUCT. The claim that died may
    # have left ownership behind, and acquisition matches only a free or EXPIRED product,
    # so the expired state is part of what "the lease ran out" means. (In production the
    # product deadline and the job lease are both LEASE_SECONDS from the same moment, and
    # recovery releases the product as well; see recover_abandoned.)
    await _expire_product_ownership(db)
    assert await queue.recover_abandoned() == 1
    taken = await queue.claim_next(worker_id)
    assert taken is not None, "the takeover worker must be able to claim the job"
    return taken


_OWNERSHIP_FIELDS = (q.PRODUCT_OWNER_TOKEN_FIELD, q.PRODUCT_OWNER_DEADLINE_FIELD)


def _content_and_fence(product):
    """The parts of a product a stale claim may never change.

    Everything except the OWNERSHIP pair. Ownership is expected to move -- a claim that
    ends releases it -- and is fenced separately; SEO content and the generation are what a
    superseded claim must leave alone.
    """
    return {k: v for k, v in product.items() if k not in _OWNERSHIP_FIELDS}


def _assert_no_seo_written(product):
    """Nothing the SEO worker owns was added to the product."""
    for field in (
        "seoTitle", "seoDescription", "seoContent", "seoVersion",
        "seoAttemptedVersion", "seoValidatedAt", "seoFreshAt",
        "seoSourceUpdatedAt", "seoCategoryVersion", "seoContentVersion",
    ):
        assert product.get(field) is None, f"{field} must not be written by a superseded claim"


# =========================================== window A: takeover after publish
def test_superseded_worker_cannot_persist_generated_seo():
    """A published its fence, B took over and published a newer one, then A wrote.

    ``owns_lease`` is deliberately NOT passed: the ownership callback is the check the
    issue calls insufficient, so this proves the PRODUCT WRITE itself is refused.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        a_job = await queue.claim_next("worker-A")
        fence_a = await w.publish_claim_fence(db, a_job)
        assert fence_a is not None

        b_job = await _take_over(db, queue)
        fence_b = await w.publish_claim_fence(db, b_job)
        assert fence_b != fence_a

        raised = None
        try:
            await w.process_product_job(db, a_job)      # no owns_lease: fence only
        except w.LeaseLostError as exc:
            raised = exc

        product = await db.products.find_one({"_id": pid})
        stored = await db[q.COLLECTION_NAME].find_one({"_id": a_job["_id"]})
        return raised, product, stored, fence_a, fence_b, b_job

    raised, product, stored, fence_a, fence_b, b_job = _run(_with_db(scenario))
    assert raised is not None, "A must be refused after B took the claim over"
    _assert_no_seo_written(product)
    # B's fence survived: A's late ``$max`` publish could not lower it.
    assert product[w.CLAIM_SEQ_FIELD] == fence_b
    assert product[w.CLAIM_SEQ_FIELD] != fence_a
    # B's claim is untouched by A.
    assert stored["status"] == q.STATUS_PROCESSING
    assert stored["leaseToken"] == b_job["leaseToken"]
    assert stored["lockedBy"] == "worker-B"


def test_superseded_worker_cannot_persist_freshness_markers():
    """The same race on the freshness-only path: manual SEO kept, markers only."""
    async def scenario(db):
        pid, queue = await _ready(db, manual=True)
        a_job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, a_job)

        b_job = await _take_over(db, queue)
        fence_b = await w.publish_claim_fence(db, b_job)

        raised = None
        try:
            await w.process_product_job(db, a_job)      # no owns_lease: fence only
        except w.LeaseLostError as exc:
            raised = exc

        product = await db.products.find_one({"_id": pid})
        return raised, product, fence_b

    raised, product, fence_b = _run(_with_db(scenario))
    assert raised is not None, "A must not write freshness markers after losing the claim"
    # No freshness or version marker from A.
    for field in ("seoFreshAt", "seoSourceUpdatedAt", "seoAttemptedVersion", "seoCategoryVersion"):
        assert product.get(field) is None, f"{field} must not be written by A"
    assert product[w.CLAIM_SEQ_FIELD] == fence_b
    # Manual SEO is exactly as the seller left it.
    assert product["seoTitle"] == MANUAL_TITLE
    assert product["seoDescription"] == MANUAL_DESCRIPTION


# =========================================== window B: takeover before publish
def test_takeover_before_the_superseded_worker_publishes_is_refused():
    """A claims, B takes over BEFORE A publishes anything, then A starts.

    ``$max`` is what makes this safe: A's publish cannot lower B's newer fence, so A's
    own publish does not re-open the window it is trying to protect.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        a_job = await queue.claim_next("worker-A")       # A never publishes

        b_job = await _take_over(db, queue)
        fence_b = await w.publish_claim_fence(db, b_job)

        raised = None
        try:
            await w.process_product_job(db, a_job)       # publishes again, then writes
        except w.LeaseLostError as exc:
            raised = exc

        product = await db.products.find_one({"_id": pid})
        return raised, product, fence_b

    raised, product, fence_b = _run(_with_db(scenario))
    assert raised is not None, "an older claim must not open the window by publishing late"
    _assert_no_seo_written(product)
    assert product[w.CLAIM_SEQ_FIELD] == fence_b


def test_run_once_refuses_when_a_takeover_lands_before_its_publish():
    """End-to-end through the real worker loop, with the takeover in the claim window.

    ``publish_claim_fence`` is wrapped so worker B's real takeover happens exactly
    between ``claim_next`` and A's publish. Everything else is the production path.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        real_acquire = w.acquire_product_ownership
        seen = {}

        async def acquire_after_takeover(db_, job, **kwargs):
            if "b_job" not in seen:
                seen["b_job"] = await _take_over(db_, q.SEORefreshQueue(db_))
                seen["token_a"] = job["leaseToken"]
            return await real_acquire(db_, job, **kwargs)

        w.acquire_product_ownership = acquire_after_takeover
        try:
            status = await w.SEORefreshWorker(db, "worker-A").run_once()
        finally:
            w.acquire_product_ownership = real_acquire

        product = await db.products.find_one({"_id": pid})
        return status, product, seen

    status, product, seen = _run(_with_db(scenario))
    assert seen["b_job"] is not None, "B really did take the claim over first"
    assert status == q.STATUS_LEASE_LOST, f"A must report the loss, got {status!r}"
    _assert_no_seo_written(product)


# ===================================================== the takeover can still work
def test_takeover_worker_persists_generated_seo_after_a_is_refused():
    """Control: the takeover is not merely blocked -- B writes real SEO afterwards."""
    async def scenario(db):
        pid, queue = await _ready(db)
        a_job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, a_job)
        b_job = await _take_over(db, queue)
        await w.publish_claim_fence(db, b_job)

        raised = None
        try:
            await w.process_product_job(db, a_job)
        except w.LeaseLostError as exc:
            raised = exc

        summary = await w.process_product_job(db, b_job)      # fence only, no callback
        product = await db.products.find_one({"_id": pid})
        return raised, summary, product

    raised, summary, product = _run(_with_db(scenario))
    assert raised is not None, "A must be refused"
    assert summary["regenerated"] is True, "B must not be refused by A's stale claim"
    assert product.get("seoTitle"), "B must be able to persist real SEO"
    assert product.get("seoDescription")
    assert product.get("seoSourceFingerprint")
    assert product[w.CLAIM_SEQ_FIELD] is not None


def test_takeover_worker_writes_freshness_markers_for_manual_seo():
    """Control for the freshness path: B succeeds, the manual text is untouched."""
    async def scenario(db):
        pid, queue = await _ready(db, manual=True)
        a_job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, a_job)
        b_job = await _take_over(db, queue)
        await w.publish_claim_fence(db, b_job)

        raised = None
        try:
            await w.process_product_job(db, a_job)
        except w.LeaseLostError as exc:
            raised = exc

        summary = await w.process_product_job(db, b_job)
        product = await db.products.find_one({"_id": pid})
        return raised, summary, product

    raised, summary, product = _run(_with_db(scenario))
    assert raised is not None
    assert summary["outcome"] == w.OUTCOME_MANUAL_OVERRIDE
    assert summary["regenerated"] is False
    assert product.get("seoFreshAt") is not None, "B must persist the freshness marker"
    assert product["seoTitle"] == MANUAL_TITLE
    assert product["seoDescription"] == MANUAL_DESCRIPTION
    assert product["seoContent"] == MANUAL_CONTENT


# ============================================ lease expiry, nobody takes over
# A lease that merely ran out is still owned: ``owns_claim`` matches on the claim's
# token, not on ``lockedAt``. Ownership is actually lost when ``recover_abandoned``
# sweeps the expired claim back to RETRY and clears the token (no takeover needed).
# These tests put exactly that sweep in the race window: expire -> recover -> A writes.
def test_expired_and_recovered_lease_cannot_persist_generated_seo():
    """Expiry + recovery, NO takeover: the abandoned claim must not persist SEO."""
    async def scenario(db):
        pid, queue = await _ready(db)
        job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, job)
        state = {}

        async def owns():
            # The sweep lands between A's check and A's write.
            await _expire_the_lease(db)
            state["recovered"] = await queue.recover_abandoned()
            return await queue.owns_claim(job)          # now False: token cleared

        raised = None
        try:
            await w.process_product_job(db, job, owns_lease=owns)
        except w.LeaseLostError as exc:
            raised = exc

        product = await db.products.find_one({"_id": pid})
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        return raised, product, stored, state

    raised, product, stored, state = _run(_with_db(scenario))
    assert state["recovered"] == 1, "the abandoned claim must be recovered"
    assert raised is not None, "a recovered claim must not persist SEO"
    _assert_no_seo_written(product)
    assert stored["status"] == q.STATUS_RETRY
    assert stored["leaseToken"] is None


def test_expired_and_recovered_lease_cannot_write_freshness_markers():
    """Same, freshness-only path."""
    async def scenario(db):
        pid, queue = await _ready(db, manual=True)
        job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, job)

        async def owns():
            await _expire_the_lease(db)
            await queue.recover_abandoned()
            return await queue.owns_claim(job)

        raised = None
        try:
            await w.process_product_job(db, job, owns_lease=owns)
        except w.LeaseLostError as exc:
            raised = exc
        product = await db.products.find_one({"_id": pid})
        return raised, product

    raised, product = _run(_with_db(scenario))
    assert raised is not None
    assert product.get("seoFreshAt") is None
    assert product.get("seoAttemptedVersion") is None
    assert product["seoTitle"] == MANUAL_TITLE


def test_a_recovered_claim_is_refused_even_with_no_callback_and_no_takeover():
    """A lease that expired is not an ownership claim, even while nobody has taken over.

    ``recover_abandoned`` clears the token, so the job has no owner at all and the product
    still carries the recovered claim's generation. A value comparison alone would let it
    write -- its own number is the newest one -- and that is exactly the case that made the
    old code depend on every caller passing a callback.

    The publish gate closes it without one: publishing requires the claim to still own the
    job row, so a recovered claim publishes nothing, cannot obtain a generation to write
    under, and is refused. This is the stronger direction -- the product is rewritten by
    whoever claims the job next, and the recovered claim persists nothing.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, job)
        fence_before = (await db.products.find_one({"_id": pid}))[w.CLAIM_SEQ_FIELD]
        await _expire_the_lease(db)
        assert await queue.recover_abandoned() == 1

        raised = None
        try:
            await w.process_product_job(db, job)        # no callback: the gate alone
        except w.LeaseLostError as exc:
            raised = exc
        product = await db.products.find_one({"_id": pid})
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        return raised, product, stored, fence_before

    raised, product, stored, fence_before = _run(_with_db(scenario))
    assert raised is not None and isinstance(raised, w.LeaseLostError), (
        "a recovered claim no longer owns the job and must persist nothing"
    )
    _assert_no_seo_written(product)
    assert product[w.CLAIM_SEQ_FIELD] == fence_before, (
        "the recovered claim must not advance the fence either"
    )
    # The job is untouched and free for the next claim, which will redo the work.
    assert stored["status"] == q.STATUS_RETRY
    assert stored["leaseToken"] is None


# ================================== documented boundary of the cross-collection fence
def test_takeover_that_has_not_published_yet_still_blocks_the_purge_and_completion():
    """Honest boundary: the FENCE only bites once the new owner has published.

    Without a MongoDB transaction the claim (queue collection) and the ownership stamp
    (product) cannot be written atomically, so a takeover that has claimed but not yet
    published leaves a window in which the superseded claim's PRODUCT write can still
    land -- the new owner's later write then overwrites it. What this test proves is
    that everything else in that window is already refused: the queue completion and
    the public cache purge both require the claim, so the job cannot be closed and the
    live page cannot be evicted by the superseded worker.
    """
    purges = []

    async def record_purge(product_id, product_slug=None):
        purges.append(product_id)
        return seo_cache_invalidation.STATUS_SKIPPED

    async def scenario(db):
        pid, queue = await _ready(db)
        job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, job)
        # Takeover WITHOUT publishing the new owner's fence.
        b_job = await _take_over(db, queue)

        real = seo_cache_invalidation.purge_product
        seo_cache_invalidation.purge_product = record_purge
        try:
            status = await w.SEORefreshWorker(db, "worker-A")._process_claimed(job)
        finally:
            seo_cache_invalidation.purge_product = real

        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        return status, purges, stored, b_job

    status, purges, stored, b_job = _run(_with_db(scenario))
    assert status == q.STATUS_LEASE_LOST, "the superseded claim must not complete the job"
    assert purges == [], "the superseded claim must not purge the live page"
    assert stored["status"] == q.STATUS_PROCESSING, "B's claim must be left untouched"
    assert stored["leaseToken"] == b_job["leaseToken"]


# ================================================================ preserved guards
def test_manual_seo_is_never_overwritten_by_a_live_claim():
    """Manual protection still holds: a live claim only writes markers."""
    async def scenario(db):
        pid, queue = await _ready(db, manual=True)
        job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, job)
        summary = await w.process_product_job(db, job, owns_lease=lambda: queue.owns_claim(job))
        product = await db.products.find_one({"_id": pid})
        return summary, product

    summary, product = _run(_with_db(scenario))
    assert summary["regenerated"] is False
    assert summary["outcome"] == w.OUTCOME_MANUAL_OVERRIDE
    assert product["seoTitle"] == MANUAL_TITLE
    assert product["seoDescription"] == MANUAL_DESCRIPTION
    assert product["seoContent"] == MANUAL_CONTENT
    # Markers are still recorded, so the reconciler stops re-queueing it.
    assert product.get("seoFreshAt") is not None
    assert product.get("seoAttemptedVersion") is not None
    # The manual text is validated but never rewritten; because it passes the gate,
    # the approval binding names exactly that manual text.
    assert product.get("seoValidationStatus") == SEO_STATUS_APPROVED
    assert product.get("seoValidatedContentVersion") == content_version(
        MANUAL_TITLE, MANUAL_DESCRIPTION, MANUAL_CONTENT
    )


def test_source_change_still_prevents_a_stale_seo_write():
    """The source guard is independent of the fence and still blocks stale output."""
    async def scenario(db):
        pid, queue = await _ready(db)
        job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, job)

        async def owns():
            await db.products.update_one({"_id": pid}, {"$set": {"name": "rewritten pump"}})
            return await queue.owns_claim(job)          # A still owns the claim

        raised = None
        try:
            await w.process_product_job(db, job, owns_lease=owns)
        except w.StaleSourceError as exc:
            raised = exc
        product = await db.products.find_one({"_id": pid})
        return raised, product

    raised, product = _run(_with_db(scenario))
    assert raised is not None, "a source change must still block the SEO write"
    _assert_no_seo_written(product)


def test_source_change_and_takeover_together_write_nothing():
    """Both guards fire in the same window: nothing is persisted either way."""
    async def scenario(db):
        pid, queue = await _ready(db)
        job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, job)

        await db.products.update_one({"_id": pid}, {"$set": {"name": "rewritten pump"}})
        b_job = await _take_over(db, queue)
        await w.publish_claim_fence(db, b_job)

        raised = None
        try:
            await w.process_product_job(db, job, owns_lease=lambda: queue.owns_claim(job))
        except (w.LeaseLostError, w.StaleSourceError) as exc:
            raised = exc
        product = await db.products.find_one({"_id": pid})
        return raised, product

    raised, product = _run(_with_db(scenario))
    assert raised is not None
    assert isinstance(raised, (w.LeaseLostError, w.StaleSourceError))
    _assert_no_seo_written(product)


# ==================================================== cache invalidation fencing
def test_superseded_worker_does_not_invalidate_the_frontend_cache():
    """A claim that lost the job must not evict the live product page."""
    purges = []

    async def record_purge(product_id, product_slug=None):
        purges.append((product_id, product_slug))
        return seo_cache_invalidation.STATUS_SKIPPED

    async def scenario(db):
        pid, queue = await _ready(db)
        job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, job)
        b_job = await _take_over(db, queue)
        await w.publish_claim_fence(db, b_job)

        real = seo_cache_invalidation.purge_product
        seo_cache_invalidation.purge_product = record_purge
        try:
            status = await w.SEORefreshWorker(db, "worker-A")._process_claimed(job)
        finally:
            seo_cache_invalidation.purge_product = real
        product = await db.products.find_one({"_id": pid})
        return status, purges, product

    status, purges, product = _run(_with_db(scenario))
    assert status == q.STATUS_LEASE_LOST
    assert purges == [], "a superseded claim must not purge the live product page"
    _assert_no_seo_written(product)


def test_live_claim_does_invalidate_the_frontend_cache():
    """Control: the owning claim still purges its product's cache entries."""
    purges = []

    async def record_purge(product_id, product_slug=None):
        purges.append((product_id, product_slug))
        return seo_cache_invalidation.STATUS_SKIPPED

    async def scenario(db):
        pid, queue = await _ready(db)
        real = seo_cache_invalidation.purge_product
        seo_cache_invalidation.purge_product = record_purge
        try:
            status = await w.SEORefreshWorker(db, "worker-A").run_once()
        finally:
            seo_cache_invalidation.purge_product = real
        stored = await db[q.COLLECTION_NAME].find_one({})
        product = await db.products.find_one({"_id": pid})
        return pid, status, purges, stored, product

    pid, status, purges, stored, product = _run(_with_db(scenario))
    assert status == q.STATUS_COMPLETED
    assert stored["status"] == q.STATUS_COMPLETED
    assert len(purges) == 1, "the owning claim must purge exactly one product"
    assert purges[0][0] == str(pid)
    assert product.get("seoTitle"), "the owning claim must have written the SEO"


# ============================================================ fence value semantics
def test_claim_fence_is_absent_for_a_claim_less_caller():
    """Tooling/backfill callers pass a bare job: no fence, unchanged behaviour."""
    assert w._claim_fence({"entityId": "x"}) is None
    assert w._claim_fence({"entityId": "x", "leaseToken": None}) is None
    assert w._claim_fence_stamp(None) is None


def test_claim_fence_is_the_queue_generation_not_a_clock():
    """The fence is the queue's claim generation -- an int, and not derived from time.

    This replaces the previous timestamp+token test on purpose: ordering by a worker
    clock was the defect being corrected.
    """
    assert w._claim_fence({"leaseToken": "t", "claimSeq": 7}) == 7
    # A clock cannot influence it: identical ``lockedAt`` values give distinct fences.
    assert w._claim_fence({"leaseToken": "a", "claimSeq": 8, "lockedAt": T}) == 8
    assert w._claim_fence({"leaseToken": "b", "claimSeq": 9, "lockedAt": T}) == 9


def test_a_claim_without_a_generation_refuses_instead_of_writing_unfenced():
    """A leased job with no generation cannot prove ownership: it must refuse."""
    with pytest.raises(w.LeaseLostError):
        w._claim_fence({"leaseToken": "some-token"})
    for bad in (0, -1, "7", True, 1.5):
        with pytest.raises(w.LeaseLostError):
            w._claim_fence({"leaseToken": "t", "claimSeq": bad})


def test_claim_less_caller_still_writes_seo():
    """Operator/backfill path (no leaseToken) is unchanged: unfenced and working."""
    async def scenario(db):
        pid, _queue = await _ready(db)
        summary = await w.process_product_job(
            db, {"entityId": str(pid), "sourceUpdatedAt": None}
        )
        product = await db.products.find_one({"_id": pid})
        return summary, product

    summary, product = _run(_with_db(scenario))
    assert summary["regenerated"] is True
    assert product.get("seoTitle")
    assert product.get(w.CLAIM_SEQ_FIELD) is None, "a claim-less caller writes no fence"

# ===================================== item 3: ordering collision (deterministic)
async def _rewrite_fence(db, job, fence):
    """Record an arbitrary generation for a claim -- on the job row AND in the claim.

    ``$max`` on a stored value IS an ordering assumption, so ordering has to be tested
    directly instead of inferred from it. Setting a claim's generation lets a test build
    the case where the value that SORTS HIGHEST does not belong to the claim that arrived
    LAST -- the case a clock-ordered fence got wrong, and the case a restored counter
    produces in the field.

    The generation is written to the job row as well, because the row is the authority the
    publish gate consults: a number that exists only in a local dict is not a claim at all,
    and the gate correctly refuses it. Recording it keeps the claim self-consistent, which
    is what a restore or an operational annotation actually leaves behind.
    """
    job = dict(job)
    job[q.CLAIM_SEQ_FIELD] = fence
    await db[q.COLLECTION_NAME].update_one(
        {"_id": job["_id"]}, {"$set": {q.CLAIM_SEQ_FIELD: fence}}
    )
    return job


def test_collision_superseded_claim_cannot_publish_or_persist():
    """A publishes a HIGHER generation, B claims LATER with a lower one. A must not write.

    This is the collision shape the previous timestamp+token fence could not survive: the
    older claim's value sorts above the newer claim's, so ``$max`` keeps A looking newest.

    Two independent refusals are asserted, because they cover different callers:

      * with the ownership callback the worker passes, A is stopped there;
      * WITHOUT it, A is still stopped, because publishing the fence now requires the claim
        to be the job's current owner. That second one is what matters in the field: the
        proof does not depend on a caller remembering to pass a callback, and it does not
        depend on the value comparison, which cannot demote a higher number.

    The inversion itself is unreachable through ``claim_next``, whose generations come from
    one monotonic counter (see ``test_generations_increase_across_takeovers``); a RESTORED
    counter produces it in production, which is what
    ``test_a_restored_counter_cannot_let_an_unpublished_claim_win`` covers. Deterministic:
    fixed generations, a real queue takeover, no sleeps and no timing dependence.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        a_job = await _rewrite_fence(db, await queue.claim_next("worker-A"), 9_000)
        await w.publish_claim_fence(db, a_job)

        b_job = await _take_over(db, queue)          # a real, later claim
        b_job = await _rewrite_fence(db, b_job, 5)   # ...carrying a LOWER generation
        assert b_job[q.CLAIM_SEQ_FIELD] < 9_000, "B must sort BELOW A for this collision"

        async def owns_claim():
            return await queue.owns_claim(a_job)

        # 1. without any callback: the publish gate alone must refuse
        without_callback = None
        try:
            await w.process_product_job(db, a_job)
        except w.LeaseLostError as exc:
            without_callback = exc
        product_no_callback = await db.products.find_one({"_id": pid})

        # 2. through the production wiring
        raised = None
        try:
            await w.process_product_job(db, a_job, owns_lease=owns_claim)
        except w.LeaseLostError as exc:
            raised = exc

        product = await db.products.find_one({"_id": pid})
        stored = await db[q.COLLECTION_NAME].find_one({"_id": a_job["_id"]})
        return raised, without_callback, product_no_callback, product, stored, b_job

    raised, without_callback, product_no_callback, product, stored, b_job = _run(
        _with_db(scenario)
    )
    assert without_callback is not None and isinstance(without_callback, w.LeaseLostError), (
        "the publish gate must refuse a superseded claim with no callback at all"
    )
    _assert_no_seo_written(product_no_callback)
    assert product_no_callback.get(w.CLAIM_SEQ_FIELD) == 9_000, (
        "A had already published 9000 before losing the job; it must not publish further"
    )
    assert raised is not None, (
        "the superseded claim must be refused even though its fence sorts higher"
    )
    assert isinstance(raised, w.LeaseLostError)
    _assert_no_seo_written(product)
    # A published no new fence and left the product row alone.
    assert product.get(w.CLAIM_SEQ_FIELD) == 9_000
    # B still owns the job.
    assert stored["status"] == q.STATUS_PROCESSING
    assert stored["leaseToken"] == b_job["leaseToken"]


def test_a_dollar_max_fence_alone_cannot_demote_a_higher_value():
    """Why the generation must be ordered AT THE SOURCE, not repaired at the write.

    The fence answers "may this claim persist?" by comparing stored values. A ``$max``
    publish can never lower a stored value, so once a HIGHER value is published, a claim
    carrying a lower one cannot make itself the newest writer -- the publish is a no-op.
    That is exactly why ordering is guaranteed where the generation is ASSIGNED (one atomic
    counter, claim order) rather than assumed at the write: a strictly ordered counter makes
    "newest claim" and "highest stored generation" the same thing, and this inversion
    unreachable through ``claim_next``.

    The scenario forces the inversion by rewriting the generations -- something only a test
    (or a restore) does -- and records both consequences: the higher number survives, and
    the live claim owning the job cannot write, because its publish is refused before it can
    ever be compared. The repair is the queue's own floor, which refuses to issue a
    generation that the stored value would beat (see the fractional and restored-fence
    tests); it is deliberately NOT a permissive publish, because stamping the live claim's
    number over a superseded claim's is how a superseded claim gets its writes back.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        a_job = await _rewrite_fence(db, await queue.claim_next("worker-A"), 9_000)
        await w.publish_claim_fence(db, a_job)

        b_job = await _rewrite_fence(db, await _take_over(db, queue), 5)
        b_publish = await w.publish_claim_fence(db, b_job)   # ``$max`` keeps A's 9000
        stored_fence = (await db.products.find_one({"_id": pid}))[w.CLAIM_SEQ_FIELD]

        b_raised = None
        try:
            await w.process_product_job(db, b_job)   # no owns_lease: fence only
        except w.LeaseLostError as exc:
            b_raised = exc

        product = await db.products.find_one({"_id": pid})
        stored = await db[q.COLLECTION_NAME].find_one({"_id": b_job["_id"]})
        return stored_fence, b_publish, b_raised, product, stored, b_job

    stored_fence, b_publish, b_raised, product, stored, b_job = _run(_with_db(scenario))
    assert stored_fence == 9_000, "$max cannot lower a published generation"
    assert b_publish == 5, "B owns the job, so its publish is made -- and is a no-op on value"
    assert b_raised is not None, "the lower-generation claim cannot persist"
    _assert_no_seo_written(product)
    # The live claim keeps the job and someone must resolve the counter; nothing is lost or
    # silently written by the claim that could not outrank the stored fence.
    assert stored["status"] == q.STATUS_PROCESSING
    assert stored["leaseToken"] == b_job["leaseToken"]


def test_the_later_claim_wins_when_generations_follow_claim_order():
    """The real production shape: a lower claim is superseded by a genuinely higher one."""
    async def scenario(db):
        pid, queue = await _ready(db)
        a_job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, a_job)

        b_job = await _take_over(db, queue)          # later claim, higher generation
        assert b_job[q.CLAIM_SEQ_FIELD] > a_job[q.CLAIM_SEQ_FIELD]
        await w.publish_claim_fence(db, b_job)

        summary = await w.process_product_job(db, b_job)
        product = await db.products.find_one({"_id": pid})
        return summary, product, b_job

    summary, product, b_job = _run(_with_db(scenario))
    assert summary["regenerated"] is True
    assert product.get("seoTitle"), "the later claim must be able to persist"
    assert product.get(w.CLAIM_SEQ_FIELD) == b_job[q.CLAIM_SEQ_FIELD]

# ============================ item 4: claim-less writers run concurrently (audit)
def test_concurrent_claim_less_writers_are_not_fenced_and_last_write_wins():
    """Documents the audited gap: two claim-less callers are NOT mutually excluded.

    No production path calls ``process_product_job`` without a claim -- the backfill and
    the bulk script only enqueue, and the queue is single-claim -- so this path exists for
    operator tooling and tests. It is unfenced by definition (there is no claim to defend),
    which means two claim-less callers racing on one product end with the later write, and
    neither of them sees an error.

    The test asserts that documented behaviour rather than a guarantee that does not exist,
    so a future change that starts calling this path in production shows up here.
    """
    async def scenario(db):
        pid, _queue = await _ready(db)
        bare = {"entityId": str(pid), "sourceUpdatedAt": None}
        first, second = await asyncio.gather(
            w.process_product_job(db, dict(bare)),
            w.process_product_job(db, dict(bare)),
            return_exceptions=True,
        )
        product = await db.products.find_one({"_id": pid})
        return first, second, product

    first, second, product = _run(_with_db(scenario))
    # Both may run: no lease, so nothing serialises them. Neither is fenced.
    assert not isinstance(first, Exception), first
    assert not isinstance(second, Exception), second
    assert product.get("seoTitle"), "a claim-less writer still writes SEO"
    assert product.get(w.CLAIM_SEQ_FIELD) is None, "a claim-less caller asserts no fence"


# ================== item 5: cache invalidation takeover timing (best-effort purge)
def test_cache_purge_is_refused_when_the_takeover_lands_after_the_write():
    """The narrowest purge window: B takes over AFTER A persisted, BEFORE A purged.

    Persistence is correctness-critical and already fenced. The purge is a derived,
    best-effort effect, so it is gated by a separate ownership check: A wrote as the
    newest claim, then lost the job before its purge, so it must not evict the live page.
    A purge miss is recoverable (the new owner repurges); an eviction by a worker that no
    longer owns the job is a public-effect leak. This proves the gate covers that ordering.
    """
    purges = []

    async def record_purge(product_id, product_slug=None):
        purges.append(product_id)
        return seo_cache_invalidation.STATUS_SKIPPED

    async def scenario(db):
        pid, queue = await _ready(db)
        job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, job)

        # A persists while it is still the newest claim.
        await w.process_product_job(db, job)

        # The takeover lands in the window between the write and the purge.
        b_job = await _take_over(db, queue)
        stored_before = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        assert stored_before["leaseToken"] == b_job["leaseToken"]

        real = seo_cache_invalidation.purge_product
        seo_cache_invalidation.purge_product = record_purge
        try:
            status = await w.SEORefreshWorker(db, "worker-A")._process_claimed(job)
        finally:
            seo_cache_invalidation.purge_product = real

        product = await db.products.find_one({"_id": pid})
        stored = await db[q.COLLECTION_NAME].find_one({"_id": job["_id"]})
        return status, purges, product, stored, b_job, job[q.CLAIM_SEQ_FIELD]

    status, purges, product, stored, b_job, a_generation = _run(_with_db(scenario))
    assert status == q.STATUS_LEASE_LOST
    assert purges == [], "a claim that lost the job must not evict the live page"
    assert stored["status"] == q.STATUS_PROCESSING
    assert stored["leaseToken"] == b_job["leaseToken"]
    # A's earlier write stands until B overwrites it; B is the newest published claim.
    assert product.get("seoTitle")
    assert product.get(w.CLAIM_SEQ_FIELD) == a_generation


# ============================================ generation ordering (queue claim op)
def test_generations_increase_across_takeovers():
    """Every claim gets a strictly larger generation, so claim order IS fence order."""
    async def scenario(db):
        _pid, queue = await _ready(db)
        first = await queue.claim_next("worker-A")
        second = await _take_over(db, queue)
        _pid2, queue2 = await _ready(db)
        third = await queue2.claim_next("worker-C")     # unrelated product, same counter
        return first, second, third

    first, second, third = _run(_with_db(scenario))
    assert first[q.CLAIM_SEQ_FIELD] < second[q.CLAIM_SEQ_FIELD]
    assert second[q.CLAIM_SEQ_FIELD] < third[q.CLAIM_SEQ_FIELD]
    # Strictly ordered even though ``lockedAt`` values are microseconds apart or equal.
    assert w._claim_fence(first) < w._claim_fence(second)


def test_a_degree_ahead_clock_cannot_produce_a_higher_generation():
    """The defect the counter removes: a clock ahead of the fleet changes nothing."""
    async def scenario(db):
        _pid, queue = await _ready(db)
        early = await queue.claim_next("worker-ahead-of-time")
        # Simulate the old failure input: this claim's clock is far in the future.
        far_future = datetime.now(timezone.utc) + timedelta(days=365)
        await db[q.COLLECTION_NAME].update_one(
            {"_id": early["_id"]}, {"$set": {"lockedAt": far_future}}
        )
        early = await db[q.COLLECTION_NAME].find_one({"_id": early["_id"]})
        late = await _take_over(db, queue)
        return early, late

    early, late = _run(_with_db(scenario))
    assert early["lockedAt"] > datetime.now(timezone.utc)
    assert early[q.CLAIM_SEQ_FIELD] < late[q.CLAIM_SEQ_FIELD], (
        "the later claim must outrank a claim whose clock ran a year ahead"
    )


def test_a_claimed_job_without_a_generation_is_refused_before_writing():
    """A leased job that never went through claim_next must not write unfenced."""
    async def scenario(db):
        pid, _queue = await _ready(db)
        job = {"entityId": str(pid), "leaseToken": "[redacted:secret]", "sourceUpdatedAt": None}
        raised = None
        try:
            await w.process_product_job(db, job)
        except w.LeaseLostError as exc:
            raised = exc
        return raised, await db.products.find_one({"_id": pid})

    raised, product = _run(_with_db(scenario))
    assert raised is not None
    _assert_no_seo_written(product)


def test_retired_string_fence_is_cleared_by_a_generation_write():
    """The previous field cannot linger beside the live generation."""
    async def scenario(db):
        pid, queue = await _ready(db)
        # Left behind by the previous implementation.
        await db.products.update_one(
            {"_id": pid}, {"$set": {w.LEGACY_CLAIM_FENCE_FIELD: "9999999999999:deadbeef"}}
        )
        job = await queue.claim_next("worker-A")
        summary = await w.process_product_job(db, job)
        return summary, await db.products.find_one({"_id": pid})

    summary, product = _run(_with_db(scenario))
    assert summary["regenerated"] is True
    assert product.get(w.LEGACY_CLAIM_FENCE_FIELD) is None
    assert isinstance(product.get(w.CLAIM_SEQ_FIELD), int)



def test_a_stored_fence_above_the_counter_cannot_freeze_future_claims():
    """A product left carrying a huge fence must still be writable by a new claim.

    The publish is a ``$max``, so a generation that cannot exceed a value already stored
    on the product could never make its claim the newest writer, and that product's SEO
    would silently stop updating. ``next_claim_generation`` therefore seeds the counter
    above whatever is published before it hands out a number.

    Simulated by dropping the counter while a product still carries a large fence -- the
    state a restore or a manual cleanup leaves behind.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one(
            {"_id": pid}, {"$set": {w.CLAIM_SEQ_FIELD: 5_000}}
        )
        await db[q.COUNTER_COLLECTION].drop()

        job = await queue.claim_next("worker-A")
        summary = await w.process_product_job(db, job)
        product = await db.products.find_one({"_id": pid})
        counter = await db[q.COUNTER_COLLECTION].find_one({"_id": q.CLAIM_GENERATION_KEY})
        return job, summary, product, counter

    job, summary, product, counter = _run(_with_db(scenario))
    assert counter["value"] > 5_000, "the counter must be seeded above the stored fence"
    assert job[q.CLAIM_SEQ_FIELD] > 5_000
    assert summary["regenerated"] is True
    assert product.get(w.CLAIM_SEQ_FIELD) == job[q.CLAIM_SEQ_FIELD]
    assert product.get("seoTitle"), "the new claim must be able to write despite the old value"


def test_concurrent_claims_get_distinct_generations():
    """Two claims racing the same counter cannot receive the same generation.

    The whole fence rests on generations being strictly ordered, so the counter is tested
    under real concurrency rather than only in sequence: eight workers claim eight jobs at
    once, and every generation must be distinct.
    """
    async def scenario(db):
        pids = []
        for n in range(8):
            pid, queue = await _ready(db)
            pids.append(pid)
        workers = [f"worker-{n}" for n in range(8)]
        claimed = await asyncio.gather(*[queue.claim_next(w) for w in workers])
        return claimed

    claimed = _run(_with_db(scenario))
    assert all(job is not None for job in claimed), "every worker must get a job"
    generations = [job[q.CLAIM_SEQ_FIELD] for job in claimed]
    assert len(set(generations)) == len(generations), f"generations must be distinct: {generations}"
    assert min(generations) > 0


# =========================================== generation ordered by CLAIM, not reservation
def test_the_generation_is_taken_after_the_claim_it_belongs_to():
    """The generation must be assigned by the claim that WINS the job, not reserved first.

    Reserving a number before the job query orders reservations, not claims. The module's
    own operations are recorded in the order they really reached MongoDB, so this asserts
    the order the code produces rather than re-implementing it: the job claim must be
    issued before the generation counter is touched.
    """
    async def scenario(db):
        _pid, queue = await _ready(db)
        ops = []

        class Recorder:
            def __init__(self, wrapped):
                self._wrapped = wrapped

            def __getattr__(self, name):
                return getattr(self._wrapped, name)

        class JobCollection(Recorder):
            async def find_one_and_update(self, *a, **kw):
                ops.append("claim")
                return await self._wrapped.find_one_and_update(*a, **kw)

        class CounterCollection(Recorder):
            async def find_one_and_update(self, *a, **kw):
                ops.append("generation")
                return await self._wrapped.find_one_and_update(*a, **kw)

        real_jobs = queue.collection
        real_counters = db[q.COUNTER_COLLECTION]
        queue.collection = JobCollection(real_jobs)
        queue.db = {
            q.COUNTER_COLLECTION: CounterCollection(real_counters),
            q.PRODUCTS_COLLECTION: db[q.PRODUCTS_COLLECTION],
            q.COLLECTION_NAME: real_jobs,
        }
        try:
            job = await queue.claim_next("worker-A")
        finally:
            queue.collection = real_jobs
            queue.db = db
        return ops, job

    ops, job = _run(_with_db(scenario))
    assert job is not None
    assert "claim" in ops and "generation" in ops, ops
    assert ops.index("claim") < ops.index("generation"), (
        "the generation must be issued after the claim it fences, got %s" % (ops,)
    )
    assert job[q.CLAIM_SEQ_FIELD] > 0


def test_a_later_claim_is_not_refused_by_a_higher_fence_on_the_product():
    """A legitimate later claim must outrank whatever fence the product already carries.

    This is the defect the ordering fix removes, in its exact shape. A reservation taken
    before the job query can hand an earlier claim a LOWER number than a claim that has
    already published on the product. That earlier claim then claims the product's next
    job and is stamped below the published fence -- and because the publish is ``$max`` it
    can never lower the fence, so the equality-filtered write can never match: the refresh
    is refused, silently, forever.

    State planted to be exactly that: the product carries fence 500 while the counter sits
    at 3. A claim issued now must receive a generation above 500 and write, or the product
    is unreachable for SEO.
    """
    async def scenario(db):
        pid, queue = await _ready(db)

        # An earlier claim ran and published, leaving the product fenced.
        a_job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, a_job)
        await w.process_product_job(db, a_job)
        assert await queue.complete(a_job)

        # The artefact state: a high fence on the product, a low counter. The product's
        # name is also changed so the next claim must genuinely REGENERATE, rather than
        # find the SEO already current and only touch freshness markers -- which is what
        # makes this exercise the generated-SEO write path and not just the marker path.
        await db.products.update_one(
            {"_id": pid},
            {"$set": {w.CLAIM_SEQ_FIELD: 500, "name": "industrial centrifugal pump"}},
        )
        await db[q.COUNTER_COLLECTION].update_one(
            {"_id": q.CLAIM_GENERATION_KEY}, {"$set": {"value": 3}}
        )

        await queue.enqueue(q.ENTITY_PRODUCT, str(pid), "product_updated")
        claimed = await queue.claim_next("worker-B")
        assert claimed is not None, "a legitimate later claim must still be issued"
        summary = await w.process_product_job(db, claimed)
        product = await db.products.find_one({"_id": pid})
        return claimed, summary, product

    claimed, summary, product = _run(_with_db(scenario))
    assert claimed[q.CLAIM_SEQ_FIELD] > 500, (
        "the claim must be issued above the fence the product already carries: %s"
        % (claimed[q.CLAIM_SEQ_FIELD],)
    )
    assert summary["regenerated"] is True, "the later claim must not be refused"
    assert product.get("seoTitle"), "the later claim must actually persist SEO"
    assert product[w.CLAIM_SEQ_FIELD] == claimed[q.CLAIM_SEQ_FIELD]


def test_a_claim_and_its_generation_are_bound_under_the_owner_filter():
    """A generation may only be bound by the claim that still owns the job.

    Ownership can move between winning the job and stamping the generation. The stamp is
    guarded by the same owner filter as every other transition, so it cannot land on the
    job once A no longer owns it -- and A is not handed a claim it could never fence.
    """
    async def scenario(db):
        _pid, queue = await _ready(db)
        taken_away = await queue.claim_next("worker-A")
        generation_a = taken_away[q.CLAIM_SEQ_FIELD]

        # Ownership moves on before the generation can be re-bound.
        await _expire_the_lease(db, taken_away["_id"])
        assert await queue.recover_abandoned() == 1
        before = await db[q.COLLECTION_NAME].find_one({"_id": taken_away["_id"]})

        bound = await queue._assign_claim_generation(dict(taken_away), 0)
        after = await db[q.COLLECTION_NAME].find_one({"_id": taken_away["_id"]})
        return bound, generation_a, before, after

    bound, generation_a, before, after = _run(_with_db(scenario))
    assert bound is None, "a claim that lost ownership must not be handed out"
    assert before[q.CLAIM_SEQ_FIELD] == generation_a
    assert after[q.CLAIM_SEQ_FIELD] == generation_a, (
        "a superseded claim must not be able to move the generation: %r"
        % (after.get(q.CLAIM_SEQ_FIELD),)
    )
    # The claim is free for a real worker to take, and the refused bidder holds nothing.
    assert after["status"] == q.STATUS_RETRY
    assert after["leaseToken"] is None


# =========================================== counter seeding and monotonicity
def test_the_counter_is_never_lowered_and_never_reissues_a_generation():
    """Seeding runs repeatedly with real writes; the counter must only ever rise."""
    async def scenario(db):
        pid, queue = await _ready(db)
        values = []
        for _ in range(3):
            values.append(await queue._next_generation(0))
        # A published fence far above the counter, then repeated seeding.
        await db.products.update_one({"_id": pid}, {"$set": {w.CLAIM_SEQ_FIELD: 900}})
        seeded = [await queue._seed_generation_floor(0) for _ in range(3)]
        after = await queue._next_generation(0)
        counter = await db[q.COUNTER_COLLECTION].find_one({"_id": q.CLAIM_GENERATION_KEY})
        return values, seeded, after, counter

    values, seeded, after, counter = _run(_with_db(scenario))
    assert values == sorted(values) and len(set(values)) == len(values), values
    # Seeding is idempotent: it can never report a lower floor than it already had.
    assert seeded == sorted(seeded), seeded
    assert seeded[-1] >= 900
    assert after > 900, "the next generation must outrank the published fence"
    assert counter["value"] == after
    assert counter["floor"] >= 900, "the recorded floor is a low-water mark that only rises"


def test_concurrent_seeds_settle_on_one_floor_instead_of_lowering_it():
    """Two workers seeding at once settle on the same floor instead of overwriting.

    The seed is a ``$max``, so it cannot pull the counter down to a value the other worker
    already passed. Eight concurrent seeds must leave one coherent, high value.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one({"_id": pid}, {"$set": {w.CLAIM_SEQ_FIELD: 700}})
        results = await asyncio.gather(*[queue._seed_generation_floor(0) for _ in range(8)])
        counter = await db[q.COUNTER_COLLECTION].find_one({"_id": q.CLAIM_GENERATION_KEY})
        following = await queue._next_generation(0)
        return results, counter, following

    results, counter, following = _run(_with_db(scenario))
    assert all(r is not None for r in results), results
    assert counter["value"] >= 700, counter
    assert following > counter["value"] - 1
    assert len(set(results)) == 1, "concurrent seeds must agree on the floor: %s" % (results,)


def test_a_restored_product_fence_is_cleared_by_the_next_claim():
    """Restore scenario: fences present, counter gone. The next claim must still write.

    This is the partial-failure case: products restored with their fences while the
    counter collection is absent. Claiming must recover the floor from the products and
    issue a generation above it, otherwise that product could never be refreshed again.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one({"_id": pid}, {"$set": {w.CLAIM_SEQ_FIELD: 4242}})
        await db[q.COUNTER_COLLECTION].drop()

        job = await queue.claim_next("worker-A")
        summary = await w.process_product_job(db, job)
        product = await db.products.find_one({"_id": pid})
        return job, summary, product

    job, summary, product = _run(_with_db(scenario))
    assert job is not None
    assert job[q.CLAIM_SEQ_FIELD] > 4242
    assert summary["regenerated"] is True
    assert product.get("seoTitle")
    assert product[w.CLAIM_SEQ_FIELD] == job[q.CLAIM_SEQ_FIELD]


def test_a_corrupted_counter_value_is_repaired_rather_than_trusted():
    """A non-numeric counter has no order to preserve, so it is replaced, not used."""
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one({"_id": pid}, {"$set": {w.CLAIM_SEQ_FIELD: 150}})
        await db[q.COUNTER_COLLECTION].update_one(
            {"_id": q.CLAIM_GENERATION_KEY},
            {"$set": {"value": "not-a-number"}},
            upsert=True,
        )
        job = await queue.claim_next("worker-A")
        summary = await w.process_product_job(db, job)
        product = await db.products.find_one({"_id": pid})
        counter = await db[q.COUNTER_COLLECTION].find_one({"_id": q.CLAIM_GENERATION_KEY})
        return job, summary, product, counter

    job, summary, product, counter = _run(_with_db(scenario))
    assert isinstance(counter["value"], int), counter
    assert job is not None
    assert job[q.CLAIM_SEQ_FIELD] > 150
    assert summary["regenerated"] is True
    assert product.get("seoTitle")


def test_an_unusable_counter_refuses_the_claim_instead_of_writing_unfenced():
    """When the floor cannot be established, no job may be claimed at all.

    Fault-injected rather than reasoned about: the products scan is made to fail while no
    floor has been recorded, which is the one state with nothing safe to fall back on.
    Claiming must decline instead of handing out a generation that could not fence.
    """
    class BrokenProducts:
        def __getattr__(self, name):
            raise RuntimeError("products scan failed")

        async def find_one(self, *a, **kw):
            raise RuntimeError("products scan failed")

    async def scenario(db):
        _pid, queue = await _ready(db)
        await db[q.COUNTER_COLLECTION].drop()          # no recorded floor to fall back on
        queue.db = {
            q.COUNTER_COLLECTION: db[q.COUNTER_COLLECTION],
            q.PRODUCTS_COLLECTION: BrokenProducts(),
            q.COLLECTION_NAME: queue.collection,
        }
        try:
            job = await queue.claim_next("worker-A")
        finally:
            queue.db = db
        stored = await db[q.COLLECTION_NAME].find_one({"status": q.STATUS_PROCESSING})
        return job, stored

    job, stored = _run(_with_db(scenario))
    assert job is None, "an unfenceable generation must not be handed out"
    assert stored is None, "no job may be left claimed without a bound generation"


# =====================================================================
# Case 1: a restore that lands a counter BELOW an outstanding claim
# =====================================================================
# ``$max`` decides a competing publish by SIZE, so ordering the generations is not enough
# on its own: if the counter is restored below a claim that is still alive, that claim holds
# the larger number and would win every future publish. The state below is exactly that,
# and both halves of the refusal are exercised -- the fence is never advanced, and the SEO
# is never written -- while the replacement claim still does its work.


async def _restore_counter(db, value):
    """Put the counter back to an older value, as a restore from an old backup does."""
    await db[q.COUNTER_COLLECTION].update_one(
        {"_id": q.CLAIM_GENERATION_KEY},
        {"$set": {"value": value, "floor": value}},
        upsert=True,
    )


async def _claim_at(db, queue, generation, worker_id):
    """Claim a job whose generation is exactly ``generation`` (no publish yet)."""
    await db[q.COUNTER_COLLECTION].update_one(
        {"_id": q.CLAIM_GENERATION_KEY}, {"$set": {"value": generation - 1}}, upsert=True
    )
    job = await queue.claim_next(worker_id)
    assert job is not None, "the claim itself must succeed"
    assert job[q.CLAIM_SEQ_FIELD] == generation, job[q.CLAIM_SEQ_FIELD]
    return job


def test_a_restored_counter_cannot_let_an_unpublished_claim_win():
    """The reported case, end to end: A holds 9000 unpublished, the counter is restored to 3.

    Sequence, all through the production code paths:

      1. A claims the product and is issued generation 9000; it pauses BEFORE publishing.
      2. The counter is restored to 3 (a backup older than the queue).
      3. A's lease expires and the job is recovered.
      4. B claims the same product.
      5. A resumes and tries to publish its old fence, then to persist SEO.
      6. B publishes and regenerates.

    Two independent things must both hold at step 5, because the value comparison cannot
    save us here: 9000 is GREATER than whatever a counter restored to 3 would hand out, so
    ``$max`` would happily keep 9000 if A were allowed to publish it. The claim record is
    what refuses A -- publishing requires the claim to still own the job -- and the product
    fence is therefore never advanced, so A's equality-filtered write cannot match either.
    """
    async def scenario(db):
        pid, queue = await _ready(db)

        a_job = await _claim_at(db, queue, 9_000, "worker-A")     # never publishes
        product_after_a_claim = await db.products.find_one({"_id": pid})

        await _restore_counter(db, 3)                              # restore from an old backup
        b_job = await _take_over(db, queue)                        # expire, recover, B claims

        # A resumes: its own publish must be refused.
        a_publish = await w.publish_claim_fence(db, a_job)
        product_after_a_publish = await db.products.find_one({"_id": pid})

        a_raised = None
        try:
            await w.process_product_job(db, a_job)
        except w.LeaseLostError as exc:
            a_raised = exc

        # B does its work.
        b_publish = await w.publish_claim_fence(db, b_job)
        summary = await w.process_product_job(db, b_job)

        product = await db.products.find_one({"_id": pid})
        stored = await db[q.COLLECTION_NAME].find_one({"_id": a_job["_id"]})
        return {
            "a_gen": a_job[q.CLAIM_SEQ_FIELD],
            "b_gen": b_job[q.CLAIM_SEQ_FIELD],
            "after_claim": product_after_a_claim,
            "after_publish": product_after_a_publish,
            "a_publish": a_publish,
            "a_raised": a_raised,
            "b_publish": b_publish,
            "summary": summary,
            "product": product,
            "stored": stored,
            "b_token": b_job["leaseToken"],
        }

    r = _run(_with_db(scenario))

    # 1. A held 9000 and had not reached the product with it.
    assert r["a_gen"] == 9_000
    assert r["after_claim"].get(w.CLAIM_SEQ_FIELD) is None, "A never published"

    # 4. B's generation had to be raised above A's UNPUBLISHED claim, not merely above
    #    the counter. Without that, B would be issued 4 and could never outrank 9000.
    assert r["b_gen"] > r["a_gen"], (
        "the counter must be lifted above the generation held by an open claim, "
        f"B was issued {r['b_gen']} against A's {r['a_gen']}"
    )

    # 5. A's publish was refused and the product fence was NOT advanced to 9000.
    assert r["a_publish"] is None, "a claim that no longer owns the job must not publish"
    assert r["after_publish"].get(w.CLAIM_SEQ_FIELD) is None, (
        "A must not advance the product fence, even though 9000 outranks B's number"
    )
    assert r["a_raised"] is not None, "A must be refused before persisting SEO"
    assert isinstance(r["a_raised"], w.LeaseLostError)

    # 6. B published and regenerated.
    assert r["b_publish"] == r["b_gen"]
    assert r["summary"]["regenerated"] is True
    assert r["product"].get("seoTitle"), "B must persist real SEO"
    assert r["product"].get("seoDescription")
    assert r["product"].get("seoSourceFingerprint")
    assert r["product"][w.CLAIM_SEQ_FIELD] == r["b_gen"], (
        "the product must carry B's generation, never A's stale 9000"
    )

    # B still owns the job; nothing A did disturbed it.
    assert r["stored"]["status"] == q.STATUS_PROCESSING
    assert r["stored"]["leaseToken"] == r["b_token"]
    assert r["stored"]["lockedBy"] == "worker-B"


def test_a_superseded_claim_is_refused_even_though_its_number_is_higher():
    """The narrowest form of the restore defect: value order inverted, ownership intact.

    A holds 9000, B takes the job over and carries 5. A is the larger number, so ``$max``
    would let A's publish stand and A's equality-filtered write would then MATCH. The
    refusal comes from the claim record instead, which is the only authority here.

    This is the assertion that fails on the previous unconditional ``$max`` publish: the
    product would end up carrying A's 9000 and A's SEO would be persisted after it lost the
    job.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        a_job = await _claim_at(db, queue, 9_000, "worker-A")
        await _expire_the_lease(db)
        assert await queue.recover_abandoned() == 1
        b_job = dict(await queue.claim_next("worker-B"))
        assert b_job is not None
        # A deliberately inverted ordering: the LATER claim carries the SMALLER number.
        await db[q.COLLECTION_NAME].update_one(
            {"_id": b_job["_id"]}, {"$set": {q.CLAIM_SEQ_FIELD: 5}}
        )
        b_job[q.CLAIM_SEQ_FIELD] = 5
        assert b_job[q.CLAIM_SEQ_FIELD] < a_job[q.CLAIM_SEQ_FIELD]

        a_publish = await w.publish_claim_fence(db, a_job)
        a_raised = None
        try:
            await w.process_product_job(db, a_job)
        except w.LeaseLostError as exc:
            a_raised = exc
        product = await db.products.find_one({"_id": pid})
        return a_publish, a_raised, product

    a_publish, a_raised, product = _run(_with_db(scenario))
    assert a_publish is None
    assert a_raised is not None and isinstance(a_raised, w.LeaseLostError)
    assert product.get(w.CLAIM_SEQ_FIELD) is None, "A must not stamp its higher number"
    _assert_no_seo_written(product)


def test_claim_is_current_compares_identity_and_generation_not_value():
    """The publish gate, on its own: what it answers and when it refuses to answer.

    ``None`` (unprovable) is deliberately distinct from ``False`` (proved superseded), so a
    database fault is visible as a fault instead of silently reading as "someone else owns
    it" -- and the caller publishes in neither case.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        job = await queue.claim_next("worker-A")

        live = await queue.claim_is_current(job)

        no_generation = dict(job)
        no_generation.pop(q.CLAIM_SEQ_FIELD)
        unproven = await queue.claim_is_current(no_generation)

        no_token = dict(job)
        no_token.pop("leaseToken")
        unproven_token = await queue.claim_is_current(no_token)

        taken = await _take_over(db, queue)
        superseded = await queue.claim_is_current(job)
        renewed = await queue.claim_is_current(taken)

        # Same owner and token, but the job now records a different generation: the row is
        # the authority, so this is not the same claim any more.
        forged = dict(taken)
        forged[q.CLAIM_SEQ_FIELD] = taken[q.CLAIM_SEQ_FIELD] + 1
        mismatch = await queue.claim_is_current(forged)
        return live, unproven, unproven_token, superseded, renewed, mismatch, pid

    live, unproven, unproven_token, superseded, renewed, mismatch, _pid = _run(
        _with_db(scenario)
    )
    assert live is True
    assert unproven is None, "a claim with no generation cannot prove ownership"
    assert unproven_token is None, "a claim-less job cannot prove ownership"
    assert superseded is False, "A no longer owns the job"
    assert renewed is True, "B owns it"
    assert mismatch is False, "a generation that is not the job's is not the same claim"


def test_a_publish_is_refused_when_ownership_cannot_be_read():
    """An unreadable job row refuses the publish rather than guessing it is fine."""
    async def scenario(db):
        pid, queue = await _ready(db)
        job = await queue.claim_next("worker-A")

        class BrokenJobs:
            def __getattr__(self, name):
                raise RuntimeError("job read failed")

            async def find_one(self, *a, **kw):
                raise RuntimeError("job read failed")

        real = queue.collection
        queue.collection = BrokenJobs()
        try:
            current = await queue.claim_is_current(job)
            published = await w.publish_claim_fence(db, job, queue=queue)
        finally:
            queue.collection = real
        product = await db.products.find_one({"_id": pid})
        return current, published, product

    current, published, product = _run(_with_db(scenario))
    assert current is None, "an unreadable claim must not read as current"
    assert published is None, "nothing may be published on a guess"
    assert product.get(w.CLAIM_SEQ_FIELD) is None


# =====================================================================
# Case 2: a positive FRACTIONAL fence on the product
# =====================================================================
# ``9000.5`` is a number with a usable order but is not a valid generation. A plain
# "is this a clean integer?" test reports no floor, hands out generation 4, and the publish
# -- a ``$max`` -- can never replace 9000.5. That product's SEO is then frozen for good
# while everything looks healthy. The floor is therefore computed as the least integer that
# BEATS the stored value.


def test_the_fractional_fence_values_are_ordered_and_never_floor_zero():
    """The arithmetic on its own, including the values that must refuse rather than guess."""
    assert q._fence_floor_value(9000.5) == 9001, "9001 is the least generation that beats it"
    assert q._fence_floor_value(9000.0) == 9001, (
        "a float equal to an integer still needs an integer above it after $max"
    )
    assert q._fence_floor_value(9000) == 9000
    assert q._fence_floor_value(0.5) == 1
    assert q._fence_floor_value(0) == 0
    assert q._fence_floor_value(-3) == 0
    assert q._fence_floor_value(-0.5) == 0, "a negative fence outranks nothing"
    assert q._fence_floor_value(None) == 0
    # No usable order: refuse the claim instead of inventing a floor.
    assert q._fence_floor_value(float("nan")) is None
    assert q._fence_floor_value(float("inf")) is None
    assert q._fence_floor_value("9000") is None, "a string has no numeric order to compare"
    assert q._fence_floor_value({"v": 1}) is None
    # A usable generation is still exactly what it says.
    assert q._is_generation(9000) is True
    assert q._is_generation(9000.5) is False
    assert q._is_generation(True) is False


def test_a_malformed_fractional_fence_is_outranked_by_the_issued_generation():
    """A product carrying 9000.5 must still be refreshable, not frozen.

    The counter is deliberately left far BELOW the fence (3), which is the state a restore
    produces. The claim must be issued a generation that can actually replace 9000.5 and the
    SEO write must land, otherwise the product is permanently unreachable for SEO.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one(
            {"_id": pid}, {"$set": {w.CLAIM_SEQ_FIELD: 9000.5}}
        )
        await _restore_counter(db, 3)

        floor = await queue._highest_published_fence()
        job = await queue.claim_next("worker-A")
        summary = await w.process_product_job(db, job)
        product = await db.products.find_one({"_id": pid})
        return floor, job, summary, product

    floor, job, summary, product = _run(_with_db(scenario))
    assert floor == 9001, f"the fractional fence imposes a floor of 9001, got {floor!r}"
    assert job is not None, "the product must still be claimable"
    assert job[q.CLAIM_SEQ_FIELD] > 9000.5, (
        "a generation that cannot replace the stored fence must never be issued: %s"
        % (job[q.CLAIM_SEQ_FIELD],)
    )
    assert job[q.CLAIM_SEQ_FIELD] >= 9001
    assert summary["regenerated"] is True
    assert product.get("seoTitle"), "the SEO write must land on the fenced product"
    assert product[w.CLAIM_SEQ_FIELD] == job[q.CLAIM_SEQ_FIELD]
    assert product[w.CLAIM_SEQ_FIELD] > 9000.5, "the stored fractional fence must be replaced"


def test_a_fractional_fence_refuses_the_claim_only_when_the_floor_cannot_be_read():
    """A fractional fence is normalized, not treated as unusable; junk still refuses."""
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one(
            {"_id": pid}, {"$set": {w.CLAIM_SEQ_FIELD: 0.5}}
        )
        await db[q.COUNTER_COLLECTION].drop()
        job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, job)
        summary = await w.process_product_job(db, job)
        product = await db.products.find_one({"_id": pid})
        return job, summary, product

    job, summary, product = _run(_with_db(scenario))
    assert job is not None and job[q.CLAIM_SEQ_FIELD] >= 1
    assert summary["regenerated"] is True
    assert product[w.CLAIM_SEQ_FIELD] == job[q.CLAIM_SEQ_FIELD]


def test_a_non_numeric_product_fence_is_repaired_by_the_publish():
    """``$max`` cannot replace a string; the publish repairs it so the product stays live.

    A legacy or hand-edited value has no numeric order at all. Left in place it would make
    the equality filter fail forever, so the publish replaces it -- in a SEPARATE update
    filtered on "still not a number", which can never overwrite a concurrent numeric value.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one(
            {"_id": pid}, {"$set": {w.CLAIM_SEQ_FIELD: "not-a-generation"}}
        )
        await db[q.COUNTER_COLLECTION].drop()

        floor = await queue._highest_published_fence()
        job = await queue.claim_next("worker-A")
        published = await w.publish_claim_fence(db, job)
        after_publish = await db.products.find_one({"_id": pid})
        summary = await w.process_product_job(db, job)
        product = await db.products.find_one({"_id": pid})
        return floor, job, published, after_publish, summary, product

    floor, job, published, after_publish, summary, product = _run(_with_db(scenario))
    assert floor == 0, "a value with no numeric order imposes no floor; the publish repairs it"
    assert published == job[q.CLAIM_SEQ_FIELD]
    assert after_publish[w.CLAIM_SEQ_FIELD] == job[q.CLAIM_SEQ_FIELD], (
        "the non-numeric fence must be replaced by the live generation"
    )
    assert summary["regenerated"] is True
    assert product.get("seoTitle")


def test_the_open_claim_index_exists_for_the_floor_read():
    """The floor read is served by an index; without it a slow collection scan refuses claims."""
    async def scenario(db):
        _pid, _queue = await _ready(db)
        return await db[q.COLLECTION_NAME].index_information()

    idx = _run(_with_db(scenario))
    assert "status_claimSeq" in idx, sorted(idx)
    assert idx["status_claimSeq"]["key"] == [("status", 1), (q.CLAIM_SEQ_FIELD, -1)]


# =====================================================================
# Case 3: a BSON Decimal128 fence on the product
# =====================================================================
# ``Decimal128`` is a MongoDB number type, and ``$type: "number"`` in the floor read
# therefore RETURNS it. Before this branch existed it matched none of the int/float/None
# cases, so normalization answered None and the queue refused every claim: one Decimal128
# fence anywhere in ``products`` would stop SEO refreshes for every product.


def test_the_decimal128_fence_values_are_normalized_and_the_unorderable_refuse():
    """The arithmetic for every Decimal128 shape, including the ones that must refuse."""
    from bson.decimal128 import Decimal128 as D

    assert q._fence_floor_value(D("9000.5")) == 9001, "9001 is the least generation that beats it"
    assert q._fence_floor_value(D("9000")) == 9000, (
        "an exact integer is returned as itself; $inc lifts the next issued generation"
    )
    assert q._fence_floor_value(D("9000.00")) == 9000, "a trailing-zero integer is still integral"
    assert q._fence_floor_value(D("9000.0")) == 9000
    assert q._fence_floor_value(D("0.5")) == 1
    assert q._fence_floor_value(D("0.0001")) == 1, "any positive fraction rounds up to 1"
    assert q._fence_floor_value(D("0")) == 0, "zero outranks nothing"
    assert q._fence_floor_value(D("-3")) == 0
    assert q._fence_floor_value(D("-0.5")) == 0
    # No usable order: refuse rather than read as zero.
    assert q._fence_floor_value(D("NaN")) is None
    assert q._fence_floor_value(D("Infinity")) is None
    assert q._fence_floor_value(D("-Infinity")) is None
    assert q._fence_floor_value(D("1E+30")) is None, (
        "above the int64 counter ceiling: cannot be exceeded, so it must refuse"
    )
    # The pre-existing behaviour is untouched.
    assert q._fence_floor_value(9000) == 9000
    assert q._fence_floor_value(9000.5) == 9001
    assert q._fence_floor_value(None) == 0
    assert q._fence_floor_value("9000") is None
    assert q._is_generation(q._fence_floor_value(D("9000"))) is True
    assert q._is_generation(D("9000")) is False, "a Decimal128 is never a usable generation"


@pytest.mark.parametrize("text,expected_floor,beatable", [
    ("9000.5", 9001, True),
    ("9000", 9000, True),
    ("0.5", 1, True),
])
def test_a_decimal128_fence_does_not_block_the_refresh(text, expected_floor, beatable):
    """A real Decimal128 stored on the product must not freeze its SEO.

    The product is seeded through the driver with an actual ``Decimal128`` (not a Python
    float), the counter is restored far below it, and the whole claim -> publish -> write
    path runs. The issued generation must be able to replace the stored value.
    """
    from bson.decimal128 import Decimal128 as D

    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one({"_id": pid}, {"$set": {w.CLAIM_SEQ_FIELD: D(text)}})
        await _restore_counter(db, 3)

        # The value really is stored as Decimal128, not coerced to a double.
        stored_type = (await db.products.find_one({"_id": pid}))[w.CLAIM_SEQ_FIELD]
        floor = await queue._highest_published_fence()
        job = await queue.claim_next("worker-A")
        summary = await w.process_product_job(db, job)
        product = await db.products.find_one({"_id": pid})
        return stored_type, floor, job, summary, product

    stored_type, floor, job, summary, product = _run(_with_db(scenario))
    assert isinstance(stored_type, D), f"the fixture must store a Decimal128, got {type(stored_type)}"
    assert floor == expected_floor, f"floor for Decimal128({text}) must be {expected_floor}, got {floor!r}"
    assert job is not None, "a Decimal128 fence must not block the claim"
    generation = job[q.CLAIM_SEQ_FIELD]
    assert generation > expected_floor - 1, generation
    assert generation > 3, "the restored counter must be lifted above the fence"
    assert summary["regenerated"] is True
    assert product.get("seoTitle"), "the SEO write must land"
    assert product[w.CLAIM_SEQ_FIELD] == generation, "the Decimal128 fence must be replaced by the int"
    assert isinstance(product[w.CLAIM_SEQ_FIELD], int)


@pytest.mark.parametrize("text", ["NaN", "sNaN", "Infinity", "-Infinity", "1E+30"])
def test_an_unorderable_decimal128_fence_is_repaired_instead_of_blocking(text):
    """INVERTED (2026-12-25): this used to characterise a defect, it is now a regression.

    What the old test asserted, and why that was wrong: it required ``_highest_published_
    fence()`` to answer ``None`` for a NaN / infinity / out-of-int64 fence, and asserted
    that NO claim could be issued while such a value existed. Since the floor read scans
    every product, ONE such value stopped the queue for EVERY product, permanently -- the
    value could never be repaired, because a repair needs a claim and a claim needs this
    read. That is a total outage caused by one malformed row.

    The approved requirement (conditions 4 and 5) is the opposite: a malformed fence must
    be handled safely and SELF-HEALED at acquisition. So the value imposes no floor
    (nothing can be ordered against it), a claim IS issued, and the acquisition replaces
    it with the claim's own valid generation in the same atomic statement that takes
    ownership. Nothing is written under the repaired value.

    What stays exactly as strict as before: the value must never be treated as a number.
    ``normalize_generation_expr`` refuses NaN, infinities, fractions and anything outside
    the int64 generation range, so the repaired fence can only ever be a valid generation.
    """
    from bson.decimal128 import Decimal128 as D

    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one({"_id": pid}, {"$set": {w.CLAIM_SEQ_FIELD: D(text)}})
        await _restore_counter(db, 3)

        floor = await queue._highest_published_fence()
        job = await queue.claim_next("worker-A")
        product = await db.products.find_one({"_id": pid})

        # The claim really acquires the product, which is what repairs the value.
        published = await w.publish_claim_fence(db, job)
        after_publish = await db.products.find_one({"_id": pid})
        summary = await w.process_product_job(db, job)
        after_run = await db.products.find_one({"_id": pid})
        return floor, job, product, published, after_publish, summary, after_run

    (floor, job, product, published,
     after_publish, summary, after_run) = _run(_with_db(scenario))

    assert floor == 0, (
        f"Decimal128({text}) has no usable order, so it must impose no floor; got {floor!r}"
    )
    assert job is not None, "an unorderable fence must not stop the queue"
    assert isinstance(product[w.CLAIM_SEQ_FIELD], D), "the fixture must store the raw value"

    # The acquisition repairs it, and the repaired value is THIS claim's valid generation.
    generation = job[q.CLAIM_SEQ_FIELD]
    assert q._is_generation(generation) is True, generation
    assert published == generation, published
    assert isinstance(after_publish[w.CLAIM_SEQ_FIELD], int), (
        f"the unorderable value must be replaced by an int, got "
        f"{type(after_publish[w.CLAIM_SEQ_FIELD])}"
    )
    assert after_publish[w.CLAIM_SEQ_FIELD] == generation

    # ... and the product is refreshable again, which is the whole point.
    assert summary["regenerated"] is True
    assert after_run.get("seoTitle"), "SEO must be written once the fence is repaired"
    assert after_run[w.CLAIM_SEQ_FIELD] == generation


def test_a_decimal128_fence_that_equals_an_integer_is_not_yet_replaced():
    """A fence equal to the current counter is NOT beaten by it; the next claim must exceed it.

    This is the trap in "Decimal128('9000') -> 9000": 9000 does not replace a stored 9000
    (``$max`` needs strictly greater), so a generation of exactly the floor would be issued
    and could never publish.
    """
    from bson.decimal128 import Decimal128 as D

    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one({"_id": pid}, {"$set": {w.CLAIM_SEQ_FIELD: D("9000")}})
        # Counter sitting exactly on the fence: the dangerous boundary.
        await _restore_counter(db, 9000)
        job = await queue.claim_next("worker-A")
        published = await w.publish_claim_fence(db, job)
        summary = await w.process_product_job(db, job)
        product = await db.products.find_one({"_id": pid})
        return job, published, summary, product

    job, published, summary, product = _run(_with_db(scenario))
    assert job[q.CLAIM_SEQ_FIELD] == 9001, "the issued generation must be strictly above 9000"
    assert published == 9001
    assert summary["regenerated"] is True
    assert product[w.CLAIM_SEQ_FIELD] == 9001


# =====================================================================
# Decimal128 boundaries: one dedicated case per value
# =====================================================================
# A per-value case rather than one aggregate block, so a regression names the exact value that
# broke. Finite representable values must NORMALIZE to the least generation that can replace
# them; unorderable values (NaN, sNaN, +-Infinity) and the unrepresentable one (above the int64
# counter ceiling) must fail CLOSED with None, which makes the caller refuse the claim.
DECIMAL128_BOUNDARIES = [
    # text,        expected floor, why
    ("9000",       9000, "finite integer: returned as itself, $inc lifts the next generation"),
    ("9000.5",     9001, "finite fraction: rounds UP, because $max needs strictly greater"),
    ("0.5",        1,    "finite fraction above zero: same rule"),
    ("0",          0,    "zero outranks nothing"),
    ("-1",         0,    "negative outranks nothing"),
    ("NaN",        None, "unorderable"),
    ("sNaN",       None, "unorderable (signalling NaN)"),
    ("Infinity",   None, "unorderable"),
    ("-Infinity",  None, "unorderable"),
    ("1E+30",      None, "unrepresentable: above MAX_GENERATION, $inc could never exceed it"),
]


@pytest.mark.parametrize(
    "text,expected,why", DECIMAL128_BOUNDARIES,
    ids=[case[0] for case in DECIMAL128_BOUNDARIES],
)
def test_each_decimal128_boundary_normalizes_or_fails_closed(text, expected, why):
    """Decimal128(<text>) -> the least replacing generation, or None (refuse the claim)."""
    from bson.decimal128 import Decimal128 as D

    stored = D(text)
    floor = q._fence_floor_value(stored)

    if expected is None:
        assert floor is None, (
            f"Decimal128({text!r}) is {why} and must fail closed, got {floor!r}"
        )
        # Failing closed must also mean "refused", not "silently read as a generation".
        assert q._is_generation(floor) is False
        return

    assert floor == expected, f"Decimal128({text!r}) is {why}; expected {expected}, got {floor!r}"
    assert isinstance(floor, int) and not isinstance(floor, bool), floor
    assert 0 <= floor <= q.MAX_GENERATION, floor
    # The BSON value itself is never a usable generation.
    assert q._is_generation(stored) is False


# =====================================================================
# The acknowledged TORN READ between the two floor sources
# =====================================================================
# ``_claim_floor`` reads the published product fence and the open-claim generations in two
# separate reads. Standalone MongoDB has no cross-collection transaction to merge them, so the
# pair is NOT one snapshot: a change that lands BETWEEN the two reads can be missed by BOTH.
#
# It is worth being exact about what is and is not true, because the difference decides whether
# the design is sound.
#
#   NOT true, and not claimed anywhere below: that one of the two reads must see the generation.
#   The straddle measured in ``test_a_straddled_floor_costs_one_refused_claim_and_then_heals``
#   reads the published fence BEFORE the claim published it and the open-claim generations
#   AFTER that job closed. Neither read contains the generation and the floor comes back 0
#   against a stored fence of 9000. Any argument that assumes one of the two reads is complete
#   is therefore wrong, and the straddle test is the measurement that refutes it.
#
#   True, and sufficient: a generation stays visible to the floor for as long as its claim can
#   still write. While the claim is OPEN the generation is on the job row, which
#   ``_highest_open_claim_generation`` reads; publishing happens only while the claim is still
#   open (``publish_claim_fence`` requires it), so the product keeps the number after the job
#   closes; and a claim that closes without ever publishing cannot write at all, because
#   completion, failure and recovery all clear the lease token. So no generation that could
#   still reach a product is missing from both reads at the time it matters -- but there is no
#   single INSTANT at which both facts hold for one pair of reads.
#
# What makes the miss survivable is the write path, not the reads: ``publish_claim_fence`` is
# ``$max``, so a below-fence generation can neither lower a product's fence nor take ownership
# of it, and every SEO write requires equality with that fence. A torn floor therefore costs one
# refused claim, which heals on the next -- never a permanent freeze, never an unfenced write.
#
# Both tests below are deterministic SIMULATIONS of a chosen interleaving against a real
# database: the read results are injected. Neither is a live multi-process race.


def test_both_reads_sampled_at_the_same_instant_still_see_the_generation():
    """Per-instant only: a PAIR of reads taken together always contains the generation.

    This says nothing about production. ``_claim_floor`` takes its two reads at two different
    moments, which is exactly how the straddled test below misses the generation in both.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        await _restore_counter(db, 3)
        job = await queue.claim_next("worker-A")
        assert job is not None

        # 1. Before the publish: no fence yet, but the OPEN claim carries the generation.
        open_before = await queue._highest_open_claim_generation()
        published_before = await queue._highest_published_fence()

        # 2. The publish lands while the job is still PROCESSING: both reads see it.
        await w.publish_claim_fence(db, job)
        open_during = await queue._highest_open_claim_generation()
        published_during = await queue._highest_published_fence()

        # 3. The job completes: the open read loses it, the published fence keeps it.
        await queue.complete(job)
        open_after = await queue._highest_open_claim_generation()
        published_after = await queue._highest_published_fence()

        return (job, open_before, published_before, open_during, published_during,
                open_after, published_after)

    (job, open_before, published_before, open_during, published_during,
     open_after, published_after) = _run(_with_db(scenario))
    generation = job[q.CLAIM_SEQ_FIELD]

    assert max(open_before, published_before) == generation, (
        "before the publish the generation is visible through the open claim"
    )
    assert max(open_during, published_during) == generation, (
        "the publish happens while the job is still open, so both reads overlap here"
    )
    assert max(open_after, published_after) == generation, (
        "after completion the generation is visible through the published fence"
    )


def test_a_straddled_floor_costs_one_refused_claim_and_then_heals():
    """Deterministically reproduce the tear and measure exactly what it costs.

    The straddle is built from REAL snapshots: the published read is taken BEFORE the fence
    exists, and the open-claim read AFTER the job closed -- the worst pair the two separate
    reads can produce. The counters are then restored, so the fence (9000) sits far above them.

    With that torn floor the queue issues a generation far below the stored fence, which
    ``$max`` can never replace. The claim is therefore REFUSED: nothing is published, no SEO
    is written, the stored fence is untouched -- no silent corruption. The next claim reads
    the fences normally, is seeded above 9000, and succeeds.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        await _restore_counter(db, 8999)
        job_a = await queue.claim_next("worker-A")
        generation = job_a[q.CLAIM_SEQ_FIELD]

        # --- the two halves of the straddle, captured where the change would be lost ------
        published_half = await queue._highest_published_fence()   # before the publish: 0
        await w.publish_claim_fence(db, job_a)
        await queue.complete(job_a)
        open_half = await queue._highest_open_claim_generation()  # after completion: 0

        # A restore from an older backup lands: the counter drops below the fence.
        await _restore_counter(db, 3)
        # A new refresh is requested for the same product, so there is a job to claim.
        await queue.enqueue(q.ENTITY_PRODUCT, str(pid), "product_updated")

        real_published = q.SEORefreshQueue._highest_published_fence
        real_open = q.SEORefreshQueue._highest_open_claim_generation

        async def torn_published(self):
            return published_half                   # the stale "no fence yet" snapshot

        async def torn_open(self):
            return open_half                        # the stale "no open claim" snapshot

        q.SEORefreshQueue._highest_published_fence = torn_published
        q.SEORefreshQueue._highest_open_claim_generation = torn_open
        try:
            torn_floor = await queue._claim_floor()
            torn = await queue.claim_next("worker-B")
        finally:
            q.SEORefreshQueue._highest_published_fence = real_published
            q.SEORefreshQueue._highest_open_claim_generation = real_open

        # The torn claim cannot publish, and cannot write SEO.
        publish_result = await w.publish_claim_fence(db, torn)
        after_refusal = await db.products.find_one({"_id": pid})
        raised = None
        try:
            await w.process_product_job(db, torn)
        except Exception as exc:
            raised = type(exc).__name__

        # The abandoned claim is handed back, as a worker does after LeaseLostError.
        released = await queue.release_claim(torn)

        # --- the next claim, with healthy reads, must survive the restore ----------------
        healthy_floor = await queue._claim_floor()
        recovery = await queue.claim_next("worker-C")
        summary = await w.process_product_job(db, recovery)
        product = await db.products.find_one({"_id": pid})
        return dict(generation=generation, published_half=published_half, open_half=open_half,
                    torn_floor=torn_floor, torn=torn, publish_result=publish_result,
                    after_refusal=after_refusal, raised=raised, released=released,
                    healthy_floor=healthy_floor, recovery=recovery, summary=summary,
                    product=product)

    r = _run(_with_db(scenario))
    fence_of_a = r["generation"]

    # The tear is REAL: neither half of the straddle saw A's generation.
    assert r["published_half"] == 0, "the published read was taken before the fence existed"
    assert r["open_half"] == 0, "the open read was taken after the job closed"
    assert r["torn_floor"] == 0, f"the straddled floor is 0, got {r['torn_floor']!r}"

    # Consequence: one claim is issued a generation below the stored fence.
    torn = r["torn"]
    assert torn is not None, "the torn read still issues a claim; it does not block the queue"
    assert torn[q.CLAIM_SEQ_FIELD] < fence_of_a, (
        "the torn claim's generation is below the stored fence -- this is the damage"
    )

    # ... and the PRODUCT is protected by ``$max``: the below-fence publish is a no-op on a
    # higher stored value, so it cannot lower the fence or take ownership of the product.
    assert r["publish_result"] == torn[q.CLAIM_SEQ_FIELD], (
        "the torn claim believes it published; the protection is $max, not the return value"
    )
    assert r["after_refusal"][w.CLAIM_SEQ_FIELD] == fence_of_a, (
        "the stored fence must NOT be lowered by the below-fence publish"
    )
    _assert_no_seo_written(r["after_refusal"])
    assert r["raised"] == "LeaseLostError", (
        f"the refused claim must surface as LeaseLostError, got {r['raised']!r}"
    )

    # ... and it HEALS on the next claim, because the fence is visible to both reads again.
    assert r["released"] is True, "the refused claim must be releasable by its owner"
    assert r["healthy_floor"] == fence_of_a, f"the healthy floor is {r['healthy_floor']!r}"
    recovery = r["recovery"]
    assert recovery is not None, "the queue must keep working after the tear"
    assert recovery[q.CLAIM_SEQ_FIELD] > fence_of_a, (
        "the recovered claim must outrank the stored fence"
    )
    assert r["summary"]["regenerated"] is True
    assert r["product"].get("seoTitle"), "SEO must be written after recovery"
    assert r["product"][w.CLAIM_SEQ_FIELD] == recovery[q.CLAIM_SEQ_FIELD]


_UNPATCHED = object()


@contextlib.asynccontextmanager
async def _stale_floor(published, open_claims=_UNPATCHED):
    """Drive ``_claim_floor`` with STALE read results, as a real torn read does.

    ``published`` is what the published-fence read returns; ``open_claims`` is what the
    open-claim read returns, or omitted to leave that read real. This is a simulation: it
    replaces the two reads on the class for the duration of the block and restores them
    afterwards. It does not create a concurrent process.
    """
    real_published = q.SEORefreshQueue._highest_published_fence
    real_open = q.SEORefreshQueue._highest_open_claim_generation

    async def stale_published(self):
        return published

    q.SEORefreshQueue._highest_published_fence = stale_published
    if open_claims is not _UNPATCHED:
        async def stale_open(self):
            return open_claims

        q.SEORefreshQueue._highest_open_claim_generation = stale_open
    try:
        yield
    finally:
        q.SEORefreshQueue._highest_published_fence = real_published
        q.SEORefreshQueue._highest_open_claim_generation = real_open


async def _refusal_of(db, job):
    """Run ``process_product_job`` and return its refusal, or None if it WROTE."""
    try:
        await w.process_product_job(db, job)
    except w.LeaseLostError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def test_repeated_straddles_never_let_a_stale_claim_write():
    """Two claims issued BELOW one published fence, both refused, and the next one heals.

    The single-straddle test above proves one torn floor costs one refused claim. This one
    repeats the straddle against the same already-published fence -- once with both halves of
    the pair stale, once with only the published half stale -- and checks each property the
    design relies on:

      1. both claims receive a generation below the published fence;
      2. each one attempts to publish and the PRODUCT write fence rejects it (``$max`` cannot
         take a below-fence number, so the stored fence never moves);
      3. neither claim modifies a single field of the product;
      4. a later claim reads the published fence and receives a STRICTLY HIGHER generation;
      5. that later claim publishes and its SEO write lands.

    It also checks the two ways a stale claim could come back to life -- an orderly
    ``release_claim`` and an expired-lease ``recover_abandoned`` -- and proves that neither
    makes it eligible to write. Deterministic simulation, not a live multi-process race.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        r = {"stale": []}

        # ---- a fence really is published on the product: generation 9000 ----------------
        await _restore_counter(db, 8999)
        first = await queue.claim_next("worker-A")
        r["published_before_any_fence"] = await queue._highest_published_fence()  # 0: not yet
        r["first_publish"] = await w.publish_claim_fence(db, first)
        await queue.complete(first)
        r["open_after_first_close"] = await queue._highest_open_claim_generation()  # 0: closed
        r["fence"] = (await db.products.find_one({"_id": pid}))[w.CLAIM_SEQ_FIELD]

        # A refresh is requested, then a restore puts the counter back far below the fence.
        await queue.enqueue(q.ENTITY_PRODUCT, str(pid), "product_updated")
        await _restore_counter(db, 3)
        r["product_before"] = await db.products.find_one({"_id": pid})

        # ---- stale claim 1: BOTH halves of the read pair miss 9000 ---------------------
        async with _stale_floor(r["published_before_any_fence"], r["open_after_first_close"]):
            r["floor_1"] = await queue._claim_floor()
            claim = await queue.claim_next("worker-S1")
        entry = {"job": claim, "generation": claim[q.CLAIM_SEQ_FIELD]}
        entry["publish"] = await w.publish_claim_fence(db, claim)
        entry["after_publish"] = await db.products.find_one({"_id": pid})
        entry["refusal"] = await _refusal_of(db, claim)
        entry["after_write"] = await db.products.find_one({"_id": pid})
        # An orderly shutdown hands the claim back: this must not re-arm it.
        entry["release"] = await queue.release_claim(claim)
        entry["job_after_release"] = await db[q.COLLECTION_NAME].find_one({"_id": claim["_id"]})
        entry["refusal_after_release"] = await _refusal_of(db, claim)
        entry["after_release"] = await db.products.find_one({"_id": pid})
        r["stale"].append(entry)

        # ---- stale claim 2: only the PUBLISHED half is stale, the open read is REAL -----
        # The released job is PENDING and still carries its generation, so the live open read
        # is non-zero here. That is the point: even the real half cannot lift the floor above
        # a published fence the other half missed.
        r["open_before_2"] = await queue._highest_open_claim_generation()
        async with _stale_floor(r["published_before_any_fence"]):
            r["floor_2"] = await queue._claim_floor()
            claim = await queue.claim_next("worker-S2")
        entry = {"job": claim, "generation": claim[q.CLAIM_SEQ_FIELD]}
        entry["publish"] = await w.publish_claim_fence(db, claim)
        entry["after_publish"] = await db.products.find_one({"_id": pid})
        entry["refusal"] = await _refusal_of(db, claim)
        entry["after_write"] = await db.products.find_one({"_id": pid})
        # Its lease expires and recovery hands the job back: this must not re-arm it either.
        await _expire_the_lease(db, claim["_id"])
        entry["recovered"] = await queue.recover_abandoned()
        entry["job_after_recovery"] = await db[q.COLLECTION_NAME].find_one({"_id": claim["_id"]})
        entry["refusal_after_recovery"] = await _refusal_of(db, claim)
        entry["after_recovery"] = await db.products.find_one({"_id": pid})
        r["stale"].append(entry)

        # ---- a later claim with healthy reads must heal the whole thing -----------------
        r["healthy_floor"] = await queue._claim_floor()
        health = await queue.claim_next("worker-S3")
        r["health_generation"] = health[q.CLAIM_SEQ_FIELD]
        r["health_publish"] = await w.publish_claim_fence(db, health)
        r["health_summary"] = await w.process_product_job(db, health)
        r["health_product"] = await db.products.find_one({"_id": pid})
        return r

    r = _run(_with_db(scenario))
    fence = r["fence"]
    first_stale, second_stale = r["stale"]

    # Premise: a real fence is published, then the counter is restored far below it.
    assert r["first_publish"] == 9000, r["first_publish"]
    assert fence == 9000, fence
    assert r["published_before_any_fence"] == 0, "the fence did not exist when that read ran"
    assert r["open_after_first_close"] == 0, "the closed job no longer carries it to this read"

    # (1) TWO successive claims were issued below the already-published fence.
    assert r["floor_1"] == 0, f"both halves stale must give floor 0, got {r['floor_1']!r}"
    assert r["floor_2"] == r["open_before_2"] == first_stale["generation"], (
        "the second straddle missed only the published half, so its floor is exactly the live "
        f"open claim's generation ({r['open_before_2']!r} vs {r['floor_2']!r})"
    )
    for entry in r["stale"]:
        assert entry["job"] is not None, "a torn floor still issues a claim"
        assert entry["generation"] < fence, (
            f"generation {entry['generation']} is below the published fence {fence} -- the damage"
        )
    assert first_stale["generation"] != second_stale["generation"], (
        "each straddle issues its own generation; these are not the same claim twice"
    )

    # (2) + (3) Each stale claim published, the product did not move, and no field changed.
    for entry in r["stale"]:
        assert entry["publish"] == entry["generation"], (
            "publish reports the claim's own generation even when the product did not move: "
            "the protection is $max, not the return value"
        )
        assert entry["after_publish"][w.CLAIM_SEQ_FIELD] == fence, (
            "a below-fence publish must not lower or take over the stored fence"
        )
        assert entry["refusal"] is not None, "the stale claim's SEO write must be refused"
        assert "LeaseLostError" in entry["refusal"], entry["refusal"]
        _assert_no_seo_written(entry["after_write"])
        _assert_no_seo_written(entry["after_publish"])
        # No SEO content and no fence may move while a stale claim runs. The OWNERSHIP
        # fields are deliberately excluded from this comparison: releasing ownership is a
        # legitimate change to the same document (``seoOwnerToken``/``seoOwnerDeadline``
        # move to null when the claim hands the product back), and it grants the stale
        # claim nothing. Everything the claim is forbidden to touch is asserted separately
        # by _assert_no_seo_written above and by the fence checks below.
        assert _content_and_fence(entry["after_write"]) == _content_and_fence(
            r["product_before"]
        ), "no SEO content and no fence may change while a stale claim runs"

    # Release and recovery clear the lease token, which is the only thing that could let these
    # claims write again -- so neither brings a stale claim back to life.
    assert first_stale["release"] is True, "an orderly shutdown releases its own claim"
    released_job = first_stale["job_after_release"]
    assert released_job["status"] == q.STATUS_PENDING, released_job["status"]
    assert released_job["leaseToken"] is None, "release must clear the token"
    assert first_stale["refusal_after_release"] is not None, (
        "a released claim must NOT become eligible to write again"
    )
    assert "LeaseLostError" in first_stale["refusal_after_release"]
    assert _content_and_fence(first_stale["after_release"]) == _content_and_fence(
        r["product_before"]
    ), "nothing may be written after a release"

    assert second_stale["recovered"] >= 1, "the expired lease must be recovered"
    recovered_job = second_stale["job_after_recovery"]
    assert recovered_job["status"] == q.STATUS_RETRY, recovered_job["status"]
    assert recovered_job["leaseToken"] is None, "recovery must clear the token"
    assert recovered_job.get(q.CLAIM_SEQ_FIELD) == second_stale["generation"], (
        "recovery keeps the generation, so the floor still counts it"
    )
    assert second_stale["refusal_after_recovery"] is not None, (
        "a recovered claim must NOT become eligible to write again"
    )
    assert "LeaseLostError" in second_stale["refusal_after_recovery"]
    assert _content_and_fence(second_stale["after_recovery"]) == _content_and_fence(
        r["product_before"]
    ), "nothing may be written after a recovery"

    # (4) A later claim reads the published fence and is issued a STRICTLY higher generation.
    assert r["healthy_floor"] == fence, (
        f"with healthy reads the floor is the published fence, got {r['healthy_floor']!r}"
    )
    assert r["health_generation"] > fence, (
        f"the later claim must outrank the fence {fence}, got {r['health_generation']}"
    )

    # (5) ... and it publishes and writes.
    assert r["health_publish"] == r["health_generation"]
    assert r["health_product"][w.CLAIM_SEQ_FIELD] == r["health_generation"]
    assert r["health_summary"]["regenerated"] is True
    assert r["health_product"].get("seoTitle"), "the SEO write must land once the floor is sound"


def test_a_torn_read_refuses_the_claim_when_a_floor_source_is_unreadable():
    """A failing read refuses the claim rather than guessing a floor below it."""
    async def scenario(db):
        pid, queue = await _ready(db)
        await _restore_counter(db, 3)

        real_published = q.SEORefreshQueue._highest_published_fence
        real_open = q.SEORefreshQueue._highest_open_claim_generation
        out = {}

        async def failing_published(self):
            return None

        q.SEORefreshQueue._highest_published_fence = failing_published
        try:
            out["job_a"] = await queue.claim_next("worker-A")
        finally:
            q.SEORefreshQueue._highest_published_fence = real_published

        async def failing_open(self):
            return None

        q.SEORefreshQueue._highest_open_claim_generation = failing_open
        try:
            out["job_b"] = await queue.claim_next("worker-A")
        finally:
            q.SEORefreshQueue._highest_open_claim_generation = real_open

        out["job_c"] = await queue.claim_next("worker-A")
        product = await db.products.find_one({"_id": pid})
        return out, product

    out, product = _run(_with_db(scenario))
    assert out["job_a"] is None, "an unreadable published floor must refuse the claim"
    assert out["job_b"] is None, "an unreadable open-claim floor must refuse the claim"
    assert out["job_c"] is not None, "the refusal is transient: a healthy read claims normally"
    assert product.get(w.CLAIM_SEQ_FIELD) is None, "a refused claim must not publish a fence"
    assert product.get("seoTitle") is None
