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


# Reason codes, in the order the publication policy evaluates them. Each product is
# counted under its FIRST failing gate, so the reason counts sum to the total.
REASON_PRODUCT_DELETED_OR_INACTIVE = "productDeletedOrInactive"
REASON_SEO_NOT_APPROVED = "seoNotApproved"
REASON_NO_ACTIVE_LISTING = "noActiveListing"
REASON_SELLER_MISSING = "sellerMissing"
REASON_GST_NOT_VERIFIED = "gstNotVerified"
REASON_SELLER_STATUS_NOT_PUBLISHABLE = "sellerStatusNotPublishable"
REASON_SELLER_BLOCKED = "sellerBlocked"
REASON_PUBLISHABLE = "publishable"


async def publication_ineligibility_reasons(db, page_size: int = 500) -> Dict[str, int]:
    """Count products by first failing publication gate. READ-ONLY.

    Reuses the central predicates in ``publication_eligibility`` so the reasons cannot
    drift from the policy. Only ``find`` is used; nothing is written. Category-version
    is excluded here (it is reported separately by the category gate).
    """
    from services import publication_eligibility as pe

    counts: Dict[str, int] = {
        REASON_PRODUCT_DELETED_OR_INACTIVE: 0,
        REASON_SEO_NOT_APPROVED: 0,
        REASON_NO_ACTIVE_LISTING: 0,
        REASON_SELLER_MISSING: 0,
        REASON_GST_NOT_VERIFIED: 0,
        REASON_SELLER_STATUS_NOT_PUBLISHABLE: 0,
        REASON_SELLER_BLOCKED: 0,
        REASON_PUBLISHABLE: 0,
    }

    # Bounded keyset pagination over products. Each page loads only its own listings and
    # the sellers those listings name, so memory is O(page), not O(catalogue).
    last_id = None
    while True:
        query: Dict[str, Any] = {} if last_id is None else {"_id": {"$gt": last_id}}
        page = await db.products.find(
            query, {"isActive": 1, "isDeleted": 1, "deletedAt": 1, "seoValidationStatus": 1}
        ).sort("_id", 1).limit(page_size).to_list(page_size)
        if not page:
            break
        last_id = page[-1]["_id"]

        listings_by_product: Dict[Any, list] = {}
        seller_ids = set()
        async for listing in db.sellerListings.find(
            {"productId": {"$in": [p["_id"] for p in page]}},
            {"productId": 1, "sellerId": 1, "status": 1, "isActive": 1},
        ):
            listings_by_product.setdefault(listing["productId"], []).append(listing)
            if listing.get("sellerId") is not None:
                seller_ids.add(listing["sellerId"])

        sellers_by_id: Dict[Any, Dict[str, Any]] = {}
        if seller_ids:
            async for seller in db.users.find(
                {"_id": {"$in": list(seller_ids)}},
                {"gst": 1, "sellerStatus": 1, "status": 1, "isBanned": 1, "isSuspended": 1},
            ):
                sellers_by_id[seller["_id"]] = seller

        for product in page:
            counts[_classify_product_reason(product, listings_by_product.get(product["_id"], []),
                                            sellers_by_id, pe)] += 1

    return counts


# Deterministic precedence among a product's failing active listings. The lowest rank wins
# when no listing is publishable. Publishable always wins over every failure.
_FAILURE_PRECEDENCE = (
    REASON_SELLER_MISSING,
    REASON_GST_NOT_VERIFIED,
    REASON_SELLER_BLOCKED,
    REASON_SELLER_STATUS_NOT_PUBLISHABLE,
)


def _classify_product_reason(product, listings, sellers_by_id, pe) -> str:
    if product.get("isActive") is False or product.get("isDeleted") is True or product.get("deletedAt") is not None:
        return REASON_PRODUCT_DELETED_OR_INACTIVE
    if product.get("seoValidationStatus") != pe.SEO_APPROVED:
        return REASON_SEO_NOT_APPROVED
    active = [l for l in listings if l.get("status") == "active" and l.get("isActive") is True]
    if not active:
        return REASON_NO_ACTIVE_LISTING
    failures = set()
    for listing in active:
        seller = sellers_by_id.get(listing.get("sellerId"))
        if pe.seller_is_publishable(seller):
            return REASON_PUBLISHABLE
        if seller is None:
            failures.add(REASON_SELLER_MISSING)
        elif not pe.seller_gst_is_verified(seller):
            failures.add(REASON_GST_NOT_VERIFIED)
        elif seller.get("status") in pe.BLOCKED_SELLER_STATUSES or seller.get("isBanned") is True or seller.get("isSuspended") is True:
            failures.add(REASON_SELLER_BLOCKED)
        else:
            failures.add(REASON_SELLER_STATUS_NOT_PUBLISHABLE)
    # Order-independent: the same listings always yield the same reason.
    return next(r for r in _FAILURE_PRECEDENCE if r in failures)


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
    for row in rows:
        if enqueued >= max_enqueue:
            capped = True
            break
        await queue.enqueue(q.ENTITY_PRODUCT, str(row["_id"]), "existing_product_backfill")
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
        "enqueued": enqueued,
        "nextAfterId": str(next_after) if next_after else None,
        "done": next_after is None,
    }
    logger.info("SEO backfill batch %s", report)
    return report
