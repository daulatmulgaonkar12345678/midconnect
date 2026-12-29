"""
Existing-product SEO backfill (Priority 4). Dry-run first, then controlled batches.

- dry_run_report(db): READ-ONLY. Counts every product and classifies it. Writes nothing.
- execute_batch(db, ...): enqueues ONE bounded batch of products for the SEO worker,
  resuming from a durable cursor. Never writes SEO text, never publishes: the worker
  generates and validates, and publication still requires APPROVED + an eligible listing.
- Manual SEO (seoManuallyEdited) is preserved by the worker's own conditional write.

Production execution is NOT authorized by this module; it only runs when called.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from bson import ObjectId

from services import publication_decision as pd
from services import seo_refresh_queue as q
from services.publication_eligibility import publicly_listed_product_ids

logger = logging.getLogger("seo_backfill")

CURSOR_COLLECTION = "seo_backfill_state"
CURSOR_KEY = "existing_product_backfill"


async def dry_run_report(db) -> Dict[str, Any]:
    """Read-only classification of every product. Returns counts; performs no writes."""
    products_col = db.products
    total = await products_col.count_documents({})
    missing_status = await products_col.count_documents(
        {"seoValidationStatus": {"$exists": False}}
    ) + await products_col.count_documents({"seoValidationStatus": None})
    approved = await products_col.count_documents({"seoValidationStatus": "APPROVED"})
    pending = await products_col.count_documents({"seoValidationStatus": "PENDING"})
    rejected = await products_col.count_documents({"seoValidationStatus": "REJECTED"})
    unknown = total - missing_status - approved - pending - rejected

    missing_content = await products_col.count_documents({
        "$or": [{"seoContent": None}, {"seoContent": ""}, {"seoContent": {"$exists": False}}]
    })
    outdated = await products_col.count_documents({"$expr": {"$gt": ["$updatedAt", "$seoFreshAt"]}})

    listed_ids = await publicly_listed_product_ids(db, category_version_check=False)
    with_publishable_listing = len(listed_ids)
    without_publishable_listing = total - with_publishable_listing

    # Products whose only listings belong to unverified/suspended/banned sellers or are inactive.
    any_listing_ids = await db.sellerListings.distinct("productId", {"productId": {"$ne": None}})
    ineligible_only = len(set(any_listing_ids) - set(listed_ids))

    queue_volume = await db.seo_refresh_jobs.count_documents({"status": {"$in": list(q.OPEN_STATUSES)}})
    # APPROXIMATION, not a queue prediction: products not yet APPROVED. Real enqueue work is
    # decided per product by the refresh pipeline and may differ.
    approximate_refresh_candidates = total - approved

    reasons = await publication_ineligibility_reasons(db)

    return {
        "mode": "dry-run",
        "totalProducts": total,
        "validationStatus": {
            "APPROVED": approved, "PENDING": pending, "REJECTED": rejected,
            "missingOrUnknown": missing_status + unknown,
        },
        "missingSeoContent": missing_content,
        "outdatedSeoContent": outdated,
        "withPublishableListing": with_publishable_listing,
        "withoutPublishableListing": without_publishable_listing,
        "productsOnlyIneligibleListings": ineligible_only,
        "publicationIneligibilityReasons": reasons,
        "openQueueJobsNow": queue_volume,
        "approximateRefreshCandidates": approximate_refresh_candidates,
        "writes": 0,
    }


# Reason codes come from the single decision module (services.publication_decision),
# so a code means exactly the same thing here and in the admin publication-health
# endpoint. Each product is counted under its FIRST failing gate, so the reason
# counts sum to the total.
REASON_PRODUCT_DELETED_OR_INACTIVE = pd.REASON_PRODUCT_DELETED_OR_INACTIVE
REASON_SEO_NOT_APPROVED = pd.REASON_SEO_NOT_APPROVED
REASON_SEO_APPROVAL_UNBOUND = pd.REASON_SEO_APPROVAL_UNBOUND
REASON_SEO_APPROVAL_OUTDATED = pd.REASON_SEO_APPROVAL_OUTDATED
REASON_NO_ACTIVE_LISTING = pd.REASON_NO_ACTIVE_LISTING
REASON_SELLER_MISSING = pd.REASON_SELLER_MISSING
REASON_GST_NOT_VERIFIED = pd.REASON_GST_NOT_VERIFIED
REASON_SELLER_STATUS_NOT_PUBLISHABLE = pd.REASON_SELLER_STATUS_NOT_PUBLISHABLE
REASON_SELLER_BLOCKED = pd.REASON_SELLER_BLOCKED
REASON_PUBLISHABLE = pd.REASON_PUBLISHABLE

# Codes this histogram reports. Derived from the decision module so a new reason
# is counted (not crashed on) without a second list to maintain. The category
# gate is excluded here and reported separately by the category gate.
HISTOGRAM_REASONS = tuple(
    r for r in pd.EXCLUSION_REASONS if r != pd.REASON_CATEGORY_VERSION_STALE
)


async def publication_ineligibility_reasons(db, page_size: int = 500) -> Dict[str, int]:
    """Count products by first failing publication gate. READ-ONLY.

    Walks ``publication_decision.iter_decisions``: the product projection, the
    listings and the sellers all come from the canonical loader, so this count
    cannot disagree with the gate about the inputs. (It used to keep its own
    projection, which after the approval-binding gate was added omitted the
    binding fields and counted every APPROVED product as unbound.)

    Category-version is excluded here (reported separately by the category gate).
    """
    counts: Dict[str, int] = {reason: 0 for reason in HISTOGRAM_REASONS}
    counts[REASON_PUBLISHABLE] = 0

    async for decisions in pd.iter_decisions(
        db, page_size=page_size, include_category_version=False
    ):
        for decision in decisions.values():
            counts[decision.primary_reason] += 1

    return counts


# Deterministic precedence among a product's failing active listings lives in
# services.publication_decision (``EXCLUSION_REASONS``), together with the
# reason codes, so the histogram and every other reader share one ordering.
# ``Decision.primary_reason`` is that ordering; this module keeps no copy of the
# classification any more.


async def _load_cursor(db) -> Optional[ObjectId]:
    doc = await db[CURSOR_COLLECTION].find_one({"_id": CURSOR_KEY})
    return doc.get("afterId") if doc else None


async def _save_cursor(db, after_id: Optional[ObjectId]) -> None:
    await db[CURSOR_COLLECTION].update_one(
        {"_id": CURSOR_KEY}, {"$set": {"afterId": after_id}}, upsert=True
    )


async def execute_batch(db, *, batch_size: int = 200, max_enqueue: int = 200) -> Dict[str, Any]:
    """Enqueue one bounded, resumable batch of ALL products (no publication change here).

    Pages by _id so no product is skipped. The queue dedupes, so a re-run is safe.
    Does not write SEO text or approval: the worker validates, and publication
    still requires APPROVED plus an eligible listing.
    """
    if batch_size < 1 or batch_size > 1000:
        raise ValueError("batch_size must be 1..1000")
    if max_enqueue < 1:
        raise ValueError("max_enqueue must be >= 1")

    after_id = await _load_cursor(db)
    query: Dict[str, Any] = {}
    if after_id is not None:
        query["_id"] = {"$gt": after_id}
    rows = await db.products.find(query, {"_id": 1}).sort("_id", 1).limit(batch_size).to_list(batch_size)

    queue = q.SEORefreshQueue(db)
    enqueued = 0
    last_handled = None
    capped = False
    queue_unavailable = False
    for row in rows:
        if enqueued >= max_enqueue:
            capped = True
            break
        outcome = await queue.enqueue(q.ENTITY_PRODUCT, str(row["_id"]), "existing_product_backfill")
        # Deferred = queue unavailable. Stop BEFORE this row so the backfill cursor
        # cannot advance past a product that was never enqueued.
        if isinstance(outcome, dict) and outcome.get("deferred"):
            capped = True
            queue_unavailable = True
            break
        enqueued += 1
        last_handled = row["_id"]

    if capped:
        next_after = last_handled
    else:
        next_after = rows[-1]["_id"] if len(rows) == batch_size else None
    await _save_cursor(db, next_after)
    report = {
        "mode": "execute-batch",
        "resumedFrom": str(after_id) if after_id else None,
        "queueUnavailable": queue_unavailable,
        "enqueued": enqueued,
        "nextAfterId": str(next_after) if next_after else None,
        "done": next_after is None,
    }
    logger.info("SEO backfill batch %s", report)
    return report
