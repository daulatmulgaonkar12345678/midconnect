"""
SEO CATEGORY VERSIONING, DURABLE OUTBOX AND PUBLICATION GATE
============================================================

A category has an integer ``seoVersion``. Every SEO-relevant category change
(today: a rename, because the SEO text and source fingerprint use the category
name) bumps it. Each product stores ``seoCategoryVersion`` = the category
version its SEO was generated against. A product is publicly visible only when
its stored version equals the category's current version (fail closed).

Event-first workflow (crash-safe, idempotent). Do NOT reorder:

  1. read the current category version, compute the target = current + 1
  2. INSERT the event (status PENDING) BEFORE touching the category
  3. apply the category update with an optimistic guard on the version
     (``seoVersion`` must still equal the value read in step 1)
  4. record APPLIED on the event
  5. fan out: enqueue an SEO refresh for every product of the category, in
     pages keyed by _id, recording progress on the event after each page
  6. mark COMPLETE only after every affected product was enqueued

A crash after step 2 leaves a PENDING event; ``recover_events`` resolves it
(applied -> continue fan-out; not applied -> recorded as NOT_APPLIED, never
silently dropped). Duplicate events are impossible for one (categoryId,
targetVersion) pair thanks to a unique index. Concurrent edits lose the
optimistic guard and are answered with ``CategoryVersionConflict``.

Publication gate
----------------
``SEO_CATEGORY_VERSION_GATE`` (environment):
  * unset / "enforce" (code default): products must match the category version.
  * "disabled": ONLY the category-version clause is skipped. SEO APPROVED,
    deletion, activity, GST and seller restrictions always still apply.
Deployment disables the gate only after a controlled refresh is approved.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from bson import ObjectId
from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError

from services import seo_refresh_queue as q

logger = logging.getLogger("seo_category_events")

EVENTS_COLLECTION = "seo_category_events"
GATE_ENV = "SEO_CATEGORY_VERSION_GATE"
GATE_ENFORCE = "enforce"
GATE_DISABLED = "disabled"

EVENT_PENDING = "PENDING"          # recorded, category not yet updated
EVENT_APPLIED = "APPLIED"          # category updated, fan-out in progress
EVENT_COMPLETE = "COMPLETE"        # every affected product enqueued
EVENT_CONFLICT = "CONFLICT"        # optimistic guard lost; category NOT updated
EVENT_NOT_APPLIED = "NOT_APPLIED"  # crashed before the category update; kept, reported

FANOUT_PAGE = 500
_gate_warned = False


class CategoryVersionConflict(Exception):
    """The category changed concurrently; the optimistic guard rejected this change."""


# ------------------------------------------------------------------ gate flag

def category_gate_enabled() -> bool:
    """Fail closed: anything other than the explicit 'disabled' enforces the gate."""
    global _gate_warned
    value = (os.getenv(GATE_ENV) or GATE_ENFORCE).strip().lower()
    if value == GATE_DISABLED:
        if not _gate_warned:
            logger.warning("category-version publication gate DISABLED by %s; "
                           "other publication rules still apply", GATE_ENV)
            _gate_warned = True
        return False
    return True


def _version_or_none(value: Any) -> Optional[int]:
    """Numeric version or None. bool is rejected (it is an int subclass)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def product_category_version_matches(product: Optional[Dict[str, Any]], category: Optional[Dict[str, Any]]) -> bool:
    """In-memory twin of the category-version gate. Missing data fails closed."""
    if not category_gate_enabled():
        return True
    if not product or not category:
        return False
    stamped = _version_or_none(product.get("seoCategoryVersion"))
    current = _version_or_none(category.get("seoVersion"))
    return stamped is not None and current is not None and stamped == current


async def product_is_category_current(db, product: Optional[Dict[str, Any]]) -> bool:
    """Database-backed check for one product (reads its category)."""
    if not category_gate_enabled():
        return True
    if not product or product.get("categoryId") is None:
        return False
    category = await db.categories.find_one({"_id": product["categoryId"]}, {"seoVersion": 1})
    return product_category_version_matches(product, category)


async def category_current_product_ids(db, product_ids=None) -> Optional[List[ObjectId]]:
    """Ids of products whose stored category version matches the category's current version.

    Returns None when the gate is disabled (meaning: no category restriction).
    Needed by find-based public reads, because a plain filter cannot compare a
    product document with its category document. ``product_ids`` optionally
    restricts the scan.
    """
    if not category_gate_enabled():
        return None
    pipeline: List[Dict[str, Any]] = []
    if product_ids is not None:
        pipeline.append({"$match": {"_id": {"$in": list(product_ids)}}})
    pipeline.append({"$lookup": {
        "from": "categories",
        "localField": "categoryId",
        "foreignField": "_id",
        "as": "cat",
    }})
    pipeline.append({"$match": {"$expr": {"$and": [
        {"$isNumber": "$seoCategoryVersion"},
        {"$gt": [{"$size": "$cat"}, 0]},
        {"$isNumber": {"$arrayElemAt": ["$cat.seoVersion", 0]}},
        {"$eq": ["$seoCategoryVersion", {"$arrayElemAt": ["$cat.seoVersion", 0]}]},
    ]}}})
    pipeline.append({"$project": {"_id": 1}})
    rows = await db.products.aggregate(pipeline).to_list(None)
    return [r["_id"] for r in rows]


def category_version_lookup_stages(product_field: str = "product_info") -> List[Dict[str, Any]]:
    """Aggregation stages that enforce the category-version gate on a joined product.

    Must follow the ``$lookup`` that joins the product into ``product_field``.
    Returns [] when the gate is disabled. Fails closed: the stored product
    version and the category version must both be numeric and equal.
    """
    if not category_gate_enabled():
        return []
    cat_field = product_field + "__category"
    stamped = "$" + product_field + ".seoCategoryVersion"
    current = "$" + cat_field + ".seoVersion"
    return [
        {"$lookup": {
            "from": "categories",
            "localField": product_field + ".categoryId",
            "foreignField": "_id",
            "as": cat_field,
        }},
        {"$match": {"$expr": {"$and": [
            {"$gt": [{"$size": "$" + cat_field}, 0]},
            {"$isNumber": stamped},
            {"$isNumber": {"$arrayElemAt": [current, 0]}},
            {"$eq": [stamped, {"$arrayElemAt": [current, 0]}]},
        ]}}},
    ]


# --------------------------------------------------------- event persistence

async def ensure_indexes(db) -> None:
    """Unique (categoryId, targetVersion): one event per category change."""
    coll = db[EVENTS_COLLECTION]
    await coll.create_index(
        [("categoryId", ASCENDING), ("targetVersion", ASCENDING)],
        unique=True,
        name="uniq_category_target",
    )
    await coll.create_index([("status", ASCENDING), ("createdAt", ASCENDING)], name="status_createdAt")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _record_event(db, category_oid: ObjectId, from_version: int, target: int, change: Dict[str, Any]):
    """Insert the event before the category changes.

    Returns (event, created). A (category, target) pair has one event; when it
    already exists another request is changing the same version, so created is
    False and the caller must not apply or mutate it.
    """
    now = _utcnow()
    doc = {
        "categoryId": category_oid,
        "fromVersion": from_version,
        "targetVersion": target,
        "change": change,
        "status": EVENT_PENDING,
        "appliedAt": None,
        "fanoutCursor": None,
        "productsEnqueued": 0,
        "lastError": None,
        "createdAt": now,
        "updatedAt": now,
        "completedAt": None,
    }
    try:
        result = await db[EVENTS_COLLECTION].insert_one(doc)
        doc["_id"] = result.inserted_id
        return doc, True
    except DuplicateKeyError:
        existing = await db[EVENTS_COLLECTION].find_one(
            {"categoryId": category_oid, "targetVersion": target})
        if existing is None:
            raise
        return existing, False


async def _set_event(db, event_id, fields: Dict[str, Any]) -> None:
    await db[EVENTS_COLLECTION].update_one(
        {"_id": event_id}, {"$set": {**fields, "updatedAt": _utcnow()}})


# ------------------------------------------------------------- main workflow

async def apply_category_change(db, category_oid: ObjectId, change: Dict[str, Any], add_to_set: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Run the event-first workflow for one SEO-relevant category change.

    ``change`` holds the camelCase fields to set on the category (for example the
    new name and slug); ``add_to_set`` optional $addToSet entries (legacy slugs).
    It must NOT contain seoVersion; that is computed here. Returns the completed
    event. Raises CategoryVersionConflict when the optimistic guard or the slug
    unique index rejects the change (event recorded as CONFLICT, category untouched).
    """
    # 1. read the current version and compute the target
    category = await db.categories.find_one({"_id": category_oid}, {"seoVersion": 1})
    if category is None:
        raise LookupError("category not found")
    from_version = _version_or_none(category.get("seoVersion")) or 0
    target = from_version + 1

    # 2. record the event BEFORE the category changes
    event, created = await _record_event(db, category_oid, from_version, target, change)
    if not created:
        # Another request already claimed this target. Its event is not ours: never
        # mutate it, and never treat this change as applied.
        raise CategoryVersionConflict("another change to this category version is in progress")

    # 3. optimistic apply: only while the version still equals what we read
    guard = {"_id": category_oid, "seoVersion": from_version if from_version else None}
    update: Dict[str, Any] = {"$set": {**change, "seoVersion": target}}
    if add_to_set:
        update["$addToSet"] = add_to_set
    try:
        result = await db.categories.update_one(guard, update)
    except DuplicateKeyError:
        # Slug unique index rejected the write (concurrent claim): recorded, not applied.
        await _set_event(db, event["_id"], {"status": EVENT_CONFLICT, "lastError": "slug conflict"})
        raise CategoryVersionConflict("category slug conflict")
    if result.matched_count == 0:
        # A guard miss is always a conflict: our change is NOT applied. A version
        # reached by another writer must not be mistaken for our applied state.
        moved = await db.categories.find_one({"_id": category_oid}, {"seoVersion": 1})
        current = _version_or_none((moved or {}).get("seoVersion")) or 0
        await _set_event(db, event["_id"], {
            "status": EVENT_CONFLICT,
            "lastError": f"version moved to {current} before apply",
        })
        raise CategoryVersionConflict(f"category changed concurrently (version {current})")

    # 4. record the applied state
    await _set_event(db, event["_id"], {"status": EVENT_APPLIED, "appliedAt": _utcnow()})
    event["status"] = EVENT_APPLIED

    # 5-6. fan out, then complete
    return await fan_out_event(db, event)


async def fan_out_event(db, event: Dict[str, Any]) -> Dict[str, Any]:
    """Enqueue a refresh for every product of the event's category, resumably.

    Safe to repeat: enqueue coalesces per product, and the cursor advances only
    after a page is enqueued. Completion happens only when the scan reaches the
    end, so a crash leaves the event APPLIED and it is resumed.
    """
    queue = q.SEORefreshQueue(db)
    cursor_id = event.get("fanoutCursor")
    enqueued_total = event.get("productsEnqueued", 0) or 0
    while True:
        query: Dict[str, Any] = {"categoryId": event["categoryId"]}
        if cursor_id is not None:
            query["_id"] = {"$gt": cursor_id}
        rows = await db.products.find(query, {"_id": 1}).sort("_id", 1).limit(FANOUT_PAGE).to_list(FANOUT_PAGE)
        if not rows:
            break
        deferred = False
        for row in rows:
            outcome = await queue.enqueue(q.ENTITY_PRODUCT, str(row["_id"]), "category_version_changed")
            # The queue is unavailable: leave the event APPLIED with the cursor at the
            # last fully-enqueued page, so it resumes later. Advancing the cursor past a
            # deferred product would retire the event with that product never queued.
            if isinstance(outcome, dict) and outcome.get("deferred"):
                deferred = True
                break
        if deferred:
            logger.warning(
                "category event %s paused at cursor %s: SEO refresh queue unavailable",
                event["_id"], cursor_id,
            )
            return event
        cursor_id = rows[-1]["_id"]
        enqueued_total += len(rows)
        await _set_event(db, event["_id"], {"fanoutCursor": cursor_id, "productsEnqueued": enqueued_total})
    await _set_event(db, event["_id"], {"status": EVENT_COMPLETE, "completedAt": _utcnow(), "lastError": None})
    event["status"] = EVENT_COMPLETE
    event["productsEnqueued"] = enqueued_total
    logger.info("category event %s complete: %d products enqueued", event["_id"], enqueued_total)
    return event


async def recover_events(db, *, older_than_seconds: int = 60, limit: int = 100) -> Dict[str, int]:
    """Resume interrupted events. Called by the reconciler.

    APPLIED events continue their fan-out. A PENDING event older than the grace
    period is checked: if the category already holds the target version it
    continues; otherwise the category was never changed, so the event is kept
    and marked NOT_APPLIED for review (never deleted).
    """
    report = {"resumed": 0, "notApplied": 0}
    cutoff = _utcnow() - timedelta(seconds=older_than_seconds)
    rows = await db[EVENTS_COLLECTION].find(
        {"$or": [
            {"status": EVENT_APPLIED},
            {"status": EVENT_PENDING, "createdAt": {"$lt": cutoff}},
        ]}
    ).sort("createdAt", 1).limit(limit).to_list(limit)

    for event in rows:
        if event["status"] == EVENT_PENDING:
            category = await db.categories.find_one({"_id": event["categoryId"]}, {"seoVersion": 1})
            current = _version_or_none((category or {}).get("seoVersion")) or 0
            if current < event["targetVersion"]:
                await _set_event(db, event["_id"], {
                    "status": EVENT_NOT_APPLIED,
                    "lastError": "crashed before the category update; category unchanged",
                })
                report["notApplied"] += 1
                continue
            await _set_event(db, event["_id"], {"status": EVENT_APPLIED, "appliedAt": _utcnow()})
            event["status"] = EVENT_APPLIED
        await fan_out_event(db, event)
        report["resumed"] += 1
    return report


async def count_unstamped_products(db, *, page_size: int = 500) -> Dict[str, int]:
    """Monitoring (read-only): products whose stored category version is missing or stale.

    Use to decide when the gate can be enabled after a controlled refresh.

    Batched: one category query per page of products instead of one per product,
    so the health endpoint stays usable on a realistic catalogue. The per-product
    comparison still goes through ``product_category_version_matches``, the same
    predicate the gate uses.
    """
    if page_size < 1:
        raise ValueError("page_size must be >= 1")
    total = 0
    unstamped = 0
    last_id = None
    while True:
        query: Dict[str, Any] = {} if last_id is None else {"_id": {"$gt": last_id}}
        page = await db.products.find(
            query, {"categoryId": 1, "seoCategoryVersion": 1}
        ).sort("_id", 1).limit(page_size).to_list(page_size)
        if not page:
            break
        last_id = page[-1]["_id"]

        category_ids = {p["categoryId"] for p in page if p.get("categoryId") is not None}
        categories_by_id: Dict[Any, Dict[str, Any]] = {}
        if category_ids:
            async for category in db.categories.find(
                {"_id": {"$in": list(category_ids)}}, {"seoVersion": 1}
            ):
                categories_by_id[category["_id"]] = category

        for product in page:
            total += 1
            category = (
                categories_by_id.get(product.get("categoryId"))
                if product.get("categoryId") is not None else None
            )
            if not product_category_version_matches(product, category):
                unstamped += 1
    return {"total": total, "unstamped": unstamped}
