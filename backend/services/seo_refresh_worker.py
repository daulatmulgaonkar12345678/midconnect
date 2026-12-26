"""
SEO REFRESH WORKER
==================

Processes ``seo_refresh_jobs`` (see seo_refresh_queue.py).

For each claimed job it:
  1. reloads the CURRENT product from MongoDB (never trusts the event payload),
  2. regenerates the stored SEO fields only when the product is missing them or
     they are outdated (``SEOService.should_regenerate_seo``),
  3. records freshness markers on the product (seoSourceUpdatedAt, seoFreshAt),
  4. marks the job complete via the queue's stale-write-safe ``complete``.

Failures are classified (D3, 2026-12-20). Each outcome records ``failureClass`` on
the job so the three cases are distinguishable in the queue and in the logs:

  * permanent  -- the job can never succeed for this input: product deleted, product
                  has no name to generate from, malformed id, unsupported entity.
                  FAILED immediately with ``failureReason`` set; never retried.
  * transient  -- database/network/unknown fault, or the source changed while SEO
                  was generated. RETRY with the documented bounded backoff, then
                  FAILED with ``retryExhausted`` once maxAttempts is reached.
  * quality    -- generation succeeded but the quality gate REJECTED the text. The
                  REJECTED status and ``seoAttemptedVersion`` are persisted on the
                  product, nothing is retried, and the product is retried only when
                  its source changes or a newer SEO version is released.

A quality rejection is NOT a retryable failure: re-running the same generation on
the same source would produce the same rejected text.

Processing a job more than once is safe: regeneration is a pure function of the
current product, and the markers only move forward to the source timestamp.

Worker lifecycle
----------------
``SEORefreshWorker.start()`` creates ONE asyncio task per process. ``stop()``
sets a stop event and awaits the task. The loop polls with a bounded idle sleep,
never busy-waits, recovers abandoned leases periodically, and survives
temporary database errors by backing off. Several app instances may run it:
claiming is atomic in MongoDB.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from bson import ObjectId

from services import seo_cache_invalidation
from services import seo_refresh_queue as q
from services.seo_content_validation import (
    SEO_STATUS_APPROVED,
    SEO_STATUS_REJECTED,
    content_version,
    validate_product_seo,
)

logger = logging.getLogger("seo_refresh_worker")

IDLE_SLEEP_SECONDS = 5.0
ERROR_BACKOFF_SECONDS = 10.0
RECOVERY_INTERVAL_SECONDS = 60.0


class PermanentJobError(Exception):
    """A job that can never succeed (for example the product was deleted).

    ``reason`` is a short machine-readable cause (``q.PERMANENT_REASON_*``). It is
    recorded on the job so the admin view and the logs can tell a deleted product
    from an unusable one, without parsing the message.
    """

    def __init__(self, message: str, *, reason: Optional[str] = None):
        super().__init__(message)
        self.reason = reason


class LeaseLostError(Exception):
    """
    This claim no longer owns the job (its lease expired and was taken over).
    Its generated SEO must not be persisted. The new owner does the work.
    """


class StaleSourceError(Exception):
    """
    The product source changed while SEO was being generated, so the generated
    SEO is stale and was NOT persisted. Retryable: the next run regenerates from
    the current source, and the product stays eligible for refresh.
    """


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# Machine-readable outcome of one processed job, returned in the summary dict and
# recorded on the job by the worker loop. Never derived from error text.
OUTCOME_APPROVED = "APPROVED"
OUTCOME_QUALITY_REJECTED = "QUALITY_REJECTED"
OUTCOME_UP_TO_DATE = "UP_TO_DATE"
OUTCOME_MANUAL_OVERRIDE = "MANUAL_OVERRIDE"
OUTCOME_ALREADY_REJECTED = "ALREADY_REJECTED"
OUTCOME_SOURCE_SOFT_DELETED = "SOURCE_SOFT_DELETED"


def _source_is_soft_deleted(product: Dict[str, Any]) -> bool:
    """True when the product carries an explicit soft-deletion signal.

    Mirrors the product-level clause of the public visibility policy
    (``isDeleted is not True`` and ``deletedAt is None``). It is read here only to
    stop generating SEO for a product buyers cannot see; it never decides
    visibility itself, which stays in the publication policy.
    """
    return product.get("isDeleted") is True or product.get("deletedAt") is not None


async def _duplicate_texts(db, oid: ObjectId) -> list:
    """Normalised description and content already used by OTHER products."""
    texts = []
    async for other in db.products.find(
        {"_id": {"$ne": oid}},
        {"seoDescription": 1, "seoContent": 1},
    ):
        for field in ("seoDescription", "seoContent"):
            value = other.get(field)
            if value:
                texts.append(" ".join(value.lower().split()))
    return texts


async def process_product_job(db, job: Dict[str, Any], owns_lease=None) -> Dict[str, Any]:
    """
    Refresh SEO for one product from its CURRENT source data.

    Returns a small summary dict. Raises PermanentJobError when the product
    no longer exists. Other exceptions are retryable.

    ``owns_lease`` is an optional async callable. It is checked immediately
    before every product write. When it returns False the claim has lost its
    lease, so nothing is persisted and LeaseLostError is raised.
    """
    from services.seo_service import seo_service, SEO_VERSION
    from services.seo_source_fingerprint import PRODUCT_SOURCE_FIELDS, compute_seo_source_fingerprint

    product_id = job["entityId"]
    try:
        oid = ObjectId(product_id)
    except Exception as exc:  # invalid id can never succeed
        raise PermanentJobError(
            f"invalid product id: {product_id!r}",
            reason=q.PERMANENT_REASON_PRODUCT_INVALID,
        ) from exc

    # Taken BEFORE reading the source. Any source change that lands after this
    # instant is newer than the freshness marker, so the reconciler still sees it.
    snapshot_at = _utcnow()

    product = await db.products.find_one({"_id": oid})
    if product is None:
        raise PermanentJobError(
            "product not found", reason=q.PERMANENT_REASON_PRODUCT_MISSING
        )
    if _source_is_soft_deleted(product):
        # A soft-deleted product is invisible to buyers and has no public SEO. The
        # job is closed WITHOUT a permanent failure and without regenerating, so a
        # deleted product does not accumulate FAILED jobs or burn retries; the
        # reconciler also stops selecting it (see _stale_filter).
        logger.info(
            "SEO refresh skipped for product %s: source soft-deleted (isDeleted=%r, deletedAt=%r)",
            product_id, product.get("isDeleted"), product.get("deletedAt"),
        )
        return {
            "productId": product_id,
            "productSlug": product.get("slug"),
            "regenerated": False,
            "outcome": OUTCOME_SOURCE_SOFT_DELETED,
        }

    category = None
    if product.get("categoryId") is not None:
        category = await db.categories.find_one({"_id": product["categoryId"]})
    category_name = category.get("name") if category else None
    # Category version the SEO is generated against. Stamped on the product below
    # so publication can verify it. A missing version stamps None: fail closed.
    from services.seo_category_events import _version_or_none
    category_version = _version_or_none(category.get("seoVersion")) if category else None

    # Fingerprint of the snapshot we are about to generate from. It is stored with
    # the generated SEO, so a later source change makes it differ and forces a rerun.
    fingerprint = compute_seo_source_fingerprint(product, category_name, product.get("categoryId"))
    source_changed = product.get("seoSourceFingerprint") != fingerprint

    regenerated = False
    update: Dict[str, Any] = {}
    # Manually edited SEO is never overwritten, even when the source changed.
    if not product.get("seoManuallyEdited") and (
        source_changed or seo_service.should_regenerate_seo(product)
    ):
        if not product.get("name"):
            # Nothing to generate SEO from: permanent, not retried.
            raise PermanentJobError(
                "product has no name", reason=q.PERMANENT_REASON_PRODUCT_INVALID
            )
        existing_slugs = await db.products.distinct(
            "slug", {"_id": {"$ne": oid}}
        )
        update.update({
            "seoTitle": seo_service.generate_seo_title(product["name"], category_name),
            "seoDescription": seo_service.generate_seo_description(product["name"], category_name, 0),
            "seoContent": seo_service.generate_seo_content(
                product["name"], category_name, product.get("specifications", {}),
                product.get("description"), 0, []
            ),
            # NOTE: seoVersion is deliberately NOT written here. It means "the
            # version whose rules produced SEO that PASSED validation", so it is
            # decided below, after validate_product_seo has run. Generation
            # success alone never advances it.
            "seoGeneratedAt": _utcnow().isoformat(),
            "seoSourceFingerprint": fingerprint,
        })
        if not product.get("slug"):
            update["slug"] = seo_service.generate_seo_slug(product["name"], category_name, existing_slugs)
        regenerated = True

    # Rule-based approval of the SEO text as it will be stored. Generation success
    # never implies approval: the status comes from validate_product_seo only.
    # Manual SEO is validated too, but its text is never overwritten here.
    stored = {
        "seo_title": update.get("seoTitle", product.get("seoTitle") or ""),
        "seo_description": update.get("seoDescription", product.get("seoDescription") or ""),
        "seo_content": update.get("seoContent", product.get("seoContent") or ""),
    }
    duplicate_of = await _duplicate_texts(db, oid)
    validation_status, validation_errors = validate_product_seo(
        product,
        seo_title=stored["seo_title"],
        seo_description=stored["seo_description"],
        seo_content=stored["seo_content"],
        duplicate_of=duplicate_of,
    )
    content_ver = content_version(
        stored["seo_title"], stored["seo_description"], stored["seo_content"]
    )
    validation = {
        "seoValidationStatus": validation_status,
        "seoValidationErrors": validation_errors,
        "seoValidatedAt": snapshot_at,
        "seoContentVersion": content_ver,
        # The approval binds to the exact text it validated. Written in the SAME
        # conditional update as the status, so a stored APPROVED always names the
        # stored text. Cleared whenever the text is not approved: publication must
        # never fall back to an earlier approval of different text.
        "seoValidatedContentVersion": (
            content_ver if validation_status == SEO_STATUS_APPROVED else None
        ),
    }

    # Atomic source guard. The product must still hold exactly the source values
    # this SEO was generated from. It is part of the SAME conditional update as the
    # generated fields and freshness markers, so no source edit can land between a
    # check and the write. A missing field is matched as null.
    source_guard: Dict[str, Any] = {"_id": oid}
    for field in tuple(PRODUCT_SOURCE_FIELDS) + ("categoryId", "slug"):
        source_guard[field] = product.get(field)

    # seoFreshAt is the snapshot time, not the write time, so a source change that
    # arrived during generation stays newer than the marker and is not hidden.
    source_ts = job.get("sourceUpdatedAt") or snapshot_at
    markers = {
        "seoSourceUpdatedAt": source_ts,
        "seoFreshAt": snapshot_at,
        "seoCategoryVersion": category_version,
        **validation,
    }

    # Version bookkeeping (2026-12-20). Two distinct facts, never conflated:
    #
    #   seoVersion          the newest version whose generated SEO was APPROVED by
    #                       the quality gate. Only this advances on approval, so a
    #                       product can never be labelled with a version it failed.
    #   seoAttemptedVersion the newest version we actually generated for, whether or
    #                       not it passed. Recorded for EVERY generation so the
    #                       reconciler can tell "never tried V_current" (enqueue)
    #                       from "tried V_current and the text was rejected" (stop).
    #
    # A rejected product therefore keeps its old seoVersion, stays eligible for a
    # retry when its source changes, and is retried automatically when a newer
    # SEO_VERSION is released - without being re-queued on every tick in between.
    # Recorded on EVERY run, including one that deliberately left manual SEO alone.
    # Otherwise a manually edited product below the deployed version would look like
    # "never attempted" on every tick and be re-enqueued forever.
    markers["seoAttemptedVersion"] = SEO_VERSION
    if regenerated:
        if validation_status == SEO_STATUS_APPROVED:
            markers["seoVersion"] = SEO_VERSION
        else:
            # Quality-gate rejection: not an infrastructure failure. seoVersion stays
            # put, seoAttemptedVersion advances, so this product is not re-queued on
            # the next tick. It returns only when its source changes or a newer SEO
            # version is released. Logged at info level with the rule names, because
            # that is a content/policy outcome, not an error.
            logger.info(
                "SEO refresh product %s: quality gate REJECTED v%s (%s); "
                "seoVersion stays %r, seoAttemptedVersion -> %s",
                product_id, SEO_VERSION,
                ", ".join(str(e) for e in (validation_errors or [])) or "no rules listed",
                product.get("seoVersion"), SEO_VERSION,
            )

    async def _fence() -> None:
        if owns_lease is not None and not await owns_lease():
            raise LeaseLostError("claim lost its lease before persisting SEO")

    if regenerated:
        # Generated fields are written only while the product is NOT manually edited.
        await _fence()
        result = await db.products.update_one(
            {**source_guard, "seoManuallyEdited": {"$ne": True}},
            {"$set": {**update, **markers}},
        )
        if result.matched_count == 1:
            slug = update.get("slug") or product.get("slug")
            return {
                "productId": product_id,
                "productSlug": slug,
                "regenerated": True,
                "outcome": (
                    OUTCOME_APPROVED
                    if validation_status == SEO_STATUS_APPROVED
                    else OUTCOME_QUALITY_REJECTED
                ),
            }

        # Nothing was written. This re-read only classifies WHY the atomic write
        # matched nothing; it never decides whether to write.
        current = await db.products.find_one({"_id": oid}, {"seoManuallyEdited": 1})
        if current is None:
            raise PermanentJobError(
                "product not found", reason=q.PERMANENT_REASON_PRODUCT_MISSING
            )
        if not current.get("seoManuallyEdited"):
            raise StaleSourceError("product source changed during SEO generation")
        # Manual protection was enabled mid-run: keep the manual SEO, no regeneration.
        regenerated = False
        update = {}

    # Freshness markers only, still guarded by the source values. Without the
    # guard, markers could mark stale SEO as fresh.
    manual_at_read = product.get("seoManuallyEdited") is True
    await _fence()
    result = await db.products.update_one(
        {**source_guard, "seoManuallyEdited": True if manual_at_read else {"$ne": True}},
        {"$set": markers},
    )
    if result.matched_count == 0:
        current = await db.products.find_one({"_id": oid})
        if current is None:
            raise PermanentJobError(
                "product not found", reason=q.PERMANENT_REASON_PRODUCT_MISSING
            )
        source_unchanged = all(current.get(f) == product.get(f) for f in source_guard if f != "_id")
        if current.get("seoManuallyEdited") is True and source_unchanged:
            # Only manual protection changed: keep the manual SEO, write nothing further.
            return {
                "productId": product_id,
                "productSlug": product.get("slug"),
                "regenerated": False,
                "outcome": OUTCOME_MANUAL_OVERRIDE,
            }
        raise StaleSourceError("product source changed during SEO generation")

    slug = update.get("slug") or product.get("slug")
    if regenerated:
        outcome = (
            OUTCOME_APPROVED
            if validation_status == SEO_STATUS_APPROVED
            else OUTCOME_QUALITY_REJECTED
        )
    elif validation_status == SEO_STATUS_REJECTED:
        # Not regenerated (manual SEO kept, or already current) and the stored text
        # is REJECTED. The rejection is already recorded; nothing to retry.
        outcome = OUTCOME_ALREADY_REJECTED
    elif product.get("seoManuallyEdited"):
        outcome = OUTCOME_MANUAL_OVERRIDE
    else:
        outcome = OUTCOME_UP_TO_DATE
    return {
        "productId": product_id,
        "productSlug": slug,
        "regenerated": regenerated,
        "outcome": outcome,
    }


def _outcome_default(summary: Dict[str, Any]) -> str:
    """Outcome for a summary that carries none (kept for compatibility)."""
    return OUTCOME_APPROVED if summary.get("regenerated") else OUTCOME_UP_TO_DATE


class SEORefreshWorker:
    """One background loop per process. Start/stop are idempotent."""

    def __init__(self, db, worker_id: Optional[str] = None):
        self.db = db
        self.queue = q.SEORefreshQueue(db)
        self.worker_id = worker_id or q.worker_identity()
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running:
            return
        await self.queue.ensure_indexes()
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="seo-refresh-worker")
        logger.info("SEO refresh worker started (%s)", self.worker_id)

    async def stop(self, timeout: float = 10.0) -> None:
        if self._task is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(self._task, timeout=timeout)
        except asyncio.TimeoutError:
            self._task.cancel()
            logger.warning("SEO refresh worker cancelled after timeout")
        except asyncio.CancelledError:
            pass
        self._task = None
        logger.info("SEO refresh worker stopped")

    async def run_once(self) -> Optional[str]:
        """Claim and process at most one job. Returns the outcome status or None."""
        job = await self.queue.claim_next(self.worker_id)
        if job is None:
            return None
        heartbeat = asyncio.create_task(self._heartbeat(job))
        try:
            return await self._process_claimed(job)
        finally:
            heartbeat.cancel()

    async def _heartbeat(self, job: Dict[str, Any]) -> None:
        """Renew this claim's lease while it runs. Stops once the claim is lost."""
        interval = q.LEASE_SECONDS / 3
        while True:
            await asyncio.sleep(interval)
            if not await self.queue.renew_lease(job):
                logger.warning("SEO refresh job %s: lease lost during processing", job["_id"])
                return

    async def _process_claimed(self, job: Dict[str, Any]) -> str:
        try:
            if job.get("entityType") != q.ENTITY_PRODUCT:
                raise PermanentJobError(
                    f"unsupported entity type {job.get('entityType')!r}",
                    reason=q.PERMANENT_REASON_UNSUPPORTED_ENTITY,
                )
            async def owns_lease() -> bool:
                return await self.queue.owns_claim(job)

            summary = await process_product_job(self.db, job, owns_lease=owns_lease)
            # Purge the frontend cache for THIS product only. A failure here is
            # retryable: the job is not completed until the purge is confirmed.
            await seo_cache_invalidation.purge_product(
                summary["productId"], summary.get("productSlug")
            )
        except LeaseLostError:
            # Another claim owns the job now. Persist nothing and report the loss.
            logger.warning("SEO refresh job %s: lease lost, result discarded", job["_id"])
            return q.STATUS_LEASE_LOST
        except PermanentJobError as exc:
            # Permanent: the job can never succeed for this input. FAILED at once.
            return await self.queue.fail_permanent(job, exc, reason=exc.reason)
        except StaleSourceError as exc:
            # A lost race, not a data defect: retry under the normal bounded policy.
            logger.info("SEO refresh job %s: stale source, retrying: %s", job["_id"], exc)
            return await self.queue.fail_retryable(job, exc)
        except Exception as exc:  # retryable: never swallow silently
            return await self.queue.fail_retryable(job, exc)

        self._log_outcome(job, summary)
        completed = await self.queue.complete(job, extra=self._completion_extra(summary))
        if completed:
            return q.STATUS_COMPLETED
        # complete() re-arms or reports a lost claim; either way this claim did not finish.
        return q.STATUS_PENDING

    @staticmethod
    def _completion_extra(summary: Dict[str, Any]) -> Dict[str, Any]:
        """Classified outcome persisted with the completion, in the same update.

        A quality-gate rejection is recorded here (not as a failure) because the job
        itself did its work: the SEO was generated and judged. ``failureClass`` lets
        an operator filter "the gate rejected this text" apart from "the system
        broke", without reading error strings. It never changes the retry policy --
        nothing is retried by either path.
        """
        outcome = summary.get("outcome") or _outcome_default(summary)
        extra: Dict[str, Any] = {"outcome": outcome}
        if outcome == OUTCOME_QUALITY_REJECTED:
            extra["failureClass"] = q.FAILURE_CLASS_QUALITY_GATE
        elif outcome == OUTCOME_SOURCE_SOFT_DELETED:
            # The job itself succeeded; the product simply has nothing public to
            # optimise. Recorded as a reason, never as a failure class, so the admin
            # view cannot mistake a completed job for a permanent error.
            extra["closureReason"] = q.PERMANENT_REASON_PRODUCT_MISSING
        return extra

    @staticmethod
    def _log_outcome(job: Dict[str, Any], summary: Dict[str, Any]) -> None:
        """Log the classified outcome of a successful (non-raising) job.

        A quality-gate rejection is not an error: the SEO text was generated and
        judged, so this is informational. Everything else is routine bookkeeping.
        """
        outcome = summary.get("outcome") or _outcome_default(summary)
        if outcome == OUTCOME_QUALITY_REJECTED:
            logger.info(
                "SEO refresh job %s for product %s: quality-rejected (not retried; "
                "source change or a newer SEO version will make it eligible again)",
                job["_id"], summary.get("productId"),
            )
        elif outcome == OUTCOME_SOURCE_SOFT_DELETED:
            logger.info(
                "SEO refresh job %s for product %s: source soft-deleted, job closed",
                job["_id"], summary.get("productId"),
            )
        elif outcome in (OUTCOME_UP_TO_DATE, OUTCOME_MANUAL_OVERRIDE, OUTCOME_ALREADY_REJECTED):
            logger.debug(
                "SEO refresh job %s for product %s: %s, nothing written",
                job["_id"], summary.get("productId"), outcome,
            )

    async def _run(self) -> None:
        last_recovery = 0.0
        loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            try:
                now = loop.time()
                if now - last_recovery >= RECOVERY_INTERVAL_SECONDS:
                    await self.queue.recover_abandoned()
                    last_recovery = now

                outcome = await self.run_once()
                if outcome is None:
                    await self._sleep(IDLE_SLEEP_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Database unreachable or similar: back off, keep the process alive.
                logger.error("SEO refresh loop error: %s", q.sanitize_error(exc))
                await self._sleep(ERROR_BACKOFF_SECONDS)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
