"""
CATEGORY SEO VERSION MIGRATION (stamp-only, dry-run first, bounded, resumable)
==============================================================================

Existing APPROVED products can be hidden by the category-version gate only
because their ``seoCategoryVersion`` stamp is missing or stale. This module
restamps ONLY the products whose existing SEO is proven current. It never
regenerates text and never changes approval.

What a restamp may write (and nothing else):
  * ``seoCategoryVersion`` on the product, set to the category's current
    numeric ``seoVersion``.
  * ``seoCategoryVersionMigration`` on the product: a small marker stating the
    migration batch that did it (used for rollback and audit).

What a restamp must never write:
  seoValidationStatus, seoTitle, seoDescription, seoContent, seoVersion,
  seoSourceFingerprint, seoFreshAt, seoContentVersion, seoManuallyEdited,
  slug, isActive, isDeleted, deletedAt, status, GST/seller fields, listing
  fields, categories (no category write is performed at all).

The SEO refresh worker is NEVER called from here. The worker revalidates and can
change ``seoValidationStatus``, which a stamp-only migration must not do.

Classification (per product, pure, see ``classify_product``)
------------------------------------------------------------
  ALREADY_CURRENT          stamp already equals the category version. No write.
  SAFE_TO_RESTAMP          APPROVED, source fingerprint matches the recomputed
                           one, content version supported, category valid,
                           stamp missing or stale. Restamp candidate.
  NEEDS_REGENERATION       the SEO was generated from a source that has since
                           changed (fingerprint mismatch) or was never fingerprinted.
                           Must go through the worker, not this module.
  REJECTED                 seoValidationStatus == REJECTED. Left as is.
  NOT_APPROVED             seoValidationStatus is anything other than APPROVED or
                           REJECTED (PENDING, missing, unknown). Left as is.
  CATEGORY_MISSING         product.categoryId is absent or names no category.
  CATEGORY_VERSION_MISSING the category exists but has no numeric seoVersion.
                           Reported only. This module never initialises categories.
  FINGERPRINT_MISMATCH     APPROVED, but the stored fingerprint differs from the
                           recomputed one, or none is stored.
  CONTENT_VERSION_UNSUPPORTED the stored SEO version or content version is not one
                           this migration can vouch for.
  MANUAL_REVIEW            anything not covered above (uncertainty, bad types,
                           manually edited SEO, a deleted or inactive product).

Seller, GST and listing state are reported as diagnostics only. They never
change a classification and never block or permit a restamp, because publication
rules already enforce them on every public path.

Database writes
---------------
``dry_run_report`` performs zero writes. ``execute_restamp_batch`` writes only
through conditional ``update_one`` calls whose filter re-asserts every fact the
classification relied on (``_id``, status, fingerprint, stored version, category
version). A product that changed between classification and write matches zero
documents and is counted as ``stale_skipped``, never written.

Pagination is by ``_id`` with a bounded batch. The cursor (``next_after_id``)
advances only after a batch has been fully processed. A failed batch raises and
the caller keeps its previous cursor, so the batch is retried from the same
point. Each restamp writes one ledger row first (``seo_category_version_ledger``)
holding the previous stamp, so rollback can restore exactly what this migration
changed.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from bson import ObjectId

from services.publication_eligibility import SEO_APPROVED
from services.seo_content_validation import SEO_STATUS_REJECTED
from services.seo_category_events import _version_or_none
from services.seo_source_fingerprint import compute_seo_source_fingerprint

logger = logging.getLogger("seo_category_version_migration")

LEDGER_COLLECTION = "seo_category_version_ledger"
BATCH_LOG_COLLECTION = "seo_category_version_batches"
MIGRATION_MARKER_FIELD = "seoCategoryVersionMigration"

# Classifications
ALREADY_CURRENT = "ALREADY_CURRENT"
SAFE_TO_RESTAMP = "SAFE_TO_RESTAMP"
NEEDS_REGENERATION = "NEEDS_REGENERATION"
REJECTED = "REJECTED"
NOT_APPROVED = "NOT_APPROVED"
CATEGORY_MISSING = "CATEGORY_MISSING"
CATEGORY_VERSION_MISSING = "CATEGORY_VERSION_MISSING"
FINGERPRINT_MISMATCH = "FINGERPRINT_MISMATCH"
CONTENT_VERSION_UNSUPPORTED = "CONTENT_VERSION_UNSUPPORTED"
MANUAL_REVIEW = "MANUAL_REVIEW"

ALL_CLASSIFICATIONS = (
    ALREADY_CURRENT, SAFE_TO_RESTAMP, NEEDS_REGENERATION, REJECTED, NOT_APPROVED,
    CATEGORY_MISSING, CATEGORY_VERSION_MISSING, FINGERPRINT_MISMATCH,
    CONTENT_VERSION_UNSUPPORTED, MANUAL_REVIEW,
)

# Only SEO content generated by a worker version this migration has verified may
# be restamped. Bump deliberately, together with a review of the generator.
SUPPORTED_SEO_VERSIONS = (8,)

# The only product fields a restamp is allowed to set.
RESTAMP_FIELDS = ("seoCategoryVersion", MIGRATION_MARKER_FIELD)

# Source fields hashed into the SEO fingerprint. The write guard re-asserts them.
SOURCE_GUARD_FIELDS = ("name", "description", "specifications", "manufacturer", "productType", "attributes")

# Product fields the classification depends on.
PROJECTION = {
    "name": 1, "description": 1, "specifications": 1, "manufacturer": 1,
    "productType": 1, "attributes": 1, "categoryId": 1, "isActive": 1,
    "isDeleted": 1, "deletedAt": 1, "seoValidationStatus": 1, "seoVersion": 1,
    "seoContentVersion": 1, "seoSourceFingerprint": 1, "seoManuallyEdited": 1,
    "seoCategoryVersion": 1, "seoFreshAt": 1, "seoValidatedAt": 1,
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _is_deleted_or_inactive(product: Dict[str, Any]) -> bool:
    return (
        product.get("isActive") is False
        or product.get("isDeleted") is True
        or product.get("deletedAt") is not None
    )


def classify_product(product: Dict[str, Any], category: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Pure classification of one product against its category.

    ``category`` is the category document (or None when it does not exist).
    Returns {"classification": ..., "reason": ..., "expectedCategoryVersion": ...}.
    Never raises on odd data: anything unexpected is MANUAL_REVIEW.
    """
    status = product.get("seoValidationStatus")
    stamp = _version_or_none(product.get("seoCategoryVersion"))

    def result(cls: str, reason: str, expected: Optional[int] = None) -> Dict[str, Any]:
        return {"classification": cls, "reason": reason, "expectedCategoryVersion": expected}

    if _is_deleted_or_inactive(product):
        return result(MANUAL_REVIEW, "product is deleted or deactivated")
    if product.get("seoManuallyEdited") is True:
        return result(MANUAL_REVIEW, "SEO was manually edited; restamp is not applied to manual SEO")

    if status == SEO_STATUS_REJECTED:
        return result(REJECTED, "SEO validation is REJECTED")
    if status != SEO_APPROVED:
        return result(NOT_APPROVED, "SEO validation is not APPROVED")

    if product.get("categoryId") is None:
        return result(CATEGORY_MISSING, "product has no categoryId")
    if category is None:
        return result(CATEGORY_MISSING, "category document does not exist")

    current = _version_or_none(category.get("seoVersion"))
    if current is None:
        return result(CATEGORY_VERSION_MISSING, "category has no numeric seoVersion; not initialised by migration")

    # Source must be proven unchanged since the SEO was generated.
    stored_fp = product.get("seoSourceFingerprint")
    if not stored_fp or not isinstance(stored_fp, str):
        return result(FINGERPRINT_MISMATCH, "no stored source fingerprint", current)
    category_name = category.get("name")
    recomputed = compute_seo_source_fingerprint(product, category_name, product.get("categoryId"))
    if stored_fp != recomputed:
        return result(NEEDS_REGENERATION, "source changed since SEO was generated (fingerprint differs)", current)

    if product.get("seoVersion") not in SUPPORTED_SEO_VERSIONS:
        return result(CONTENT_VERSION_UNSUPPORTED, "SEO generator version is not supported by this migration", current)
    content_version = product.get("seoContentVersion")
    if not isinstance(content_version, str) or not content_version:
        return result(CONTENT_VERSION_UNSUPPORTED, "stored content version is missing", current)

    if stamp == current:
        return result(ALREADY_CURRENT, "stamp already matches the category version", current)
    if stamp is None or stamp != current:
        return result(SAFE_TO_RESTAMP, "stamp missing or stale; SEO proven current", current)
    return result(MANUAL_REVIEW, "unexpected state", current)  # pragma: no cover - defensive


def diagnostics(product: Dict[str, Any], listing_ok: Optional[bool] = None) -> Dict[str, Any]:
    """Read-only context. Never used to change a classification."""
    return {"isActive": product.get("isActive") is not False, "listingPublishable": listing_ok}


async def _load_categories(db, category_ids: List[Any]) -> Dict[Any, Dict[str, Any]]:
    if not category_ids:
        return {}
    rows = await db.categories.find(
        {"_id": {"$in": list(set(category_ids))}}, {"name": 1, "seoVersion": 1}
    ).to_list(None)
    return {row["_id"]: row for row in rows}


async def _page(db, batch_size: int, after_id: Optional[ObjectId]) -> List[Dict[str, Any]]:
    query: Dict[str, Any] = {}
    if after_id is not None:
        query["_id"] = {"$gt": after_id}
    return await db.products.find(query, PROJECTION).sort("_id", 1).limit(batch_size).to_list(batch_size)


def _empty_counts() -> Dict[str, int]:
    return {cls: 0 for cls in ALL_CLASSIFICATIONS}


async def dry_run_report(db, batch_size: int = 200, after_id: Optional[ObjectId] = None) -> Dict[str, Any]:
    """Classify one bounded page of products. Performs zero writes."""
    if batch_size < 1 or batch_size > 1000:
        raise ValueError("batch_size must be 1..1000")
    rows = await _page(db, batch_size, after_id)
    categories = await _load_categories(db, [r.get("categoryId") for r in rows if r.get("categoryId") is not None])
    counts = _empty_counts()
    items = []
    for product in rows:
        cat = categories.get(product.get("categoryId")) if product.get("categoryId") is not None else None
        verdict = classify_product(product, cat)
        counts[verdict["classification"]] += 1
        items.append({"_id": str(product["_id"]), **verdict})
    next_after = rows[-1]["_id"] if len(rows) == batch_size else None
    return {
        "mode": "dry-run",
        "scanned": len(rows),
        "counts": counts,
        "items": items,
        "nextAfterId": str(next_after) if next_after else None,
        "done": next_after is None,
    }


async def _restamp_one(db, product: Dict[str, Any], category: Dict[str, Any], batch_id: ObjectId,
                       classified_version: Optional[int] = None) -> str:
    """Write one restamp under a guard that re-asserts the classified facts.

    ``classified_version`` is the category version used during classification.
    The guarded write only proceeds when the category, read again now, still has
    the same identity and that same version. Returns "restamped" or "stale_skipped".
    The ledger row is written first and records the previous stamp for rollback.
    """
    # Re-read the category at write time: identity and version must still match the
    # classification. A rename or version bump in between must skip, never stamp.
    live = await db.categories.find_one({"_id": product.get("categoryId")}, {"seoVersion": 1})
    expected = _version_or_none((live or {}).get("seoVersion"))
    if expected is None or (classified_version is not None and expected != classified_version):
        await db[LEDGER_COLLECTION].insert_one({
            "batchId": batch_id, "productId": product["_id"], "status": "SKIPPED_STALE",
            "reason": "category version changed since classification" if live else "category missing",
            "createdAt": _utcnow(),
        })
        return "stale_skipped"
    if classified_version is not None:
        expected = classified_version
    previous = product.get("seoCategoryVersion")
    guard = {
        "_id": product["_id"],
        "seoValidationStatus": SEO_APPROVED,
        "seoSourceFingerprint": product.get("seoSourceFingerprint"),
        "seoVersion": product.get("seoVersion"),
        "seoContentVersion": product.get("seoContentVersion"),
        "categoryId": product.get("categoryId"),
        "seoCategoryVersion": previous,
        "seoValidatedAt": product.get("seoValidatedAt"),
        # Re-assert every source field the fingerprint covers, so a source edit that
        # lands after classification (leaving the stored fingerprint unchanged) blocks the write.
        **{field: product.get(field) for field in SOURCE_GUARD_FIELDS},
        "seoManuallyEdited": {"$ne": True},
        "isActive": {"$ne": False},
        "isDeleted": {"$ne": True},
        "deletedAt": None,
    }
    # MongoDB stores datetimes at millisecond precision. Truncate here so the value
    # read back later (used by rollback's exact-state guard) compares equal.
    _ts = _utcnow()
    now = _ts.replace(microsecond=(_ts.microsecond // 1000) * 1000)
    # The ledger row carries the snapshot of the state the migration WILL write, so a
    # crash after the product write is recoverable without guessing (see reconcile).
    await db[LEDGER_COLLECTION].insert_one({
        "batchId": batch_id,
        "productId": product["_id"],
        "categoryId": product.get("categoryId"),
        "previousSeoCategoryVersion": previous,
        "newSeoCategoryVersion": expected,
        "status": "PENDING",
        "createdAt": now,
        "writtenAt": now,
        "writtenFingerprint": product.get("seoSourceFingerprint"),
        "writtenSeoVersion": product.get("seoVersion"),
        "writtenContentVersion": product.get("seoContentVersion"),
        "writtenValidatedAt": product.get("seoValidatedAt"),
    })
    result = await db.products.update_one(
        guard,
        {"$set": {"seoCategoryVersion": expected, MIGRATION_MARKER_FIELD: {"batchId": batch_id, "at": now}}},
    )
    if result.matched_count == 1:
        # The written-state snapshot was stored on the PENDING row BEFORE the product
        # write (see the ledger insert above). Only the status changes here, so a crash
        # between the product write and this line leaves a PENDING row that
        # reconcile_pending_rows can prove and finish.
        await db[LEDGER_COLLECTION].update_one(
            {"batchId": batch_id, "productId": product["_id"], "status": "PENDING"},
            {"$set": {"status": "APPLIED"}},
        )
        return "restamped"
    # Product changed after classification: keep the ledger row as skipped, write nothing else.
    await db[LEDGER_COLLECTION].update_one(
        {"batchId": batch_id, "productId": product["_id"]}, {"$set": {"status": "SKIPPED_STALE"}})
    return "stale_skipped"


async def execute_restamp_batch(
    db,
    batch_size: int = 200,
    after_id: Optional[ObjectId] = None,
    max_updates: int = 200,
) -> Dict[str, Any]:
    """Classify one bounded page and restamp the SAFE_TO_RESTAMP products.

    At most ``max_updates`` restamps are written in one call. Idempotent: a
    product already at the category version is ALREADY_CURRENT and is not written.
    The returned ``nextAfterId`` is the cursor to resume from. The caller must
    persist it only after this call returns normally.
    """
    if batch_size < 1 or batch_size > 1000:
        raise ValueError("batch_size must be 1..1000")
    if max_updates < 1:
        # Zero cannot make progress and would return a capped batch with no cursor. Reject it.
        raise ValueError("max_updates must be >= 1")
    # Fail closed: an unreconciled PENDING row means a previous batch may have written a
    # product without finishing its ledger row. Reconcile it before starting another batch.
    if await _pending_exists(db):
        raise PendingLedgerError("unreconciled PENDING ledger rows exist; run reconcile before executing")

    rows = await _page(db, batch_size, after_id)
    categories = await _load_categories(db, [r.get("categoryId") for r in rows if r.get("categoryId") is not None])
    batch_id = ObjectId()
    counts = _empty_counts()
    restamped = 0
    stale_skipped = 0
    capped = False
    last_handled: Optional[ObjectId] = None
    processed = 0

    for product in rows:
        cat = categories.get(product.get("categoryId")) if product.get("categoryId") is not None else None
        verdict = classify_product(product, cat)
        cls = verdict["classification"]
        if cls == SAFE_TO_RESTAMP:
            if restamped >= max_updates:
                capped = True
                break
            outcome = await _restamp_one(db, product, cat, batch_id,
                                         classified_version=verdict["expectedCategoryVersion"])
            if outcome == "restamped":
                restamped += 1
                counts[cls] += 1
            else:
                stale_skipped += 1
        else:
            counts[cls] += 1
        last_handled = product["_id"]
        processed += 1

    if capped:
        next_after = last_handled
    else:
        next_after = rows[-1]["_id"] if len(rows) == batch_size else None

    summary = {
        "mode": "execute",
        "batchId": str(batch_id),
        "scanned": processed,
        "counts": counts,
        "restamped": restamped,
        "staleSkipped": stale_skipped,
        "cappedByMaxUpdates": capped,
        "nextAfterId": str(next_after) if next_after else None,
        "done": next_after is None and not capped,
    }
    await db[BATCH_LOG_COLLECTION].insert_one({**summary, "batchId": batch_id, "createdAt": _utcnow()})
    return summary


class PendingLedgerError(RuntimeError):
    """Raised when a new batch is refused because unreconciled PENDING rows exist."""


# Product facts the ledger snapshots at PENDING time. A recovery or rollback must find
# every one unchanged (equal to the recorded value) before it may act.
SNAPSHOT_FIELDS = (
    ("seoSourceFingerprint", "writtenFingerprint"),
    ("seoVersion", "writtenSeoVersion"),
    ("seoContentVersion", "writtenContentVersion"),
    ("seoValidatedAt", "writtenValidatedAt"),
)


def _snapshot_matches(product: Dict[str, Any], row: Dict[str, Any]) -> bool:
    """True only when every recorded fact still equals the product's current value."""
    if product.get("seoValidationStatus") != SEO_APPROVED:
        return False
    if product.get("categoryId") != row.get("categoryId"):
        return False
    if row.get("writtenAt") is None or row.get("writtenFingerprint") is None:
        return False
    return all(product.get(p) == row.get(r) for p, r in SNAPSHOT_FIELDS)


async def _set_ledger_status(db, row_id: ObjectId, expected_status: str, update: Dict[str, Any]) -> bool:
    """Conditional ledger transition: only rows still in ``expected_status`` change."""
    result = await db[LEDGER_COLLECTION].update_one(
        {"_id": row_id, "status": expected_status}, {"$set": update})
    return result.matched_count == 1


async def _pending_exists(db) -> bool:
    return await db[LEDGER_COLLECTION].count_documents({"status": "PENDING"}, limit=1) > 0


async def _classify_pending(db, row: Dict[str, Any]) -> Dict[str, str]:
    """Decide what a PENDING row proves about its product. READ-ONLY.

    APPLIED          the product carries this batch's marker, the exact written
                     timestamp and the migration stamp, and the snapshot is intact.
    NOT_APPLIED      the product carries no marker and still holds the previous stamp,
                     and the snapshot is intact: the product write never happened.
    NEEDS_REVIEW     anything else. The row stays PENDING and blocks new batches.
    """
    product = await db.products.find_one({"_id": row.get("productId")})
    if product is None:
        return {"outcome": "NEEDS_REVIEW", "reason": "product no longer exists"}
    if not _snapshot_matches(product, row):
        return {"outcome": "NEEDS_REVIEW", "reason": "SEO or source state differs from the recorded snapshot"}
    marker = product.get(MIGRATION_MARKER_FIELD)
    stamp = product.get("seoCategoryVersion")
    if (
        isinstance(marker, dict)
        and marker.get("batchId") == row.get("batchId")
        and marker.get("at") == row.get("writtenAt")
        and stamp == row.get("newSeoCategoryVersion")
    ):
        return {"outcome": "APPLIED", "reason": "product carries this batch's marker and stamp"}
    if marker is None and stamp == row.get("previousSeoCategoryVersion"):
        return {"outcome": "NOT_APPLIED", "reason": "product untouched; the product write never happened"}
    return {"outcome": "NEEDS_REVIEW", "reason": "marker or stamp matches neither the pre- nor post-write state"}


async def plan_reconcile_pending_rows(db) -> Dict[str, Any]:
    """Read-only plan: classify every PENDING row. Performs ZERO writes."""
    counts = {"APPLIED": 0, "NOT_APPLIED": 0, "NEEDS_REVIEW": 0}
    details: List[Dict[str, Any]] = []
    async for row in db[LEDGER_COLLECTION].find({"status": "PENDING"}):
        verdict = await _classify_pending(db, row)
        counts[verdict["outcome"]] += 1
        details.append({"productId": str(row.get("productId")), "batchId": str(row.get("batchId")), **verdict})
    return {"mode": "dry-run", "counts": counts, "items": details, "writes": 0}


async def reconcile_pending_rows(db) -> Dict[str, Any]:
    """Finish PENDING rows whose outcome is provable. Fail closed for the rest.

    APPLIED rows become APPLIED; NOT_APPLIED rows become ABANDONED_NOT_APPLIED; both
    record ``recoveryOutcome`` and ``recoveredAt``. NEEDS_REVIEW rows are left PENDING
    with the reason recorded, so they keep blocking new batches until an operator
    resolves them. Each transition is conditional on the row still being PENDING, so
    a repeated run changes nothing further (idempotent). Never touches a product.
    """
    counts = {"APPLIED": 0, "NOT_APPLIED": 0, "NEEDS_REVIEW": 0, "alreadyReconciled": 0}
    details: List[Dict[str, Any]] = []
    async for row in db[LEDGER_COLLECTION].find({"status": "PENDING"}):
        verdict = await _classify_pending(db, row)
        outcome = verdict["outcome"]
        counts[outcome] += 1
        now = _utcnow()
        if outcome == "APPLIED":
            changed = await _set_ledger_status(db, row["_id"], "PENDING", {
                "status": "APPLIED", "recoveryOutcome": "reconciled_applied", "recoveredAt": now,
                "recoveryNote": verdict["reason"]})
        elif outcome == "NOT_APPLIED":
            changed = await _set_ledger_status(db, row["_id"], "PENDING", {
                "status": "ABANDONED_NOT_APPLIED", "recoveryOutcome": "reconciled_not_applied",
                "recoveredAt": now, "recoveryNote": verdict["reason"]})
        else:
            # Record the reason but keep the row PENDING so it still blocks new batches.
            res = await db[LEDGER_COLLECTION].update_one(
                {"_id": row["_id"], "status": "PENDING"},
                {"$set": {"recoveryOutcome": "needs_review", "recoveryNote": verdict["reason"],
                          "lastReconcileAt": now}},
            )
            changed = res.matched_count == 1
        if not changed:
            counts["alreadyReconciled"] += 1
        details.append({"productId": str(row.get("productId")), "batchId": str(row.get("batchId")), **verdict})
    return {"mode": "execute", "counts": counts, "items": details}


async def _classify_rollback(db, row: Dict[str, Any], batch_id: ObjectId) -> Dict[str, Any]:
    """Decide whether one migration-written product can be proven unchanged.

    Returns {"safe": bool, "reason": str, "guard": dict}. The guard is the exact
    conditional filter the revert write must use; it re-asserts every fact below so a
    change landing between this read and the write also blocks the revert.
    Fail closed: any missing recorded fact means "not provably unchanged".
    """
    product = await db.products.find_one({"_id": row.get("productId")})
    if product is None:
        return {"safe": False, "reason": "product no longer exists"}
    # Crash recovery: the revert may have succeeded before its ledger row was marked
    # ROLLED_BACK. Then the product no longer carries this batch's marker and holds the
    # previous stamp, with every recorded fact intact. That is provably restored, so the
    # row is reconciled instead of skipped forever. Requires previous != new, so an
    # applied product can never look restored.
    if (
        MIGRATION_MARKER_FIELD not in product
        and row.get("previousSeoCategoryVersion") != row.get("newSeoCategoryVersion")
        and product.get("seoCategoryVersion") == row.get("previousSeoCategoryVersion")
        and _snapshot_matches(product, row)
    ):
        return {"safe": True, "alreadyRestored": True, "reason": "already restored by an earlier rollback"}
    marker = product.get(MIGRATION_MARKER_FIELD) or {}
    # Batch ownership and migration marker: the stamp must still carry THIS batch's marker
    # and the exact time this migration wrote it. A later worker re-stamp replaces the marker.
    if marker.get("batchId") != batch_id:
        return {"safe": False, "reason": "migration marker is not owned by this batch"}
    if row.get("writtenAt") is None or marker.get("at") != row.get("writtenAt"):
        return {"safe": False, "reason": "migration marker was rewritten after the migration"}
    expected_stamp = row.get("newSeoCategoryVersion")
    if _version_or_none(product.get("seoCategoryVersion")) != expected_stamp:
        return {"safe": False, "reason": "seoCategoryVersion changed after the migration"}
    if product.get("categoryId") != row.get("categoryId"):
        return {"safe": False, "reason": "product category reference changed after the migration"}
    category = await db.categories.find_one({"_id": row.get("categoryId")}, {"seoVersion": 1})
    if category is None or _version_or_none(category.get("seoVersion")) != expected_stamp:
        return {"safe": False, "reason": "current category version differs from the migration stamp"}
    if product.get("seoValidationStatus") != SEO_APPROVED:
        return {"safe": False, "reason": "SEO approval changed after the migration"}
    if row.get("writtenFingerprint") is None or product.get("seoSourceFingerprint") != row.get("writtenFingerprint"):
        return {"safe": False, "reason": "source fingerprint changed after the migration"}
    if product.get("seoVersion") != row.get("writtenSeoVersion") or \
            product.get("seoContentVersion") != row.get("writtenContentVersion"):
        return {"safe": False, "reason": "SEO content was regenerated after the migration"}
    if product.get("seoValidatedAt") != row.get("writtenValidatedAt"):
        return {"safe": False, "reason": "SEO was revalidated or reapproved after the migration"}
    guard = {
        "_id": row["productId"],
        "seoCategoryVersion": expected_stamp,
        f"{MIGRATION_MARKER_FIELD}.batchId": batch_id,
        f"{MIGRATION_MARKER_FIELD}.at": row["writtenAt"],
        "categoryId": row.get("categoryId"),
        "seoValidationStatus": SEO_APPROVED,
        "seoValidatedAt": row.get("writtenValidatedAt"),
        "seoSourceFingerprint": row["writtenFingerprint"],
        "seoVersion": row["writtenSeoVersion"],
        "seoContentVersion": row["writtenContentVersion"],
    }
    return {"safe": True, "reason": "unchanged since migration", "guard": guard}


async def rollback_batch(db, batch_id: ObjectId) -> Dict[str, Any]:
    """Restore the stamps this batch changed, and only those.

    Fail closed. Each APPLIED row is reverted only when its product is still
    provably in the state this migration recorded (see _classify_rollback). The
    revert is one conditional update whose filter repeats those facts, so a change
    that lands between the check and the write blocks it too. Every skipped product
    is reported with a reason; nothing is overwritten.
    """
    reverted = 0
    reconciled = 0
    skipped: List[Dict[str, Any]] = []
    failed = 0
    async for row in db[LEDGER_COLLECTION].find({"batchId": batch_id, "status": "APPLIED"}):
        try:
            verdict = await _classify_rollback(db, row, batch_id)
        except Exception:  # fail closed: an unexpected error never reverts
            failed += 1
            continue
        if verdict.get("alreadyRestored"):
            if await _set_ledger_status(db, row["_id"], "APPLIED", {
                    "status": "ROLLED_BACK", "rollbackOutcome": "reconciled_already_restored",
                    "rolledBackAt": _utcnow()}):
                reconciled += 1
            continue
        if not verdict["safe"]:
            skipped.append({"productId": str(row.get("productId")), "reason": verdict["reason"]})
            continue
        update: Dict[str, Any] = {"$unset": {MIGRATION_MARKER_FIELD: ""}}
        if row.get("previousSeoCategoryVersion") is None:
            update["$unset"]["seoCategoryVersion"] = ""
        else:
            update["$set"] = {"seoCategoryVersion": row["previousSeoCategoryVersion"]}
        result = await db.products.update_one(verdict["guard"], update)
        if result.matched_count == 1:
            reverted += 1
            await _set_ledger_status(db, row["_id"], "APPLIED", {"status": "ROLLED_BACK", "rollbackOutcome": "reverted", "rolledBackAt": _utcnow()})
        else:
            skipped.append({"productId": str(row.get("productId")), "reason": "changed during rollback"})
    return {"reverted": reverted, "reconciledAlreadyRestored": reconciled, "skipped": len(skipped),
            "skippedDetails": skipped, "failed": failed}


async def plan_rollback_batch(db, batch_id: ObjectId) -> Dict[str, Any]:
    """Read-only rollback plan for one batch. Performs ZERO writes.

    Returns the same decisions rollback_batch would make, without reverting.
    Used by the operator CLI for its dry-run default.
    """
    would_revert = 0
    already_restored = 0
    skipped: List[Dict[str, Any]] = []
    failed = 0
    async for row in db[LEDGER_COLLECTION].find({"batchId": batch_id, "status": "APPLIED"}):
        try:
            verdict = await _classify_rollback(db, row, batch_id)
        except Exception:
            failed += 1
            continue
        if verdict.get("alreadyRestored"):
            already_restored += 1
        elif verdict["safe"]:
            would_revert += 1
        else:
            skipped.append({"productId": str(row.get("productId")), "reason": verdict["reason"]})
    return {"wouldRevert": would_revert, "wouldReconcileAlreadyRestored": already_restored,
            "skipped": len(skipped), "skippedDetails": skipped, "failed": failed}
