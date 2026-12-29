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
# How often an unavailable queue re-checks its indexes. This is what restores normal
# operation after an operator resolves duplicate rows: no restart is needed.
INDEX_RECHECK_SECONDS = 30.0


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


# ---------------------------------------------------------------------------
# Write fence (2026-12-24, generation-based)
# ---------------------------------------------------------------------------
# ``_fence()`` asks the QUEUE whether this claim still owns the job, but that answer can
# be stale by the time the product write runs: the lease can expire and be taken over in
# between. Checking is therefore not enough -- the product write itself must fail when the
# claim it belongs to is no longer the newest one.
#
# The fence is the claim's GENERATION (``claimSeq``), assigned by the queue's claim
# operation from a single atomic counter (see SEORefreshQueue._next_generation), AFTER the
# claim has been won -- never reserved in advance, which would order reservations rather
# than claims and let an earlier claim carry a number below a fence already published.
# It is published on the product as ``seoClaimSeq`` before generation starts, and every
# product write requires the stored value to EQUAL this claim's generation.
#
# Why a counter and not a timestamp, which is what this replaced:
#   * a timestamp comes from the WORKER's clock. If the older claim's clock ran ahead, its
#     value sorted higher than the newer claim's for good, and ``$max`` would then let the
#     superseded claim keep (or win back) the product despite losing the job. Clock skew and
#     NTP steps make that reachable in a fleet.
#   * a counter is advanced BY the claim operation itself, so ordering follows claim order,
#     not any machine's idea of the time. Two claims in the same millisecond still differ,
#     and an unsynchronised clock cannot influence the result.
#
# Therefore the stored generation is the newest claim that has published, and the equality
# check below means exactly "I am that claim".
#
# ``$max`` is used to publish, because integers from one counter are totally ordered, so a
# late publish can never LOWER a newer claim's generation. Ordering alone is not enough
# though: ``$max`` keeps the LARGER number, so a superseded claim that carries a higher
# number than its replacement would still win. That is reachable whenever the counter moves
# backwards -- restored from an older backup while the queue holds newer claims -- and the
# claim that would lose is the LIVE one. Publishing therefore also requires the claim to be
# the job's current owner (``SEORefreshQueue.claim_is_current``), which is a comparison of
# IDENTITY against the job row rather than of value against the product: the restore case
# is refused because A no longer holds the job, not because 9000 lost to 4.
#
# A caller that holds a CLAIM must have a generation; one that appears to hold a claim
# without one (a job written by something other than claim_next) is REFUSED rather than
# allowed to write unfenced. Only a genuinely claim-less call (no ``leaseToken``: operator
# tooling and tests that drive one product directly) writes unfenced.
CLAIM_SEQ_FIELD = "seoClaimSeq"

#: Fence field written by the previous (timestamp + token) implementation. Cleared when a
#: generation-based claim writes, so a stale string can never sit beside the live counter and
#: be mistaken for ownership by an operator or a future reader.
LEGACY_CLAIM_FENCE_FIELD = "seoClaimFence"


def _claim_fence(job: Dict[str, Any]) -> Optional[int]:
    """Fence generation for THIS claim, or None when the caller holds no claim.

    None means there is no claim to defend: operator tooling and tests call
    ``process_product_job`` with a bare job and no ownership, and keep the pre-existing
    unfenced behaviour. A job that carries a lease token but no generation raises
    ``LeaseLostError`` instead -- it cannot prove it is the newest writer, and silently
    writing unfenced is exactly the race this fence exists to close.
    """
    seq = job.get(q.CLAIM_SEQ_FIELD)
    if seq is None:
        if job.get("leaseToken"):
            raise LeaseLostError(
                "claim carries no generation (job not claimed by this queue); "
                "refusing to write unfenced"
            )
        return None
    if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
        raise LeaseLostError(f"claim generation {seq!r} is not a valid generation")
    return seq


def _claim_fence_stamp(fence: Optional[int]) -> Optional[Dict[str, Any]]:
    """The ``$max`` stamp that publishes this claim's generation on the product.

    ``$max`` never lowers a stored value: an older claim's late publish cannot displace a
    newer claim's number, and cannot un-fence a newer claim's write. It is applied only
    AFTER the claim has proved it still owns the job (``publish_claim_fence``), so the two
    halves together are "the current owner, and never a step downwards".
    """
    if fence is None:
        return None
    return {CLAIM_SEQ_FIELD: fence}


async def acquire_product_ownership(db, job: Dict[str, Any], *, queue=None) -> bool:
    """Take PRODUCT ownership for THIS claim. True only for the winner of the takeover.

    This replaces the previous "publish the generation" step, and the difference is the
    whole point of the design: publishing a NUMBER was not ownership. Two statements (a
    ``$max`` and then a repair of a non-numeric value) left a window in which a claim that
    had already been superseded could still land a product write, because nothing on the
    product recorded WHO owned it. Ownership is now a field pair (``seoOwnerToken`` +
    ``seoOwnerDeadline``) taken in one atomic document update by
    ``SEORefreshQueue.acquire_product``, and every SEO write requires that exact token.

    THE TAKEOVER BOUNDARY. A queue job moving to PROCESSING is NOT a product ownership
    transfer -- it only decides which worker may work on the JOB. Ownership of the product
    passes at exactly the moment this returns True: the acquisition is one
    ``find_one_and_update`` that matches an unowned or expired product shared with no
    other claim, so the first claim to return True owns it and every later attempt either
    replaces an EXPIRED owner (a real takeover) or matches nothing (refused).

    Order matters and is deliberate: the claim is taken first (``claim_next``), then the
    product is acquired. Between those two statements the previous owner is still the
    LEGITIMATE owner and may still write -- it holds the product, and nobody has taken it
    from it yet. That is not a hole; it is the only honest ordering, because a product
    cannot be acquired for a claim that has not been issued a generation. It costs at most
    one generation of wasted work and can never produce a corrupt write: the moment this
    returns True the token changed, and the old owner's conditional writes stop matching.

    Returns False (never a guess) for: a non-product job; an id that is not an ObjectId
    (which ``process_product_job`` reports as a permanent failure); a claim-less caller
    (no ``leaseToken``: operator tooling and tests keep the pre-existing unfenced path);
    a claim that no longer holds the job; and a product held by another live claim.
    Raises ``LeaseLostError`` for a claim that carries a lease but no usable generation,
    because such a claim cannot prove it is the newest writer.
    """
    # The generation is resolved BEFORE anything else: a job that carries a lease but no
    # generation must be refused even if it also lacks an entity type, so that no caller
    # reaches a product write with a claim it cannot prove.
    fence = _claim_fence(job)
    if fence is None:
        return False
    if job.get("entityType") != q.ENTITY_PRODUCT:
        return False
    if job.get("leaseToken"):
        queue = queue or q.SEORefreshQueue(db)
        # Job-row ownership is checked first so the product update is never issued by a
        # claim that has visibly lost its job: it keeps the acquisition off a product whose
        # live owner is doing nothing wrong, and keeps the ``$max`` from being driven by a
        # superseded claim.
        current = await queue.claim_is_current(job)
        if not current:
            logger.warning(
                "SEO refresh job %s: product not acquired, the claim no longer owns "
                "the job (current=%r)", job.get("_id"), current,
            )
            return False
        if not await queue.acquire_product(job):
            return False
        # The acquisition and the job read above are two statements, so a takeover can land
        # between them: the claim then holds a PRODUCT for a job it has already lost, and
        # its ownership is live for a whole lease, during which the real successor is
        # refused. Re-reading closes that: True is reported only when this claim still owns
        # BOTH, and a claim that lost the job gives the product straight back. The release
        # is token-fenced, so it can never clear a successor that has already acquired.
        current = await queue.claim_is_current(job)
        if current:
            return True
        logger.warning(
            "SEO refresh job %s: the job was taken over while the product was being "
            "acquired (current=%r); releasing the product", job.get("_id"), current,
        )
        await queue.release_product(job)
        return False
    return False


async def publish_claim_fence(db, job: Dict[str, Any], *, queue=None) -> Optional[int]:
    """Retired entry point, kept so older callers keep their meaning.

    Delegates to ``acquire_product_ownership`` and reports the claim's generation on
    success. Nothing writes a bare generation to the product any more: doing so would
    stamp a number without taking ownership, which is the defect this replaced.
    """
    if await acquire_product_ownership(db, job, queue=queue):
        return _claim_fence(job)
    return None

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

    That check alone is not a guarantee: the claim can be lost between the check
    and the write. Every product write therefore also requires, in its own filter,
    this claim's generation AND this claim's product ownership token AND a live
    ownership deadline (see ``_write_filter``), so a claim that has been superseded
    anywhere before or during its run persists nothing -- not SEO content, not
    freshness markers, nothing.

    Before that, the claim must ACQUIRE the product (``acquire_product_ownership``).
    Acquisition is the takeover boundary: a claim that cannot acquire the product does
    not own it, and refuses to run at all rather than write unowned. A job with no
    ``leaseToken`` holds no claim and writes unfenced, as operator tooling and tests
    expect.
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

    # Publish this claim as the product's newest writer BEFORE the source is read and
    # before any SEO is generated (the worker normally did this at claim time).
    #
    # A claim that cannot ACQUIRE the product must NOT run at all. Acquisition fails for a
    # claim that no longer owns the job, and running anyway would either be a claim-less
    # write -- precisely the unprotected write this fence exists to prevent -- or a write
    # under a token the product does not carry, which matches nothing and burns a
    # generation for the product. Refusing here also covers the restore case without
    # leaning on the value comparison: a superseded claim holding a number ABOVE its
    # replacement's is stopped because it never acquired the product, so the token on the
    # document is the replacement's and its writes cannot match.
    #
    # A caller with no claim (no ``leaseToken``: operator tooling, tests) keeps the
    # pre-existing unfenced behaviour, which is what a failed acquisition means for it.

    acquired = await acquire_product_ownership(db, job)
    if not acquired:
        fence = None
        if job.get("leaseToken"):
            raise LeaseLostError(
                "claim could not acquire the product (no longer the owner); "
                "refusing to persist SEO"
            )
    else:
        fence = _claim_fence(job)
    # The token is taken from the job, not from a re-read: it is the identity the
    # acquisition just published, and every write below must match it exactly.
    owner_token = job.get("leaseToken") if acquired else None
    # There is deliberately NO unpublish-and-try-again fallback here. Stamping the
    # generation of a claim that just failed to prove ownership would put its number back
    # on the product, and every write below matches on that number -- so the fallback would
    # hand a superseded claim exactly the right to write that the check just refused.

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

    def _write_filter(manual_condition: Any) -> Dict[str, Any]:
        """Filter for a product write: source guard, manual guard AND the ownership fence.

        The fence is the atomic part. ``_fence()`` runs before the write and can be
        stale by the time the write executes; everything below is read by the write
        itself, in one statement, so a claim superseded in that window matches nothing.

        Three conditions carry ownership, and all three are required:

          ``seoClaimSeq``        == this claim's generation (never lowers; ``$max``);
          ``seoOwnerToken``      == this claim's lease token, which a takeover REPLACES
                                    with its own, so the previous owner can never match
                                    again -- this is the takeover boundary being enforced;
          ``seoOwnerDeadline``   >  the database's now, so an owner that died without
                                    being recovered still cannot write after it lapses,
                                    even before anything re-claims the job.

        The token condition is what makes a write fail after another claim has acquired
        the product, independent of the generation. Without it a stale claim whose
        number happened to be high enough -- the counter-restore case -- would keep
        writing under a dead-but-higher fence. The two conditions are checked together
        precisely so neither alone has to be trusted.
        """
        guard: Dict[str, Any] = {
            **source_guard,
            "seoManuallyEdited": manual_condition,
        }
        if fence is not None:
            guard[CLAIM_SEQ_FIELD] = fence
        if owner_token is not None:
            guard[q.PRODUCT_OWNER_TOKEN_FIELD] = owner_token
            guard.update(q.product_owner_is_current_condition())
        return guard

    def _fenced_update(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Add the cleanup that retires the previous fence representation, if fenced.

        A claim-less caller has no fence to assert, so it leaves whatever the last real
        claim wrote in place rather than clearing ownership it never held.
        """
        if fence is None:
            return payload
        return {**payload, "$unset": {LEGACY_CLAIM_FENCE_FIELD: ""}}

    async def _fence_was_superseded(current: Dict[str, Any]) -> bool:
        """True when this claim no longer OWNS the product. Classifies a refused write.

        Only ever used to explain a write that already matched nothing, never to decide
        whether to write. Two independent facts mean "not mine any more", and both must be
        reported as a LOST CLAIM rather than as a changed source:

          * the stored generation is a DIFFERENT value -- a newer claim has written;
          * the stored owner token is not this claim's -- a successor has ACQUIRED the
            product but has not published its generation yet.

        The second case is the takeover boundary itself, and it needs the token test: a
        recovery now releases the product, so the stored value can legitimately be ``None``
        while the job belongs to someone else. Reading that ``None`` as "nobody has stamped
        this yet" and falling through to the source classification would report a lost
        claim as ``StaleSourceError`` -- which the worker treats as a RETRYABLE failure, so
        a superseded claim would be retried against a product it can never write.
        """
        if fence is None:
            return False
        if owner_token is not None:
            stored_token = current.get(q.PRODUCT_OWNER_TOKEN_FIELD)
            if stored_token != owner_token:
                return True
        stored = current.get(CLAIM_SEQ_FIELD)
        return stored is not None and stored != fence

    if regenerated:
        # Generated fields are written only while the product is NOT manually edited
        # AND this claim is still the product's newest writer.
        await _fence()
        result = await db.products.update_one(
            _write_filter({"$ne": True}),
            _fenced_update({"$set": {**update, **markers}}),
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
        current = await db.products.find_one(
            {"_id": oid},
            {"seoManuallyEdited": 1, CLAIM_SEQ_FIELD: 1,
             q.PRODUCT_OWNER_TOKEN_FIELD: 1},
        )
        if current is None:
            raise PermanentJobError(
                "product not found", reason=q.PERMANENT_REASON_PRODUCT_MISSING
            )
        if await _fence_was_superseded(current):
            # A newer claim stamped this product first: this claim must not persist.
            raise LeaseLostError("claim superseded before generated SEO was written")
        if not current.get("seoManuallyEdited"):
            raise StaleSourceError("product source changed during SEO generation")
        # Manual protection was enabled mid-run: keep the manual SEO, no regeneration.
        regenerated = False
        update = {}

    # Freshness markers only, still guarded by the source values (without that
    # guard, markers could mark stale SEO as fresh) and by the fence (without it,
    # a superseded claim could still mark a product fresh).
    manual_at_read = product.get("seoManuallyEdited") is True
    await _fence()
    result = await db.products.update_one(
        _write_filter(True if manual_at_read else {"$ne": True}),
        _fenced_update({"$set": markers}),
    )
    if result.matched_count == 0:
        current = await db.products.find_one({"_id": oid})
        if current is None:
            raise PermanentJobError(
                "product not found", reason=q.PERMANENT_REASON_PRODUCT_MISSING
            )
        if await _fence_was_superseded(current):
            # A newer claim owns persistence now: even freshness markers, which do
            # not touch the SEO text, must not be written by the superseded claim.
            raise LeaseLostError("claim superseded before freshness markers were written")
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
        # Verify (or re-verify) the queue indexes through the same single-flight path the
        # startup initializer uses. This makes it impossible for the worker to start
        # processing before the unique dedupe index is confirmed: if the queue is not
        # available afterwards, the claim path refuses and the loop idles.
        availability = await q.verify_indexes(self.db)
        if not availability["available"]:
            logger.warning(
                "SEO refresh worker starting with the queue UNAVAILABLE (%s): %s. "
                "It will not claim jobs until index initialization succeeds.",
                availability["state"], availability["reason"],
            )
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
        """Claim and process at most one job. Returns the outcome status or None.

        A worker may claim ONLY under a verified AVAILABLE verdict. ``UNKNOWN`` is
        resolved first (it is never allowed to stand in for "probably fine"), and
        ``duplicates``/``failed`` return None without touching any record. The
        permissive-UNKNOWN rule applies to library and migration callers, not to a
        worker that is about to write queue state.
        """
        availability = await q.verify_indexes(self.db)
        if availability["state"] != q.STATE_AVAILABLE:
            return None
        if not q.is_queue_available(self.db):
            return None
        job = await self.queue.claim_next(self.worker_id)
        if job is None:
            return None
        # ACQUIRE the product BEFORE doing any work with it. This is the takeover
        # boundary: until it returns True this claim owns a JOB, not the product, and must
        # not be described as owning the product.
        #
        # A failure to acquire is NOT fatal to the job -- the product may be held by a
        # live claim whose lease lapses later, and the job is still ours to retry -- but
        # processing MUST NOT continue: generating SEO for a product another claim owns
        # only to have every write refused is wasted work, and the refusal path is
        # expensive. Releasing the claim returns it to PENDING so a later attempt (after
        # that owner's deadline) can acquire the product properly.
        try:
            acquired = await acquire_product_ownership(self.db, job)
        except Exception as exc:
            logger.warning(
                "SEO refresh job %s: product ownership could not be acquired (%s); "
                "releasing the claim", job["_id"], q.sanitize_error(exc),
            )
            acquired = False
        if not acquired:
            # Two different refusals, reported differently because they mean different
            # things. Losing the JOB is a lost claim: nothing can be released and the
            # outcome is reported as one. A product held by another live claim while the
            # job is still ours is not a loss -- releasing returns the job to PENDING so a
            # later attempt, after that owner's deadline, can acquire the product properly.
            current = await self.queue.claim_is_current(job)
            if current is False:
                logger.warning(
                    "SEO refresh job %s: product not acquired and the claim no longer owns "
                    "the job; reporting the lost lease", job["_id"],
                )
                return q.STATUS_LEASE_LOST
            # Two refusals are not "another live claim owns it, try later", because no
            # amount of waiting makes them acquirable:
            #   * the entity id is not an ObjectId -- nothing can ever be acquired for it;
            #   * the product document does not exist.
            # Report the permanent failure ``process_product_job`` would have raised,
            # instead of returning the job to PENDING for ever. Everything else stays a
            # retry: an unreadable id field, a read error, or a live owner whose deadline
            # has not passed.
            #
            # This classification is brought forward and is NOT duplicated in
            # ``process_product_job``: it runs only after acquisition was refused, and
            # ``acquire_product`` refuses a malformed id or an absent document before any
            # product write, so the two can never both classify the same job.
            permanent_reason = None
            if job.get("entityType") == q.ENTITY_PRODUCT:
                try:
                    product_oid = ObjectId(str(job.get("entityId")))
                except Exception:
                    permanent_reason = q.PERMANENT_REASON_PRODUCT_INVALID
                    permanent_text = f"invalid product id: {job.get('entityId')!r}"
                else:
                    try:
                        existing = await self.db[q.PRODUCTS_COLLECTION].find_one(
                            {"_id": product_oid}, {"_id": 1}
                        )
                    except Exception as exc:  # a read error decides nothing here
                        logger.debug(
                            "SEO refresh job %s: product existence could not be checked (%s)",
                            job["_id"], q.sanitize_error(exc),
                        )
                    else:
                        if existing is None:
                            permanent_reason = q.PERMANENT_REASON_PRODUCT_MISSING
                            permanent_text = "product not found"
            if permanent_reason is not None:
                logger.error(
                    "SEO refresh job %s: %s [%s]; failing permanently",
                    job["_id"], permanent_text, permanent_reason,
                )
                # The claim is still OURS here, and it must stay ours: the terminal write
                # is fenced on the lease token (``_owner_filter``), so releasing the claim
                # first would clear it and leave the FAILED transition matching nothing --
                # the job would sit in PENDING for ever, which is the very loop this
                # branch exists to stop. ``_fail_terminal`` clears the lease itself.
                return await self.queue.fail_permanent(
                    job,
                    PermanentJobError(permanent_text, reason=permanent_reason),
                    reason=permanent_reason,
                )
            logger.info(
                "SEO refresh job %s: product %s not acquired (another live claim owns "
                "it); releasing the claim without processing",
                job["_id"], job.get("entityId"),
            )
            await self._release_on_cancel(job)
            return q.STATUS_PENDING
        # Processing runs as its own task so the heartbeat can stop it specifically when
        # ownership is lost, without touching the worker loop that owns this claim stream.
        ownership_lost = asyncio.Event()
        processing = asyncio.create_task(self._process_claimed(job))
        heartbeat = asyncio.create_task(
            self._heartbeat(job, processing, ownership_lost)
        )
        try:
            return await processing
        except asyncio.CancelledError:
            if ownership_lost.is_set():
                # The heartbeat stopped this run because ownership was provably gone.
                # Do NOT release anything: the claim belongs to someone else now, and
                # every release is fenced anyway. Reporting the loss keeps the outcome
                # identical to the pre-existing "lease lost" path.
                logger.warning(
                    "SEO refresh job %s: processing cancelled after ownership loss",
                    job["_id"],
                )
                return q.STATUS_LEASE_LOST
            # Cancelled mid-generation (shutdown or timeout). _process_claimed has
            # already stopped itself before persisting any SEO output, so the product
            # was never written. Release the claim so the job is retried at once
            # instead of waiting out its 10 minute lease -- and so a permanent shutdown
            # cannot leave it PROCESSING forever. The release is shielded because this
            # coroutine is already being cancelled: without the shield the release
            # would itself be cancelled and the job would stay stuck.
            await self._release_on_cancel(job)
            raise
        finally:
            heartbeat.cancel()
            if not processing.done():
                processing.cancel()

    async def _heartbeat(
        self,
        job: Dict[str, Any],
        processing: "asyncio.Task[Any]",
        ownership_lost: asyncio.Event,
    ) -> None:
        """Renew this claim's ownership while it runs; FAIL CLOSED once it is lost.

        Two leases are renewed, and they guard different things:

          * the JOB lease (``renew_lease``) says this worker still holds the queue row;
          * the PRODUCT ownership (``renew_product``) says this worker still may write the
            product. It is conditional on the exact token AND generation, so an owner
            that has been replaced can never renew the replacement's ownership.

        Either one failing DEFINITIVELY cancels the processing task. Cancelling (rather
        than returning quietly) is what makes this fail closed: the caller is in the
        middle of ``process_product_job`` and a quiet return would let it carry on
        generating and attempting writes that must not land. Cancellation unwinds through
        ``run_once``, which releases the claim; a claim that cannot be written then simply
        expires with its deadline.

        A transient exception is different and keeps the previous tolerance: the loop
        retries instead of tearing down a job over a moment of database trouble. Only an
        explicit False -- the database answering "you are not the owner" -- stops it.
        """
        interval = q.LEASE_SECONDS / 3
        while True:
            await asyncio.sleep(interval)
            job_renewed = product_renewed = True
            try:
                job_renewed = await self.queue.renew_lease(job)
                if job_renewed:
                    product_renewed = await self.queue.renew_product(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # A transient database error must not silently disable the heartbeat:
                # keep trying, so a short outage cannot cause this claim to be
                # recovered from under a job that is still running.
                logger.warning(
                    "SEO refresh job %s: lease renewal failed (%s); retrying",
                    job["_id"], q.sanitize_error(exc),
                )
                continue
            if job_renewed and product_renewed:
                continue
            if not job_renewed:
                logger.warning(
                    "SEO refresh job %s: job lease lost during processing; stopping",
                    job["_id"],
                )
            else:
                logger.warning(
                    "SEO refresh job %s: product ownership lost during processing "
                    "(renewal rejected for generation %s); stopping",
                    job["_id"], job.get(q.CLAIM_SEQ_FIELD),
                )
            # FAIL CLOSED: stop the run that is still in flight. Only the processing
            # task is cancelled -- never the worker loop, which must live to claim the
            # next job -- and the event tells ``run_once`` that this was an ownership
            # loss rather than a shutdown, so nothing is released and the outcome is
            # reported as a lost lease.
            ownership_lost.set()
            processing.cancel()
            return

    async def _release_on_cancel(self, job: Dict[str, Any]) -> None:
        """Release a claim abandoned by cancellation. Never raises, never blocks.

        Shielded so the release survives the cancellation already in flight. A bounded
        timeout keeps a hanging database from delaying shutdown: if it cannot complete,
        the ordinary lease expiry recovers the job a few minutes later, which is the
        behaviour that existed before this helper.
        """
        try:
            await asyncio.wait_for(
                asyncio.shield(self.queue.release_claim(job)), timeout=5.0,
            )
        except asyncio.CancelledError:
            # The outer cancellation was re-delivered; do not mask it. The lease
            # expiry remains the fallback recovery path.
            logger.warning(
                "SEO refresh job %s: claim release interrupted; lease expiry will recover it",
                job["_id"],
            )
        except Exception as exc:
            logger.warning(
                "SEO refresh job %s: claim release failed (%s); lease expiry will recover it",
                job["_id"], q.sanitize_error(exc),
            )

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
            # Two different kinds of guarantee meet here, and they are not the same:
            #
            #   * PRODUCT PERSISTENCE is correctness-critical. It is fenced in the write
            #     itself (see ``_write_filter``), so a superseded claim cannot store SEO.
            #   * CACHE PURGE is a derived, best-effort effect. The frontend cache is
            #     rebuilt from the database, so a MISSING purge self-heals on the next
            #     render, while an unnecessary purge only costs one regeneration.
            #
            # This check-then-act is therefore deliberately weaker than the write fence:
            # it stops the common case (a claim that lost the job must not evict the live
            # page) but cannot close the window between the check and the call, because
            # the purge is an HTTP call to another service and cannot participate in a
            # MongoDB conditional update. Fencing it would buy no correctness -- every
            # outcome of that window is a cache eviction of a page the database can
            # regenerate -- so it stays a cheap guard, not a second fence.
            if not await owns_lease():
                raise LeaseLostError("claim lost its lease before cache invalidation")
            # A purge FAILURE is retryable (the job is not completed), so a cache that
            # could not be evicted is retried by the claim holder rather than dropped.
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
            extra["closureReason"] = q.CLOSURE_REASON_SOURCE_SOFT_DELETED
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
        last_verify = 0.0
        loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            try:
                now = loop.time()
                availability = q.queue_availability(self.db)
                # A worker needs an explicit AVAILABLE verdict. UNKNOWN is resolved at
                # once (it must never stand in for "probably fine" on a write path);
                # duplicates/failed are re-checked on a throttle so an operator's fix is
                # picked up without a restart.
                if availability["state"] != q.STATE_AVAILABLE and (
                    availability["state"] == q.STATE_UNKNOWN
                    or now - last_verify >= INDEX_RECHECK_SECONDS
                ):
                    last_verify = now
                    availability = await q.verify_indexes(
                        self.db, force=availability["state"] != q.STATE_UNKNOWN
                    )
                    if availability["available"]:
                        logger.info(
                            "SEO refresh queue available (%s); worker resuming",
                            availability["state"],
                        )
                if availability["state"] != q.STATE_AVAILABLE:
                    # Never claim, never recover leases, never write while not verified.
                    logger.warning(
                        "SEO refresh queue unavailable (%s): %s",
                        availability["state"], availability["reason"],
                    )
                    await self._sleep(INDEX_RECHECK_SECONDS)
                    continue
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
