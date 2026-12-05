"""
Legacy bulk SEO refresh — QUEUE-ONLY (v4).
===========================================

This script no longer writes product SEO fields. Earlier versions wrote
seoTitle / seoDescription / seoContent / slug / seoVersion straight into
``products``, bypassing the SEO validator, the approval state and the
publication gate. That path is retired.

What it does now:
- Classifies active products that need regeneration (same reasons as before).
- Enqueues each one on the existing SEO refresh queue (``seo_refresh_jobs``).
  The SEO refresh worker regenerates, validates and sets the approval state.
- ``--dry-run`` only classifies and reports counts. It never writes.

Connection safety:
- ``MONGO_URL`` and ``DB_NAME`` must both be set explicitly. There is no default.
- The target must be a loopback host. Any other host is refused, so this script
  cannot reach a production or Atlas cluster by accident.

Usage (explicit environment is mandatory):
    MONGO_URL=mongodb://127.0.0.1:27117/ DB_NAME=midconnect_phase1_test \
        python scripts/update_seo_for_all_products.py --dry-run
    MONGO_URL=... DB_NAME=... python scripts/update_seo_for_all_products.py [--force]
"""

import asyncio
import logging
import os
import sys
from urllib.parse import urlparse

# Add parent directory to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from services.seo_service import SEO_VERSION  # noqa: E402
from services import seo_refresh_queue as q  # noqa: E402

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(message)s')
logger = logging.getLogger("seo_bulk_update")

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
EVENT_TYPE = "bulk_seo_regenerated"


class UnsafeConfiguration(RuntimeError):
    pass


def require_safe_target(mongo_url: str | None, db_name: str | None) -> tuple[str, str]:
    """Fail closed unless both settings are explicit and the host is loopback."""
    if not mongo_url:
        raise UnsafeConfiguration("MONGO_URL is not set; refusing to fall back to a default")
    if not db_name:
        raise UnsafeConfiguration("DB_NAME is not set; refusing to fall back to a default")
    host = urlparse(mongo_url).hostname
    if host not in LOOPBACK_HOSTS:
        raise UnsafeConfiguration(
            f"MONGO_URL host {host!r} is not loopback; this legacy tool runs only against local databases"
        )
    return mongo_url, db_name


def needs_regeneration(product: dict, force: bool) -> tuple[bool, str]:
    """Return (needs_update, reason). Unchanged classification from v3."""
    if force:
        return True, "force flag"

    # Respect manual edits
    if product.get("seoManuallyEdited"):
        return False, "manually edited"

    current_version = product.get("seoVersion", 0) or 0
    if current_version < SEO_VERSION:
        return True, f"seoVersion {current_version} < {SEO_VERSION}"

    seo_title = product.get("seoTitle") or ""
    seo_desc = product.get("seoDescription") or ""
    seo_content = product.get("seoContent") or ""
    slug = product.get("slug") or ""

    if not seo_title or len(seo_title) < 30:
        return True, "weak title"
    if not seo_desc or len(seo_desc) < 120:
        return True, "weak description"
    if not seo_content:
        return True, "missing content"

    word_count = len(seo_content.split())
    if word_count < 400:
        return True, f"content only {word_count} words"

    if "frequently asked" not in seo_content.lower() and "faq" not in seo_content.lower():
        return True, "missing FAQ"

    if not slug:
        return True, "missing slug"

    return False, "fresh"


async def bulk_enqueue_seo(db, *, force: bool = False, dry_run: bool = False) -> dict:
    """Classify products and (unless dry_run) enqueue refresh jobs. Never writes products."""
    products = await db.products.find({"isActive": {"$ne": False}}).to_list(length=20000)
    logger.info("Found %d active products. Target SEO_VERSION=%s", len(products), SEO_VERSION)

    queue = q.SEORefreshQueue(db)
    enqueued = 0
    skipped = 0
    reason_counts: dict = {}

    for product in products:
        needs, reason = needs_regeneration(product, force)
        reason_counts[reason] = reason_counts.get(reason, 0) + 1
        if not needs:
            skipped += 1
            continue
        if not dry_run:
            await queue.enqueue(q.ENTITY_PRODUCT, str(product["_id"]), EVENT_TYPE)
        enqueued += 1

    summary = {
        "mode": "dry-run" if dry_run else "enqueue",
        "active": len(products),
        "wouldEnqueue" if dry_run else "enqueued": enqueued,
        "skipped": skipped,
        "reasons": reason_counts,
    }
    logger.info("Summary: %s", summary)
    return summary


async def main(force: bool, dry_run: bool) -> int:
    mongo_url, db_name = require_safe_target(os.environ.get("MONGO_URL"), os.environ.get("DB_NAME"))
    client = AsyncIOMotorClient(mongo_url)
    try:
        await bulk_enqueue_seo(client[db_name], force=force, dry_run=dry_run)
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    force = "--force" in sys.argv
    dry_run = "--dry-run" in sys.argv
    try:
        sys.exit(asyncio.run(main(force=force, dry_run=dry_run)))
    except UnsafeConfiguration as exc:
        logger.error("Refused: %s", exc)
        sys.exit(2)
