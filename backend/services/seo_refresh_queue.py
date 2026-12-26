"""
SEO REFRESH QUEUE (durable, MongoDB-backed)
===========================================

Persists SEO refresh work so that it survives restarts, is claimed atomically
by at most one worker at a time, retries with bounded exponential backoff and
recovers abandoned claims.

Collection: ``seo_refresh_jobs``

Lifecycle (status values are the uppercase strings below):

    PENDING ──claim──▶ PROCESSING ──ok──────────▶ COMPLETED
       ▲                   │
       │                   ├─retryable, attempts left──▶ RETRY ──(next_attempt_at)──▶ claim
       │                   └─retryable/fatal, no attempts left──▶ FAILED
       └── lease expired (locked_at older than LEASE) ── recovered to RETRY

Deduplication
-------------
``dedupeKey`` = "<entityType>:<entityId>". A partial unique index covers only
*open* statuses (PENDING, RETRY, PROCESSING). Therefore:
  * at most one open job exists per entity (duplicates are coalesced), and
  * once a job is COMPLETED or FAILED a new change can always enqueue again.
Coalescing never loses the latest change: each enqueue bumps ``sourceVersion``
on the open job. Processing always reloads the source, so the newest data wins.

Stale-write protection
----------------------
A worker that finished a job records the ``sourceVersion`` it *claimed*. It
completes the job only if no newer change arrived meanwhile (``sourceVersion``
unchanged). Otherwise the job is re-armed to PENDING so the newer change is
processed. Callers therefore never mark newer data as fresh.

Consistency
-----------
The queue uses single-document atomic operations only. No multi-document
transactions are required. Failure window: if the source write succeeds but the
enqueue call fails, the change is not queued. The reconciliation service
(``seo_refresh_reconciler``) detects such drift and can re-enqueue it.

This module contains no request handling. It takes a Motor database handle; it
never creates its own client.
"""

from __future__ import annotations

import logging
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

logger = logging.getLogger("seo_refresh_queue")

COLLECTION_NAME = "seo_refresh_jobs"

STATUS_PENDING = "PENDING"
STATUS_PROCESSING = "PROCESSING"
STATUS_RETRY = "RETRY"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"

OPEN_STATUSES = (STATUS_PENDING, STATUS_RETRY, STATUS_PROCESSING)

# Returned when a state-changing call matched no row because this claim no longer
# owns the job (lease expired and recovered, or taken over). Never a success.
STATUS_LEASE_LOST = "LEASE_LOST"

# Failure classification (D3, 2026-12-20). The job STATUS already says whether a
# failure is retried (RETRY vs FAILED); ``failureClass`` says WHY, so an operator
# can tell a permanent data defect from a transient infrastructure fault without
# parsing free-text error messages. Informational only: it never drives the retry
# decision, which stays entirely in fail_retryable / fail_permanent.
#
#   permanent  The job can never succeed for this input (product deleted, no name,
#              malformed id). FAILED immediately, never retried.
#   transient  Database/network/unknown fault or a lost race (stale source). RETRY
#              with the documented bounded backoff, FAILED once maxAttempts is hit.
#   quality    Generation ran and the quality gate REJECTED the text. Not an
#              infrastructure failure and not retried: the product keeps its old
#              seoVersion and its recorded seoAttemptedVersion, and becomes eligible
#              again only when its source changes or a newer SEO version ships.
FAILURE_CLASS_PERMANENT = "permanent"
FAILURE_CLASS_TRANSIENT = "transient"
FAILURE_CLASS_QUALITY_GATE = "quality_rejected"
FAILURE_CLASSES = (FAILURE_CLASS_PERMANENT, FAILURE_CLASS_TRANSIENT, FAILURE_CLASS_QUALITY_GATE)

# Why a permanent job cannot succeed, recorded alongside failureClass so the admin
# view can distinguish "the product was deleted" from "the product is unusable".
PERMANENT_REASON_PRODUCT_MISSING = "product_missing"
PERMANENT_REASON_PRODUCT_INVALID = "product_invalid"
PERMANENT_REASON_UNSUPPORTED_ENTITY = "unsupported_entity"

ENTITY_PRODUCT = "product"

# Retry policy (documented): delay = min(BASE * 2 ** (attempt - 1), CAP)
# attempt is the attempt number that just failed (1-based).
RETRY_BASE_SECONDS = 30
RETRY_CAP_SECONDS = 6 * 60 * 60
DEFAULT_MAX_ATTEMPTS = 5

# A PROCESSING job whose lease is older than this is considered abandoned.
LEASE_SECONDS = 10 * 60

# Bounded error text persisted on the job (never stack traces, never secrets).
MAX_ERROR_CHARS = 300


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def retry_delay_seconds(failed_attempt: int) -> int:
    """Exponential backoff with a cap. failed_attempt is 1-based."""
    if failed_attempt < 1:
        failed_attempt = 1
    delay = RETRY_BASE_SECONDS * (2 ** (failed_attempt - 1))
    return int(min(delay, RETRY_CAP_SECONDS))


def sanitize_error(exc: BaseException) -> str:
    """Short, secret-free description of an error for storage."""
    name = type(exc).__name__
    message = str(exc) or ""
    # Strip anything that looks like a connection string or credential.
    for marker in ("mongodb://", "mongodb+srv://", "password", "secret", "token"):
        if marker in message.lower():
            message = "<redacted>"
            break
    text = f"{name}: {message}" if message else name
    return text[:MAX_ERROR_CHARS]


def dedupe_key(entity_type: str, entity_id: str) -> str:
    return f"{entity_type}:{entity_id}"


def worker_identity() -> str:
    """Stable-enough identity for one process; used in lock records."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class SEORefreshQueue:
    """Durable queue operations over the ``seo_refresh_jobs`` collection."""

    def __init__(self, db):
        self.db = db
        self.collection = db[COLLECTION_NAME]

    # ------------------------------------------------------------------ indexes
    async def ensure_indexes(self) -> None:
        """Idempotently create the queue indexes."""
        # At most one OPEN job per entity. Completed/failed jobs are excluded,
        # so future changes can always be enqueued.
        await self.collection.create_index(
            [("dedupeKey", ASCENDING)],
            unique=True,
            name="uniq_open_dedupeKey",
            partialFilterExpression={"status": {"$in": list(OPEN_STATUSES)}},
        )
        # Claim path: next runnable job by status and due time, then priority.
        await self.collection.create_index(
            [("status", ASCENDING), ("nextAttemptAt", ASCENDING), ("priority", DESCENDING)],
            name="claim_status_nextAttemptAt",
        )
        # Lease recovery: PROCESSING jobs by lock time.
        await self.collection.create_index(
            [("status", ASCENDING), ("lockedAt", ASCENDING)],
            name="recover_status_lockedAt",
        )
        # Entity lookups for diagnostics and reconciliation.
        await self.collection.create_index(
            [("entityType", ASCENDING), ("entityId", ASCENDING)],
            name="entity_lookup",
        )
        # Bounded retention and ordering by creation time.
        await self.collection.create_index(
            [("createdAt", ASCENDING)],
            name="createdAt_1",
        )

    # ------------------------------------------------------------- enqueue
    async def enqueue(
        self,
        entity_type: str,
        entity_id: str,
        event_type: str,
        *,
        priority: int = 5,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        source_updated_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Ensure an open refresh job exists for the entity.

        If an open job already exists it is coalesced: its sourceVersion is
        bumped, its event type recorded and it is made runnable now (if it was
        only waiting in RETRY). A PROCESSING job is bumped too, so the worker
        will notice the newer version on completion and re-arm.
        """
        key = dedupe_key(entity_type, entity_id)
        now = utcnow()
        source_ts = source_updated_at or now

        update_existing = {
            "$set": {
                "eventType": event_type,
                "updatedAt": now,
                "priority": priority,
                "sourceUpdatedAt": source_ts,
            },
            "$inc": {"sourceVersion": 1},
        }

        # Try to coalesce into an open job first (atomic update).
        existing = await self.collection.find_one_and_update(
            {"dedupeKey": key, "status": {"$in": list(OPEN_STATUSES)}},
            update_existing,
            return_document=ReturnDocument.AFTER,
        )
        if existing is not None:
            # A RETRY job should run now, since the source just changed.
            if existing.get("status") == STATUS_RETRY:
                await self.collection.update_one(
                    {"_id": existing["_id"], "status": STATUS_RETRY},
                    {"$set": {"status": STATUS_PENDING, "nextAttemptAt": now, "updatedAt": now}},
                )
                existing["status"] = STATUS_PENDING
            logger.debug("SEO refresh coalesced for %s", key)
            return existing

        doc = {
            "dedupeKey": key,
            "entityType": entity_type,
            "entityId": entity_id,
            "eventType": event_type,
            "status": STATUS_PENDING,
            "priority": priority,
            "attempts": 0,
            "maxAttempts": max_attempts,
            "sourceVersion": 1,
            "sourceUpdatedAt": source_ts,
            "createdAt": now,
            "updatedAt": now,
            "nextAttemptAt": now,
            "lockedAt": None,
            "lockedBy": None,
            "lastError": None,
            "completedAt": None,
            "completedSourceVersion": None,
        }
        try:
            result = await self.collection.insert_one(doc)
            doc["_id"] = result.inserted_id
            return doc
        except DuplicateKeyError:
            # Another writer opened a job between our find and insert: coalesce.
            return await self.enqueue(
                entity_type,
                entity_id,
                event_type,
                priority=priority,
                max_attempts=max_attempts,
                source_updated_at=source_ts,
            )

    # ----------------------------------------------------------- claim
    async def claim_next(self, worker_id: str) -> Optional[Dict[str, Any]]:
        """
        Atomically claim the next runnable job.

        Runnable = (PENDING or RETRY) and nextAttemptAt <= now. Uses
        find_one_and_update so two workers can never claim the same document.
        """
        now = utcnow()
        return await self.collection.find_one_and_update(
            {
                "status": {"$in": [STATUS_PENDING, STATUS_RETRY]},
                "nextAttemptAt": {"$lte": now},
            },
            {
                "$set": {
                    "status": STATUS_PROCESSING,
                    "lockedAt": now,
                    "lockedBy": worker_id,
                    # Fresh token per claim: fences every later transition of THIS
                    # claim, even when the same process reclaims the job.
                    "leaseToken": uuid.uuid4().hex,
                    "updatedAt": now,
                },
                "$inc": {"attempts": 1},
            },
            sort=[("priority", DESCENDING), ("nextAttemptAt", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )

    def _owner_filter(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """Filter that matches only the exact claim that produced ``job``.

        Both the per-claim token and the worker id must match. The token alone is
        the fence; lockedBy is kept as an additional required condition.
        """
        return {
            "_id": job["_id"],
            "status": STATUS_PROCESSING,
            "lockedBy": job.get("lockedBy"),
            "leaseToken": job.get("leaseToken"),
        }

    async def owns_claim(self, job: Dict[str, Any]) -> bool:
        """True only while THIS claim still owns the job (same fence as completion)."""
        if not job.get("leaseToken"):
            return False
        doc = await self.collection.find_one(self._owner_filter(job), {"_id": 1})
        return doc is not None

    async def renew_lease(self, job: Dict[str, Any]) -> bool:
        """Extend the lease of THIS claim. False if the claim no longer owns the job."""
        if not job.get("leaseToken"):
            return False
        result = await self.collection.update_one(
            self._owner_filter(job),
            {"$set": {"lockedAt": utcnow(), "updatedAt": utcnow()}},
        )
        return result.modified_count == 1

    async def recover_abandoned(self, lease_seconds: int = LEASE_SECONDS) -> int:
        """
        Return PROCESSING jobs whose lease expired to RETRY so they can run again.

        The attempt that was abandoned already counted, so an abandoned job still
        stops at maxAttempts. Jobs out of attempts become FAILED.
        """
        now = utcnow()
        cutoff = now - timedelta(seconds=lease_seconds)
        recovered = 0

        # Out of attempts: fail, do not loop forever.
        exhausted = await self.collection.update_many(
            {
                "status": STATUS_PROCESSING,
                "lockedAt": {"$lt": cutoff},
                "$expr": {"$gte": ["$attempts", "$maxAttempts"]},
            },
            {
                "$set": {
                    "status": STATUS_FAILED,
                    "lockedAt": None,
                    "lockedBy": None,
                    "leaseToken": None,
                    "lastError": "LeaseExpired: attempts exhausted",
                    "updatedAt": now,
                }
            },
        )
        recovered += exhausted.modified_count

        retry = await self.collection.update_many(
            {
                "status": STATUS_PROCESSING,
                "lockedAt": {"$lt": cutoff},
                "$expr": {"$lt": ["$attempts", "$maxAttempts"]},
            },
            {
                "$set": {
                    "status": STATUS_RETRY,
                    "lockedAt": None,
                    "lockedBy": None,
                    "leaseToken": None,
                    "lastError": "LeaseExpired: worker did not finish",
                    "nextAttemptAt": now,
                    "updatedAt": now,
                }
            },
        )
        recovered += retry.modified_count
        if recovered:
            logger.warning("Recovered %s abandoned SEO refresh job(s)", recovered)
        return recovered

    # ------------------------------------------------------- outcomes
    async def complete(
        self,
        job: Dict[str, Any],
        *,
        extra: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Mark a claimed job COMPLETED, unless newer source changes arrived.

        Returns True if completed. If the source version moved on since the claim,
        the job is re-armed to PENDING and False is returned.

        ``extra`` is merged into the SAME conditional update, so a classified
        outcome (``outcome``, ``failureClass=quality_rejected``) can never be
        written onto a job this claim does not own, and can never appear without
        the completion it describes. It never affects the retry policy.
        """
        now = utcnow()
        claimed_version = job.get("sourceVersion", 1)

        # Fresh only if no newer change arrived since this worker claimed it.
        done = await self.collection.find_one_and_update(
            {
                **self._owner_filter(job),
                "sourceVersion": claimed_version,
            },
            {
                "$set": {
                    "status": STATUS_COMPLETED,
                    "completedAt": now,
                    "completedSourceVersion": claimed_version,
                    "lockedAt": None,
                    "lockedBy": None,
                    "leaseToken": None,
                    "lastError": None,
                    "updatedAt": now,
                    **(extra or {}),
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if done is not None:
            return True

        # Newer change arrived during processing (or lock was lost). Re-arm.
        rearmed = await self.collection.update_one(
            self._owner_filter(job),
            {
                "$set": {
                    "status": STATUS_PENDING,
                    "lockedAt": None,
                    "lockedBy": None,
                    "leaseToken": None,
                    "nextAttemptAt": now,
                    "attempts": 0,
                    "updatedAt": now,
                }
            },
        )
        if rearmed.modified_count:
            logger.info("SEO refresh job %s re-armed: newer source version", job["_id"])
        else:
            logger.warning("SEO refresh job %s: completion rejected, claim no longer owns job", job["_id"])
        return False

    async def fail_retryable(self, job: Dict[str, Any], exc: BaseException) -> str:
        """Record a retryable failure. Returns the resulting status."""
        now = utcnow()
        attempt = int(job.get("attempts", 1))
        max_attempts = int(job.get("maxAttempts", DEFAULT_MAX_ATTEMPTS))
        error = sanitize_error(exc)

        if attempt >= max_attempts:
            logger.warning(
                "SEO refresh job %s: transient failure exhausted %s/%s attempts (%s)",
                job["_id"], attempt, max_attempts, error,
            )
            return await self._fail_terminal(
                job, error, now,
                failure_class=FAILURE_CLASS_TRANSIENT,
                extra={"retryExhausted": True},
            )

        next_at = now + timedelta(seconds=retry_delay_seconds(attempt))
        result = await self.collection.update_one(
            self._owner_filter(job),
            {
                "$set": {
                    "status": STATUS_RETRY,
                    "lockedAt": None,
                    "lockedBy": None,
                    "leaseToken": None,
                    "lastError": error,
                    "failureClass": FAILURE_CLASS_TRANSIENT,
                    "retryExhausted": False,
                    "nextAttemptAt": next_at,
                    "updatedAt": now,
                }
            },
        )
        if result.modified_count != 1:
            logger.warning("SEO refresh job %s: retry rejected, claim no longer owns job", job["_id"])
            return STATUS_LEASE_LOST
        logger.warning(
            "SEO refresh job %s: transient failure, retry %s/%s scheduled for %s (%s)",
            job["_id"], attempt + 1, max_attempts, next_at.isoformat(), error,
        )
        return STATUS_RETRY

    async def fail_permanent(
        self,
        job: Dict[str, Any],
        exc: BaseException,
        *,
        reason: Optional[str] = None,
    ) -> str:
        """Record a non-retryable failure (e.g. source entity deleted).

        ``reason`` is a short machine-readable cause (``PERMANENT_REASON_*``) so the
        admin view and the logs can separate "product missing" from "product
        unusable" without reading the error text. It never changes the retry policy:
        a permanent failure is FAILED immediately and is never retried.
        """
        now = utcnow()
        extra: Dict[str, Any] = {}
        if reason is not None:
            extra["failureReason"] = reason
        logger.error(
            "SEO refresh job %s (%s %s): permanent failure [%s]: %s",
            job["_id"], job.get("entityType"), job.get("entityId"),
            reason or "unclassified", sanitize_error(exc),
        )
        return await self._fail_terminal(
            job, sanitize_error(exc), now,
            failure_class=FAILURE_CLASS_PERMANENT,
            extra=extra,
        )

    async def _fail_terminal(
        self,
        job: Dict[str, Any],
        error: str,
        now: datetime,
        *,
        failure_class: str,
        extra: Optional[Dict[str, Any]] = None,
    ) -> str:
        result = await self.collection.update_one(
            self._owner_filter(job),
            {
                "$set": {
                    "status": STATUS_FAILED,
                    "lockedAt": None,
                    "lockedBy": None,
                    "leaseToken": None,
                    "lastError": error,
                    "failureClass": failure_class,
                    "failedAt": now,
                    "nextAttemptAt": None,
                    "updatedAt": now,
                    **(extra or {}),
                }
            },
        )
        if result.modified_count != 1:
            logger.warning("SEO refresh job %s: failure rejected, claim no longer owns job", job["_id"])
            return STATUS_LEASE_LOST
        logger.error(
            "SEO refresh job %s terminally failed [%s]: %s", job["_id"], failure_class, error
        )
        return STATUS_FAILED

    # -------------------------------------------------------- diagnostics
    async def status_counts(self) -> Dict[str, int]:
        counts = {s: 0 for s in (STATUS_PENDING, STATUS_PROCESSING, STATUS_RETRY, STATUS_COMPLETED, STATUS_FAILED)}
        pipeline = [{"$group": {"_id": "$status", "n": {"$sum": 1}}}]
        async for row in self.collection.aggregate(pipeline):
            if row["_id"] in counts:
                counts[row["_id"]] = int(row["n"])
        return counts

    async def oldest_pending_at(self) -> Optional[datetime]:
        doc = await self.collection.find_one(
            {"status": {"$in": [STATUS_PENDING, STATUS_RETRY]}},
            sort=[("createdAt", ASCENDING)],
            projection={"createdAt": 1},
        )
        return doc["createdAt"] if doc else None

    async def purge_completed(self, older_than_days: int = 7, limit: int = 1000) -> int:
        """Bounded retention: delete old COMPLETED jobs. Keeps queue growth bounded."""
        cutoff = utcnow() - timedelta(days=older_than_days)
        ids = [
            d["_id"]
            async for d in self.collection.find(
                {"status": STATUS_COMPLETED, "completedAt": {"$lt": cutoff}},
                projection={"_id": 1},
            ).limit(limit)
        ]
        if not ids:
            return 0
        result = await self.collection.delete_many({"_id": {"$in": ids}})
        return int(result.deleted_count)


async def enqueue_for_product(db, product_id, event_type: str) -> None:
    """
    Queue a product SEO refresh for a product ID the caller already holds.

    Use this when the listing may already be gone (for example after a hard
    delete), so no listing lookup is needed. A None product ID is a no-op.
    Never raises; failures are logged and reconciliation recovers the drift.
    """
    if product_id is None:
        return
    try:
        await SEORefreshQueue(db).enqueue(ENTITY_PRODUCT, str(product_id), event_type)
    except Exception as exc:
        logger.error(
            "SEO refresh enqueue failed for product %s (%s): %s",
            product_id, event_type, type(exc).__name__,
        )


async def enqueue_for_listing(db, listing_oid, event_type: str) -> None:
    """
    Queue a product SEO refresh for the product behind a seller listing.

    Shared by write paths that update ``sellerListings`` directly. It reads the
    listing's productId and never raises, so a queue failure cannot fail the
    marketplace write. Failures are logged; reconciliation recovers the drift.
    """
    try:
        listing = await db.sellerListings.find_one({"_id": listing_oid}, projection={"productId": 1})
        if not listing or listing.get("productId") is None:
            return
        await SEORefreshQueue(db).enqueue(ENTITY_PRODUCT, str(listing["productId"]), event_type)
    except Exception as exc:
        logger.error(
            "SEO refresh enqueue failed for listing %s (%s): %s",
            listing_oid, event_type, type(exc).__name__,
        )


MAX_PRODUCTS_PER_SELLER_EVENT = 5000


async def enqueue_for_seller(db, seller_oid, event_type: str) -> int:
    """
    Queue a product SEO refresh for every product this seller lists.

    Used by seller-wide events (suspension, activation, GST verification and
    rejection). Bounded by MAX_PRODUCTS_PER_SELLER_EVENT; if a seller lists more
    than that, the overflow is logged and reconciliation recovers it. Never
    raises. Returns the number of products enqueued (0 on failure).
    """
    try:
        product_ids = await db.sellerListings.distinct(
            "productId", {"sellerId": seller_oid, "productId": {"$ne": None}}
        )
        if len(product_ids) > MAX_PRODUCTS_PER_SELLER_EVENT:
            logger.error(
                "SEO seller-event overflow for seller %s (%s): %d products, cap %d; reconciliation required",
                seller_oid, event_type, len(product_ids), MAX_PRODUCTS_PER_SELLER_EVENT,
            )
            product_ids = product_ids[:MAX_PRODUCTS_PER_SELLER_EVENT]
        queue = SEORefreshQueue(db)
        for product_id in product_ids:
            await queue.enqueue(ENTITY_PRODUCT, str(product_id), event_type)
        return len(product_ids)
    except Exception as exc:
        logger.error(
            "SEO seller-event enqueue failed for seller %s (%s): %s",
            seller_oid, event_type, type(exc).__name__,
        )
        return 0
