"""
Migration/backfill safety remediation regression tests.

Pure tests run without a database. DB tests use only the isolated disposable MongoDB
(PHASE1_TEST_MONGO_URL, 127.0.0.1:27117) and the guarded midconnect_phase1_test names.
"""
import asyncio
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")
needs_db = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


# ---------- pure: zero-update rejection -------------------------------------------------

def test_service_rejects_zero_max_updates_before_any_database_access():
    from services import seo_category_version_migration as mig

    # db=None proves the guard fires before any database access.
    with pytest.raises(ValueError, match="max_updates must be >= 1"):
        asyncio.run(mig.execute_restamp_batch(None, max_updates=0))


def test_cli_rejects_zero_max_updates_with_usage_error():
    script = os.path.join(_BACKEND, "scripts", "migrate_category_versions.py")
    env = {k: v for k, v in os.environ.items() if k not in ("MONGO_URL", "DB_NAME")}
    proc = subprocess.run(
        [sys.executable, script, "--execute", "--max-updates", "0"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert proc.returncode == 2
    assert "must be >= 1" in (proc.stderr + proc.stdout)


# ---------- DB: deterministic reasons and bounded pagination ----------------------------

async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
    db = client[iso_name]
    try:
        return await fn(db)
    finally:
        try:
            await client.drop_database(iso_name)
        finally:
            client.close()


async def _seed_two_failing_listings(db, order):
    """One approved product with two active listings: a missing seller and an unverified seller."""
    now = datetime.now(timezone.utc)
    pid = ObjectId()
    unverified = ObjectId()
    missing = ObjectId()  # never inserted into users
    await db.products.insert_one({"_id": pid, "name": "X", "isActive": True,
                                  "seoValidationStatus": "APPROVED", "updatedAt": now})
    await db.users.insert_one({"_id": unverified, "gst": {"status": "pending", "verified": False}})
    listings = {
        "missing": {"productId": pid, "sellerId": missing, "status": "active", "isActive": True},
        "unverified": {"productId": pid, "sellerId": unverified, "status": "active", "isActive": True},
    }
    await db.sellerListings.insert_many([listings[k] for k in order])
    return pid


@needs_db
@pytest.mark.parametrize("order", [("missing", "unverified"), ("unverified", "missing")])
def test_multi_listing_reason_is_independent_of_listing_order(order):
    from services import seo_backfill as sb

    async def scenario(db):
        await _seed_two_failing_listings(db, order)
        return await sb.publication_ineligibility_reasons(db)

    counts = asyncio.run(_with_db(scenario))
    # Seller-missing outranks GST-not-verified in the fixed precedence, whatever the order.
    assert counts[sb.REASON_SELLER_MISSING] == 1
    assert counts[sb.REASON_GST_NOT_VERIFIED] == 0
    assert sum(counts.values()) == 1


@needs_db
def test_publishable_listing_wins_over_failing_listings():
    from services import seo_backfill as sb

    async def scenario(db):
        now = datetime.now(timezone.utc)
        pid, good, bad = ObjectId(), ObjectId(), ObjectId()
        await db.products.insert_one({"_id": pid, "name": "Y", "isActive": True,
                                      "seoValidationStatus": "APPROVED", "updatedAt": now})
        await db.users.insert_many([
            {
                "_id": good,
                "roles": ["seller"],
                "gst": {
                    "number": "27AAAAA0000A1Z5",
                    "status": "verified",
                    "verified": True,
                },
                "status": "active",
                "accountStatus": "active",
                "isActive": True,
                "deletedAt": None,
                "sellerStatus": "active",
            },
            {"_id": bad, "gst": {"status": "pending", "verified": False}},
        ])
        await db.sellerListings.insert_many([
            {"productId": pid, "sellerId": bad, "status": "active", "isActive": True},
            {"productId": pid, "sellerId": good, "status": "active", "isActive": True},
        ])
        return await sb.publication_ineligibility_reasons(db)

    counts = asyncio.run(_with_db(scenario))
    assert counts[sb.REASON_PUBLISHABLE] == 1
    assert sum(counts.values()) == 1


@needs_db
def test_reason_counts_are_identical_for_any_page_size():
    from services import seo_backfill as sb

    async def scenario(db):
        for _ in range(7):
            await _seed_two_failing_listings(db, ("missing", "unverified"))
        small = await sb.publication_ineligibility_reasons(db, page_size=1)
        large = await sb.publication_ineligibility_reasons(db, page_size=500)
        return small, large

    small, large = asyncio.run(_with_db(scenario))
    assert small == large
    assert sum(large.values()) == 7


@needs_db
def test_dry_run_enqueue_estimate_is_labelled_as_approximation():
    from services import seo_backfill as sb

    async def scenario(db):
        now = datetime.now(timezone.utc)
        await db.products.insert_many([
            {"name": "a", "isActive": True, "seoValidationStatus": "APPROVED", "updatedAt": now},
            {"name": "b", "isActive": True, "seoValidationStatus": "PENDING", "updatedAt": now},
        ])
        return await sb.dry_run_report(db)

    report = asyncio.run(_with_db(scenario))
    assert "expectedEnqueueVolume" not in report
    assert report["approximateRefreshCandidates"] == 1
