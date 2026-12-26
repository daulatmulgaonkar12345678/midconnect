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
from typing import Any, Dict, Optional

from bson import ObjectId

from services import seo_category_events as cat_events
from services import seo_refresh_queue as q

logger = logging.getLogger("seo_refresh_reconciler")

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

    Read-only expression: product documents are never rewritten to normalise a
    version.
    """
    return {"$convert": {"input": "$" + field, "to": "double", "onError": 0, "onNull": 0}}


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
    for row in work:
        if apply:
            if enqueued >= max_enqueue:
                capped = True
                break
            await queue.enqueue(q.ENTITY_PRODUCT, str(row["_id"]), "reconciliation")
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


async def load_cursor(db) -> Optional[ObjectId]:
    """Return the persisted resume point (last handled product _id), or None to restart."""
    doc = await db[CURSOR_COLLECTION].find_one({"_id": CURSOR_KEY})
    return doc.get("afterId") if doc else None


async def save_cursor(db, after_id: Optional[ObjectId]) -> None:
    """Persist the resume point. None resets to the start (a full pass completed)."""
    await db[CURSOR_COLLECTION].update_one(
        {"_id": CURSOR_KEY},
        {"$set": {"afterId": after_id}},
        upsert=True,
    )


async def run_scheduled_tick(db, *, batch_size: int = DEFAULT_BATCH,
                             max_enqueue: int = DEFAULT_MAX_ENQUEUE) -> Dict[str, Any]:
    """Process exactly one bounded batch, resuming from the durable cursor.

    Category events are resumed first (interrupted category fan-outs). Then one
    bounded batch of products is processed from the durable cursor.
    """
    category_recovery = await cat_events.recover_events(db)
    after_id = await load_cursor(db)
    report = await reconcile(
        db, apply=True, batch_size=batch_size, max_enqueue=max_enqueue, after_id=after_id,
    )
    next_id = ObjectId(report["nextAfterId"]) if report["nextAfterId"] else None
    await save_cursor(db, next_id)
    report["resumedFrom"] = str(after_id) if after_id else None
    report["categoryEvents"] = category_recovery
    return report


class SEOReconcilerScheduler:
    """One bounded tick every ``interval`` seconds. Started/stopped with the app lifecycle."""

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
        logger.info("SEO reconciler scheduler stopped")

    async def _loop(self) -> None:
        import asyncio
        while not self._stop.is_set():
            try:
                report = await run_scheduled_tick(
                    self.db, batch_size=self.batch_size, max_enqueue=self.max_enqueue,
                )
                logger.info("SEO reconciler tick %s", report)
            except Exception as exc:
                # Explicit visibility: log the error type; the cursor was not advanced.
                logger.error("SEO reconciler tick failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass
