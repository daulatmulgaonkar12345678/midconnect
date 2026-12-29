"""
SEO refresh reconciliation — bounded, dry-run by default.

Finds products whose SEO is missing or whose source changed after the last SEO
refresh, and (only when apply=True) enqueues a refresh for them.

Bounded: scans at most ``batch_size`` products per call, paginated by _id, and
caps the total via ``max_enqueue``. Never runs automatically at startup.

Read-only unless apply=True. Default is dry-run.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from services import seo_category_events as cat_events
from services import seo_refresh_queue as q

logger = logging.getLogger("seo_refresh_reconciler")


class LeaseLostError(RuntimeError):
    """This instance no longer holds the tick lease; it must not write."""



DEFAULT_BATCH = 200
DEFAULT_MAX_ENQUEUE = 500


def category_version_drifted(product_version: Any, category_version: Any) -> bool:
    """True when a product's category-version stamp does not prove it is current.

    Fail closed: a missing stamp, a missing category SEO version, a non-numeric value or
    a mismatch all count as drift. This is the same rule the publication gate applies
    (``seo_category_events.product_category_version_matches``), so the reconciler can never
    consider a product current when the gate would hide it. Raw equality is not enough
    because ``None == None`` is True.
    """
    stamped = cat_events._version_or_none(product_version)
    current = cat_events._version_or_none(category_version)
    return stamped is None or current is None or stamped != current


def category_needs_manual_review(category: Optional[Dict[str, Any]]) -> bool:
    """True when a refresh cannot repair a product's category-version drift.

    A missing category document, or a category without a numeric seoVersion, is a
    structural defect: the worker would restamp the same None value, so re-enqueuing
    the product only churns. These products are reported for manual review instead.
    """
    if category is None:
        return True
    return cat_events._version_or_none(category.get("seoVersion")) is None


def _current_seo_version() -> int:
    """The deployed SEO version, read from its one owner.

    Imported lazily so this module can be imported before ``seo_service`` (which is
    large) and so tests can monkeypatch the constant's owner rather than this module.
    """
    from services.seo_service import SEO_VERSION
    return int(SEO_VERSION)


def _version_number_expr(field: str) -> Dict[str, Any]:
    """A numeric view of a version field, whatever BSON type it was stored as.

    Version stamps are written by more than one code path, so a legacy document
    may hold ``"1"`` (string), ``1`` (int32/int64) or ``1.0`` (double). Comparing
    the raw field with ``$lt`` sorts by BSON type rank before value, so a string
    version is never less than a numeric constant and such a product would never
    migrate.

    ``to: "double"`` accepts integers, floating-point values and numeric strings.
    ``onError: 0`` maps an unparseable value to "never versioned" (the fail-closed
    migration state) instead of raising and failing the whole query, and
    ``onNull: 0`` covers an explicit null and a missing field alike. Version
    numbers are small integers, which a double represents exactly.

    D4 (2026-12-23): a bare ``$convert`` was NOT fail-closed, because it passes
    three shapes straight through. ``$convert`` parses ``"nan"`` and ``"inf"`` to
    NaN and Infinity instead of erroring; an infinity then compares False against
    ``$lt: [value, SEO_VERSION]`` and strands the product forever, and NaN
    compares False against everything. A boolean converts to 1.0, so a document
    holding ``seoVersion: true`` read as version 1. A negative value sorted below
    every real version. The expression now applies the same guards as
    :func:`services.seo_service.seo_version_number`: a bool, a non-finite value
    and a negative value all become 0, and a string is trimmed before conversion
    (``$convert`` rejects ``" 1 "``; Python's ``float()`` accepts it).

    Non-finite detection is ``$subtract: [v, v]``: ``NaN - NaN`` and ``Inf - Inf``
    are both NaN, and a NaN result is never ``$eq`` to 0. For every finite value
    the difference is exactly 0, so the test needs no epsilon.

    Read-only expression: product documents are never rewritten to normalise a
    version.
    """
    if not field.startswith("$"):
        field = "$" + field
    raw_type = {"$type": field}
    trimmed = {"$convert": {"input": {"$cond": [
        {"$eq": [raw_type, "string"]},
        {"$trim": {"input": field}},
        field,
    ]}, "to": "double", "onError": 0, "onNull": 0}}
    return {"$let": {"vars": {"v": trimmed}, "in": {"$cond": [
        # Unsupported type (bool), non-finite, or negative -> "never versioned".
        {"$or": [
            {"$eq": [raw_type, "bool"]},
            {"$ne": [{"$subtract": ["$$v", "$$v"]}, 0]},
            {"$lt": ["$$v", 0]},
        ]},
        0,
        "$$v",
    ]}}}


def _version_gap_clause() -> Dict[str, Any]:
    """Products whose applied SEO version is behind the deployed SEO_VERSION.

    This is what makes a release of ``SEO_VERSION`` self-applying: raising the
    constant immediately makes every older product a candidate, with no script and
    no manual database update.

    Two guards keep it from looping on a product the quality gate cannot pass:

      * ``seoVersion`` is the newest APPROVED version, so it only lags while the
        product genuinely has not been migrated;
      * ``seoAttemptedVersion`` records the newest version we generated for. Once a
        product has been attempted at the deployed version and rejected, it is no
        longer a version candidate. It stays eligible for a refresh through the
        ordinary stale rules (its source changed), and it becomes a candidate again
        the moment SEO_VERSION is raised past the attempted version.

    ``seoAttemptedVersion`` is compared with ``$lt`` rather than inequality so a
    product attempted at a *higher* version (a rollback) is not re-queued forever;
    the normal stale rules still pick it up when its source changes.

    A missing, null or unparseable version field is treated as 0 ("never
    versioned"), which is the same comparison ``SEOService.should_regenerate_seo``
    makes.

    D2 (2026-12-20): the comparison is on a NUMERIC view of the field, not the raw
    value. ``$lt`` orders by BSON type rank first, and every string sorts below
    every number, so a legacy document holding ``"1"`` was never ``< SEO_VERSION``
    and was silently stranded. ``_version_number_expr`` normalises string, integer
    and floating-point versions alike; anything unparseable (and a missing or null
    field) becomes 0 -- the fail-closed "never versioned" state -- and ``onError``
    keeps a malformed value from failing the whole query. A version above the
    deployed one still fails both ``$lt`` tests, so a future version is never
    treated as outdated.
    """
    current = _current_seo_version()
    return {"$expr": {"$and": [
        {"$lt": [_version_number_expr("seoVersion"), current]},
        {"$lt": [_version_number_expr("seoAttemptedVersion"), current]},
    ]}}


def _stale_filter() -> Dict[str, Any]:
    """Products that need a refresh.

    Stale when: no SEO yet, source changed after the last refresh, SEO validation
    is missing / not a known terminal state (fail closed: never leave an unvalidated
    product unvalidated because its text happens to be fresh), or the product's
    applied SEO version is behind the deployed ``SEO_VERSION``.

    Soft-deleted products are excluded (D3, 2026-12-20): they have no public page to
    optimise, so selecting them every tick would create jobs that can only be
    discarded. This mirrors the product-level clause of the public visibility policy
    (``isDeleted is not True``, ``deletedAt is None``) but does NOT feed it: SEO scope
    never decides visibility. A restored product is selected again on the next tick
    because this filter is re-evaluated against live data.

    Rejected products (D1): a product whose latest attempt was REJECTED keeps its old
    ``seoVersion`` and is therefore still "outdated", but ``seoAttemptedVersion`` now
    carries the attempted version, which suppresses the version-gap branch. It is
    consequently NOT re-enqueued on every tick. It becomes eligible again only when
    its source data changes (the freshness branch) or a newer ``SEO_VERSION`` ships
    (the attempted version falls behind again). There is no reconciliation loop for
    rejected content, and no unbounded retry: a rejection is a content outcome, not
    a transient error.
    """
    return {
        "isActive": {"$ne": False},
        "isDeleted": {"$ne": True},
        "deletedAt": None,
        "$or": [
            {"seoFreshAt": {"$exists": False}},
            {"seoFreshAt": None},
            {"$expr": {"$gt": ["$updatedAt", "$seoFreshAt"]}},
            {"seoValidationStatus": {"$nin": ["APPROVED", "REJECTED"]}},
            _version_gap_clause(),
        ],
    }


async def reconcile(
    db,
    *,
    apply: bool = False,
    batch_size: int = DEFAULT_BATCH,
    max_enqueue: int = DEFAULT_MAX_ENQUEUE,
    after_id: Optional[ObjectId] = None,
) -> Dict[str, Any]:
    """
    Scan one bounded batch of stale products.

    Returns a report with these exact meanings (the contract callers rely on):
      scanned       rows examined by this call across the stale and category-drift scans,
                    counted once per product. Equal to ``stale`` when every examined row is a
                    candidate; kept for compatibility.
      stale         distinct products that need attention on this pass: missing or changed SEO,
                    or category-version drift. Includes manualReview.
      manualReview  the subset of ``stale`` that a refresh cannot repair (APPROVED product whose
                    category is missing or has no numeric seoVersion). Never enqueued.
      enqueued      refresh jobs handed to the queue on this pass (apply only). Never includes
                    manualReview products; always 0 in dry-run.
      nextAfterId   resume cursor; None when the pass has reached the end (``done``).
    In dry-run (apply=False) nothing is written.
    """
    if batch_size < 1 or batch_size > 1000:
        raise ValueError("batch_size must be 1..1000")
    if max_enqueue < 0:
        raise ValueError("max_enqueue must be >= 0")
    if apply and max_enqueue < 1:
        raise ValueError("apply=True requires max_enqueue >= 1 so pagination makes progress")

    query = _stale_filter()
    if after_id is not None:
        query = {"$and": [query, {"_id": {"$gt": after_id}}]}

    cursor = db.products.find(query, {"_id": 1, "updatedAt": 1, "categoryId": 1}).sort("_id", 1).limit(batch_size)
    base_rows = await cursor.to_list(batch_size)
    rows = list(base_rows)
    drift_rows: list = []

    # Structural defects are classified for manual review, not enqueued. Checked for EVERY
    # candidate (both scans), so a product with a missing category never churns through the
    # worker. A candidate whose category is structurally invalid is reported, then dropped
    # from the work list.
    manual_review_ids: set = set()
    category_cache: Dict[Any, Any] = {}

    async def _category(category_id):
        if category_id not in category_cache:
            category_cache[category_id] = await db.categories.find_one(
                {"_id": category_id}, {"seoVersion": 1})
        return category_cache[category_id]

    if cat_events.category_gate_enabled():
        for row in base_rows:
            # Only an APPROVED product with a structurally invalid category is a defect the
            # worker cannot repair. Any other stale product (no SEO, changed source) is still
            # refreshed by the worker, as before.
            if row.get("seoValidationStatus") != "APPROVED":
                continue
            cat = await _category(row.get("categoryId"))
            if category_needs_manual_review(cat):
                manual_review_ids.add(row["_id"])

    # Category-version drift: an APPROVED product whose seoCategoryVersion no longer matches
    # its category's seoVersion is hidden by the publication gate and needs a refresh.
    # Detected here (not in _stale_filter) because the comparison spans two collections.
    if cat_events.category_gate_enabled():
        drift_query = {"$and": [{"isActive": {"$ne": False}}, {"seoValidationStatus": "APPROVED"}]}
        if after_id is not None:
            drift_query["_id"] = {"$gt": after_id}
        drift_rows = await db.products.find(
            drift_query, {"_id": 1, "updatedAt": 1, "categoryId": 1, "seoCategoryVersion": 1}
        ).sort("_id", 1).limit(batch_size).to_list(batch_size)
        drift_ids = set()
        for prod in drift_rows:
            # A missing category yields None here, which category_version_drifted treats as drift.
            cat = await _category(prod.get("categoryId"))
            current = cat.get("seoVersion") if cat else None
            if category_version_drifted(prod.get("seoCategoryVersion"), current):
                if prod["_id"] in manual_review_ids or category_needs_manual_review(cat):
                    manual_review_ids.add(prod["_id"])
                else:
                    drift_ids.add(prod["_id"])
        if drift_ids:
            known = {r["_id"] for r in rows}
            rows = sorted(
                rows + [{"_id": i} for i in drift_ids if i not in known],
                key=lambda r: r["_id"],
            )

    # Manual-review products are classified, not enqueued. They are removed from the work
    # list but still count as handled, so the cursor moves past them and pagination ends.
    # `stale` is the union of detected candidates, so a product seen by both scans counts once.
    candidate_ids = {r["_id"] for r in rows} | manual_review_ids
    manual_review = len(manual_review_ids)
    stale = len(candidate_ids)
    work = [r for r in rows if r["_id"] not in manual_review_ids]
    queue = q.SEORefreshQueue(db)
    enqueued = 0
    # Cursor advances only past rows actually handled. Rows beyond the enqueue cap
    # are not skipped: the next call resumes from the last handled row.
    last_handled = None
    capped = False
    queue_unavailable = False
    for row in work:
        if apply:
            if enqueued >= max_enqueue:
                capped = True
                break
            outcome = await queue.enqueue(q.ENTITY_PRODUCT, str(row["_id"]), "reconciliation")
            # A deferred enqueue means the queue is unavailable (unique index not
            # verified). Treat it exactly like a failure: stop BEFORE this row so the
            # cursor cannot advance past a product that was never enqueued.
            if isinstance(outcome, dict) and outcome.get("deferred"):
                capped = True
                queue_unavailable = True
                break
            enqueued += 1
        last_handled = row["_id"]

    # The pass has examined every _id up to the end of each FULL window. The safe cursor is
    # the smallest such end: a full window that ends earlier must not be skipped past.
    full_window_ends = []
    if len(base_rows) == batch_size:
        full_window_ends.append(base_rows[-1]["_id"])
    if cat_events.category_gate_enabled() and len(drift_rows) == batch_size:
        full_window_ends.append(drift_rows[-1]["_id"])
    window_end = min(full_window_ends) if full_window_ends else None

    if capped:
        next_after = last_handled
    else:
        next_after = window_end
    report = {
        "mode": "apply" if apply else "dry-run",
        "queueUnavailable": queue_unavailable,
        "scanned": stale,
        "stale": stale,
        "manualReview": manual_review,
        "enqueued": enqueued,
        "nextAfterId": str(next_after) if next_after else None,
        "done": next_after is None,
    }
    logger.info("SEO reconciliation %s", report)
    return report


# ---------------------------------------------------------------------------
# Scheduling (Priority 3). Bounded, durable, stoppable. Opt-in only.
# ---------------------------------------------------------------------------

CURSOR_COLLECTION = "seo_reconciler_state"
CURSOR_KEY = "product_reconcile"
DEFAULT_INTERVAL_SECONDS = 300


async def load_cursor(db, *, lease=None) -> Optional[ObjectId]:
    """Return the persisted resume point (last handled product _id), or None to restart.

    The resume point lives in the SAME document as the tick lease (``CURSOR_KEY`` and
    ``LEASE_KEY`` are the same value), which is what makes a fenced cursor write a
    single atomic operation. ``lease`` is accepted for symmetry with ``save_cursor``
    and is not needed to read: a stale owner reading a cursor cannot corrupt it.
    """
    doc = await db[CURSOR_COLLECTION].find_one({"_id": CURSOR_KEY})
    return doc.get("afterId") if doc else None


async def save_cursor(db, after_id: Optional[ObjectId], *, lease=None) -> bool:
    """Persist the resume point. None resets to the start (a full pass completed).

    ATOMIC FENCING. The resume point and the tick lease are the SAME DOCUMENT
    (``CURSOR_KEY == LEASE_KEY``), so "do I still own the lease?" and "write the
    cursor" are ONE conditional ``find_one_and_update``: the ownership filter and the
    update are applied by MongoDB as a single atomic operation on a single document.
    There is no window between a check and a write, because there is no separate
    check -- an earlier version awaited a ``fence()`` callback and then wrote, and a
    takeover landing between those two awaits let a superseded instance commit a
    cursor point computed from a scan another instance had already moved past.

    The filter requires, at the instant of the write:

      * the document still carries THIS lease's ``token`` and ``owner``, and
      * that lease is still unexpired (``expiresAt > now``).

    Those two conditions make the write and a competing ``acquire()`` mutually
    exclusive even though they are different operations: a takeover only succeeds by
    changing ``token``, and a single-document update is atomic, so exactly one of
    "the old owner writes" and "the new owner acquires" can be observed first. If the
    acquire is first the token no longer matches; if the write is first the write was
    made while the old lease was still valid. Either order is consistent, and in the
    losing case this method raises ``LeaseLostError`` WITHOUT touching the document.

    Both cursor operations are fenced the same way:

      * ADVANCING (``after_id`` given) uses ``$max``, so it can never install a
        smaller ``afterId`` than the one stored.
      * RESET (``after_id is None``) is a ``$set`` of ``afterId: None`` -- a wrap is
        by definition a move back to the start, and ``$max`` ignores null -- plus
        ``wrappedAt`` / ``lastPassAt`` so a completed pass is visible as such.

    Monotonicity therefore holds for the advancing write only; the wrap is safe
    because only the current lease owner can perform it.

    ``lease=None`` is the unfenced single-writer path (tooling and tests that hold the
    database directly). The production scheduler always passes its lease, so every
    cursor write the application makes is fenced.

    Timestamps: ``lastTickAt`` is written by EVERY successful call (liveness);
    ``lastPassAt``/``wrappedAt`` only on a wrap (completeness signal).

    Raises ``LeaseLostError`` when the lease was superseded; nothing is written then.
    """
    now = datetime.now(timezone.utc)

    if lease is None:
        # Unfenced path: no ownership to assert. Upsert is safe here precisely because
        # nothing is being claimed -- there is no other writer to fence against.
        if after_id is None:
            await db[CURSOR_COLLECTION].update_one(
                {"_id": CURSOR_KEY},
                {"$set": {
                    "afterId": None,
                    "wrappedAt": now,
                    "lastPassAt": now,
                    "lastTickAt": now,
                    "updatedAt": now,
                }},
                upsert=True,
            )
            return True
        await db[CURSOR_COLLECTION].update_one(
            {"_id": CURSOR_KEY},
            {"$max": {"afterId": after_id}, "$set": {"updatedAt": now, "lastTickAt": now}},
            upsert=True,
        )
        return True

    token = getattr(lease, "token", None)
    owner = getattr(lease, "owner", None)
    if not token:
        # Not holding a lease at all is the same outcome as having lost it.
        raise LeaseLostError(
            "reconciler cursor write refused: this instance does not hold the tick lease"
        )

    fenced_filter = {
        "_id": CURSOR_KEY,
        "token": token,
        "owner": owner,
        "expiresAt": {"$gt": now},
    }
    if after_id is None:
        update: Dict[str, Any] = {"$set": {
            "afterId": None,
            "wrappedAt": now,
            "lastPassAt": now,
            "lastTickAt": now,
            "updatedAt": now,
        }}
    else:
        update = {
            "$max": {"afterId": after_id},
            "$set": {"updatedAt": now, "lastTickAt": now},
        }

    # No upsert: an upsert here would create a document that asserts ownership, which
    # is exactly what the fence refuses to let a stale owner do.
    doc = await db[CURSOR_COLLECTION].find_one_and_update(
        fenced_filter, update, return_document=ReturnDocument.AFTER,
    )
    if doc is None:
        # Stop believing we own the lease: renew() and a later write must both fail.
        lease.token = None
        lease.expires_at = None
        raise LeaseLostError(
            "reconciler cursor write refused: this instance no longer holds the tick lease"
        )
    return True


# One tick at a time per event loop. A second caller WAITS rather than running a
# concurrent scan, so a single process can never load-check-and-store the cursor
# from two interleaved ticks (the classic read-modify-write regression). The lock is
# rebuilt when the running loop changes, so a new process loop or a test using
# asyncio.run() never inherits a lock bound to a dead loop.
_tick_lock = None
_tick_lock_loop = None


def _single_flight_lock():
    import asyncio
    global _tick_lock, _tick_lock_loop
    loop = asyncio.get_running_loop()
    if _tick_lock is None or _tick_lock_loop is not loop:
        _tick_lock = asyncio.Lock()
        _tick_lock_loop = loop
    return _tick_lock


async def run_scheduled_tick(db, *, batch_size: int = DEFAULT_BATCH,
                             max_enqueue: int = DEFAULT_MAX_ENQUEUE,
                             lease=None) -> Dict[str, Any]:
    """Process exactly one bounded batch, resuming from the durable cursor.

    Category events are resumed first (interrupted category fan-outs). Then one
    bounded batch of products is processed from the durable cursor.

    Serialised within this process by ``_single_flight_lock``: overlapping calls wait
    for the tick in flight instead of scanning at the same time.

    ``lease`` is the cross-instance tick lease. When supplied it is renewed twice
    during the tick -- once after the scan/enqueue phase and once immediately before
    the cursor write -- so a tick that runs longer than the lease TTL keeps its
    ownership instead of silently becoming stale. Renewal is deliberately placed
    BEFORE the durable write rather than on a background timer: the cursor write is
    the only irreversible effect, and a timer can always be starved by a long
    synchronous database call, whereas a check immediately before the write cannot.
    If renewal fails the owner has been superseded; ``save_cursor`` then refuses to
    write and the tick reports ``leaseLost`` instead of committing a cursor point
    derived from a scan another instance may have already moved past.
    """
    async with _single_flight_lock():
        # While the queue is unavailable (unique dedupe index unverified) every enqueue
        # would be deferred, so a tick could only churn: no product would be handled and
        # no category event could be retired safely. Skip the pass entirely and leave the
        # cursor untouched; the scheduler retries on its next interval.
        availability = q.queue_availability(db)
        if not availability["available"]:
            return {
                "mode": "skipped",
                "skipped": True,
                "reason": availability["reason"] or "queue unavailable",
                "queueState": availability["state"],
                "resumedFrom": None,
                "categoryEvents": None,
                "enqueued": 0,
            }
        category_recovery = await cat_events.recover_events(db)
        after_id = await load_cursor(db)
        report = await reconcile(
            db, apply=True, batch_size=batch_size, max_enqueue=max_enqueue, after_id=after_id,
        )
        next_id = ObjectId(report["nextAfterId"]) if report["nextAfterId"] else None

        # A long scan may have consumed most of the lease. Renew before the durable
        # write so a tick that overran its TTL cannot commit a stale cursor point.
        lease_lost = False
        if lease is not None:
            try:
                if not await lease.renew():
                    lease_lost = True
            except Exception as e:
                # A renewal we could not confirm is not a licence to write.
                logger.warning(
                    "SEO reconciler lease renewal failed before cursor write: %s",
                    type(e).__name__,
                )
                lease_lost = True

        if lease_lost:
            # Ownership of the scan is no longer ours: discard the result. The cursor
            # stays where it was, so the next owner re-scans this window. Replay is
            # safe (enqueue is deduplicated) and nothing is skipped.
            logger.warning(
                "SEO reconciler tick discarded: lease lost after scanning; cursor not advanced"
            )
            report["mode"] = "lease-lost"
            report["leaseLost"] = True
            report["nextAfterId"] = str(after_id) if after_id else None
            report["done"] = False
            report["resumedFrom"] = str(after_id) if after_id else None
            report["categoryEvents"] = category_recovery
            return report

        # One atomic fenced write: the ownership check and the cursor update are the
        # same conditional find_one_and_update, so no takeover can slip in between
        # them. A LeaseLostError here means the lease moved on after the renew above
        # (or during the write attempt) and the cursor must stay where it is.
        try:
            await save_cursor(db, next_id, lease=lease)
        except LeaseLostError:
            logger.warning(
                "SEO reconciler tick discarded: lease lost at cursor write; cursor not advanced"
            )
            report["mode"] = "lease-lost"
            report["leaseLost"] = True
            report["nextAfterId"] = str(after_id) if after_id else None
            report["done"] = False
            report["resumedFrom"] = str(after_id) if after_id else None
            report["categoryEvents"] = category_recovery
            return report
    report["resumedFrom"] = str(after_id) if after_id else None
    report["categoryEvents"] = category_recovery
    return report


# ---------------------------------------------------------------------------
# Cross-instance tick lease
# ---------------------------------------------------------------------------
# The scheduler is enabled by default and a deployment can run more than one
# application instance (Render replicas, several uvicorn/gunicorn workers). The
# asyncio lock above is PER PROCESS: it serialises ticks inside one interpreter and
# proves nothing about a second one, so without this lease every instance would run
# its own full sweep of the catalogue on every interval.
#
# The lease is one MongoDB document, and it is deliberately WEAK:
#
#   * every acquisition carries an expiry and an expired lease is immediately
#     acquirable, so a crashed instance can never block reconciliation for good;
#   * a fresh token per acquisition fences renew and release, so a stale owner that
#     lost the lease (expiry, clock skew, a long GC pause) can neither extend nor
#     delete it;
#   * acquisition is a single atomic find_one_and_update, so two instances racing
#     produce exactly one winner.
#
# It is coordination, not correctness. A tick that runs twice is still safe: the
# cursor write is monotonic (save_cursor) and every enqueue is deduplicated by the
# queue's partial unique index. The lease only stops duplicated WORK.
#
# A database error during acquire/renew is not fatal: the tick is skipped for this
# interval and retried, which is the same posture as a failed tick.

LEASE_COLLECTION = "seo_reconciler_state"
# DELIBERATELY the same value as CURSOR_KEY. The lease and the resume point used to be
# two documents in this collection, which forced ownership verification and the cursor
# write to be two separate operations and left a race between them. They are one
# document now, so a fenced cursor write is a single atomic find_one_and_update
# (see save_cursor). The admin health block in server.py reads the lease through this
# name and keeps working unchanged.
LEASE_KEY = CURSOR_KEY

# Bounded on both sides: long enough that a healthy instance keeps the lease across
# an interval, short enough that a dead instance is replaced within a few minutes.
# Never infinite, so it can never block future reconciliation permanently.
LEASE_MIN_TTL_SECONDS = 120
LEASE_MAX_TTL_SECONDS = 1800


def lease_ttl_seconds(interval: float) -> int:
    """TTL for the tick lease: about two intervals plus slack, kept in bounds."""
    try:
        wanted = int(float(interval) * 2) + 60
    except (TypeError, ValueError):
        wanted = LEASE_MIN_TTL_SECONDS
    return max(LEASE_MIN_TTL_SECONDS, min(LEASE_MAX_TTL_SECONDS, int(wanted)))


class ReconcilerLease:
    """A renewable, self-expiring MongoDB lease owned by one process.

    acquire() is atomic and returns True only for the single winner. renew() and
    release() are fenced by the acquisition token, so a stale owner cannot affect a
    lease that has since moved on. Every lease expires, so a crash is recoverable by
    waiting rather than by an operator.
    """

    def __init__(self, db, *, interval: float = DEFAULT_INTERVAL_SECONDS,
                 owner: Optional[str] = None):
        self.db = db
        self.owner = owner or q.worker_identity()
        self.ttl = lease_ttl_seconds(interval)
        self.token: Optional[str] = None
        self.expires_at: Optional[datetime] = None

    @property
    def held(self) -> bool:
        return self.token is not None

    def _collection(self):
        return self.db[LEASE_COLLECTION]

    async def acquire(self) -> bool:
        """Take the lease, or extend it when this owner already holds it.

        Returns False when another live owner holds it. A DuplicateKeyError from the
        upsert means another instance inserted the lease first: contention, not an
        error. Any other database error propagates so the caller can skip and retry.
        """
        import secrets

        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=self.ttl)
        token = self.token or secrets.token_hex(8)
        # One document holds BOTH the lease fields and the cursor fields. The filter
        # is a plain document (not a ``$and`` around the ``$or``) so the upsert fallback
        # can still derive ``_id`` from ``_id`` + equality conditions; the ``$or`` is
        # what makes an expired or released lease acquirable.
        filter_ = {
            "_id": LEASE_KEY,
            "$or": [
                {"owner": self.owner, "token": token},   # ours: renew in place
                {"expiresAt": None},                     # released
                {"expiresAt": {"$lt": now}},             # expired
                {"expiresAt": {"$exists": False}},       # legacy / never set
            ],
        }
        update = {"$set": {
            "owner": self.owner,
            "token": token,
            "acquiredAt": now,
            "expiresAt": expires,
            "ttlSeconds": self.ttl,
            "updatedAt": now,
        }}
        try:
            doc = await self._collection().find_one_and_update(
                filter_, update, upsert=True, return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            return False
        if not doc or doc.get("token") != token or doc.get("owner") != self.owner:
            return False
        self.token = token
        self.expires_at = expires
        return True

    async def renew(self) -> bool:
        """Extend THIS owner's lease. False when the lease is no longer ours."""
        if not self.held:
            return False
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=self.ttl)
        # Fenced by owner+token ONLY, deliberately. Requiring a still-unexpired lease
        # would throw away the work of a tick that merely outran its TTL while nobody
        # else took over -- the exact case renewal exists to survive. Ownership is what
        # matters, and a takeover always replaces the token, so a superseded owner still
        # fails here. After a successful renew the expiry is in the future, so no
        # acquire() can interleave between this renewal and the fenced cursor write.
        result = await self._collection().update_one(
            {"_id": LEASE_KEY, "owner": self.owner, "token": self.token},
            {"$set": {"expiresAt": expires, "updatedAt": now}},
        )
        if result.matched_count != 1:
            # Expired and taken over, or released: stop believing we hold it.
            self.token = None
            self.expires_at = None
            return False
        self.expires_at = expires
        return True

    async def release(self) -> bool:
        """Give the lease up so another instance can tick at once.

        Fenced by token, so this can never free a lease a newer owner holds. The
        document is left in place with expiresAt=None rather than deleted, so an
        operator can still see who last held it. Best effort: never raises.
        """
        if not self.held:
            return False
        now = datetime.now(timezone.utc)
        token = self.token
        self.token = None
        self.expires_at = None
        try:
            # Only the lease fields are cleared. The cursor fields on the same document
            # (afterId, lastTickAt, lastPassAt) are untouched, so releasing the lease
            # can never lose the resume point.
            result = await self._collection().update_one(
                {"_id": LEASE_KEY, "owner": self.owner, "token": token},
                {"$set": {"expiresAt": None, "releasedAt": now, "updatedAt": now}},
            )
        except Exception as e:
            logger.warning("SEO reconciler lease release failed: %s", type(e).__name__)
            return False
        return result.modified_count == 1

    async def owner_of(self) -> Optional[str]:
        """Read-only: who holds the lease right now, if anyone. Never raises."""
        try:
            doc = await self._collection().find_one({"_id": LEASE_KEY})
        except Exception:
            return None
        if not doc:
            return None
        expires = doc.get("expiresAt")
        # Normalised before the comparison, exactly as the recovery sweep does. The
        # application client is built WITHOUT tz_aware, so a stored ``expiresAt`` is
        # NAIVE UTC while ``datetime.now(timezone.utc)`` is AWARE; comparing the two
        # raised TypeError out of a method documented "Never raises". The isinstance
        # guard is kept so a missing, null or corrupt value still means "nobody holds
        # it" instead of a raised AttributeError. Ownership and expiry semantics are
        # unchanged -- only the comparison is made type-consistent.
        if isinstance(expires, datetime) and (
            q._as_aware_utc(expires) > datetime.now(timezone.utc)
        ):
            return doc.get("owner")
        return None


class SEOReconcilerScheduler:
    """One bounded tick every ``interval`` seconds. Started/stopped with the app lifecycle.

    Ticks are coordinated ACROSS instances by :class:`ReconcilerLease`, so N replicas
    do not each sweep the catalogue. Within one process the single-flight lock still
    applies. The lease expires on its own, so a dead instance is replaced and can never
    block reconciliation permanently. With ``db=None`` (tests, tooling) no lease is used
    and the loop behaves exactly as before.
    """

    def __init__(self, db, *, interval: float = DEFAULT_INTERVAL_SECONDS,
                 batch_size: int = DEFAULT_BATCH, max_enqueue: int = DEFAULT_MAX_ENQUEUE):
        if interval <= 0:
            raise ValueError("interval must be > 0")
        self.db = db
        self.interval = interval
        self.batch_size = batch_size
        self.max_enqueue = max_enqueue
        self._task = None
        self._stop = None
        # No lease without a database: tests construct the scheduler with db=None.
        self.lease = ReconcilerLease(db, interval=interval) if db is not None else None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        import asyncio
        if self.running:
            return
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._loop())
        logger.info("SEO reconciler scheduler started (interval=%ss)", self.interval)

    async def stop(self, timeout: float = 10.0) -> None:
        import asyncio
        if self._task is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(self._task, timeout=timeout)
        except asyncio.TimeoutError:
            self._task.cancel()
            logger.warning("SEO reconciler scheduler did not stop in %ss; cancelled", timeout)
        except Exception:
            logger.exception("SEO reconciler scheduler exited with error")
        finally:
            self._task = None
        # Free the cross-instance lease so another replica can tick immediately
        # instead of waiting for the TTL to expire. Never fatal on shutdown.
        if self.lease is not None:
            try:
                await self.lease.release()
            except Exception as e:
                logger.warning("SEO reconciler lease release on stop failed: %s", type(e).__name__)
        logger.info("SEO reconciler scheduler stopped")

    async def _loop(self) -> None:
        import asyncio
        while not self._stop.is_set():
            try:
                # Cross-instance gate: only the lease owner ticks. A failed acquire is
                # ordinary contention, not an error, so it is logged at debug level.
                if self.lease is not None and not await self.lease.acquire():
                    logger.debug(
                        "SEO reconciler tick skipped: another instance holds the tick lease"
                    )
                else:
                    report = await run_scheduled_tick(
                        self.db, batch_size=self.batch_size, max_enqueue=self.max_enqueue,
                        lease=self.lease,
                    )
                    logger.info("SEO reconciler tick %s", report)
            except Exception as exc:
                # Explicit visibility: log the error type; the cursor was not advanced.
                logger.error("SEO reconciler tick failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass
