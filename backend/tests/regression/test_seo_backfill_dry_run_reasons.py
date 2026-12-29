"""
Backfill dry-run — per-reason publication ineligibility counts, strictly read-only.

Runs ``dry_run_report`` against the disposable MongoDB. Asserts:
- every product is counted under exactly one reason (counts sum to the total);
- the reasons follow the publication policy (first failing gate);
- no product, listing, queue job or state document is modified or created;
- execute_batch / mutating paths are never invoked by the dry run.

Skips when PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME are unset.
"""
import asyncio
import os
import sys
import uuid

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402
from services import seo_backfill as bf  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

GOOD_GST = {
    "number": "27ABCDE1234F1Z5",
    "verified": True,
    "status": "verified",
}

# The public seller-visibility conditions that do not vary between these fixtures
# (services/publication_eligibility.seller_visibility_gates).
GOOD_SELLER_FIELDS = {
    "roles": ["seller"],
    "status": "active",
    "accountStatus": "active",
    "isActive": True,
    "deletedAt": None,
    "isBanned": False,
    "isSuspended": False,
}


def _seed_and_report(build, *, forbid_mutation=True):
    """Seed an isolated DB via build(db), run dry_run_report, return (report, snapshot_before, snapshot_after)."""
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)

    async def snapshot(db):
        out = {}
        for name in ("products", "sellerListings", "users", "seo_refresh_jobs", "seo_backfill_state"):
            out[name] = [d async for d in db[name].find({})]
        return out

    async def run():
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso]
        try:
            await build(db)
            before = await snapshot(db)
            report = await bf.dry_run_report(db)
            after = await snapshot(db)
            return report, before, after
        finally:
            await client.drop_database(iso)
            client.close()

    return asyncio.run(run())


def _product(**kw):
    base = {"_id": ObjectId(), "name": f"p-{uuid.uuid4().hex[:6]}", "isActive": True,
            "seoValidationStatus": "APPROVED"}
    base.update(kw)
    return base


async def _insert(db, products=(), sellers=(), listings=()):
    if products:
        await db.products.insert_many(list(products))
    if sellers:
        await db.users.insert_many(list(sellers))
    if listings:
        await db.sellerListings.insert_many(list(listings))


def _listing(product, seller, **kw):
    base = {"_id": ObjectId(), "productId": product["_id"], "sellerId": seller["_id"],
            "status": "active", "isActive": True}
    base.update(kw)
    return base


def test_reasons_sum_to_total_and_are_per_product():
    good_seller = {**GOOD_SELLER_FIELDS, "_id": ObjectId(), "sellerStatus": "active", "gst": GOOD_GST}
    p_ok = _product()
    p_unapproved = _product(seoValidationStatus="PENDING")
    p_inactive = _product(isActive=False)
    p_nolisting = _product()
    p_no_gst = _product()
    p_no_gst_seller = {**GOOD_SELLER_FIELDS, "_id": ObjectId(), "sellerStatus": "active",
                      "gst": {"verified": False, "status": "pending"}}
    p_blocked = _product()
    # Blocked by the governance boolean rather than by status="suspended": the
    # sellerStatus gate precedes the blocked gate in EXCLUSION_REASONS, so a
    # suspended status would be counted as sellerNotActive, not sellerBlocked.
    blocked_seller = {**GOOD_SELLER_FIELDS, "_id": ObjectId(), "sellerStatus": "active",
                      "gst": GOOD_GST, "isSuspended": True}
    p_pending_status = _product()
    pending_seller = {**GOOD_SELLER_FIELDS, "_id": ObjectId(), "sellerStatus": "pending", "gst": GOOD_GST}

    async def build(db):
        await _insert(
            db,
            products=[p_ok, p_unapproved, p_inactive, p_nolisting, p_no_gst, p_blocked, p_pending_status],
            sellers=[good_seller, p_no_gst_seller, blocked_seller, pending_seller],
            listings=[
                _listing(p_ok, good_seller),
                _listing(p_no_gst, p_no_gst_seller),
                _listing(p_blocked, blocked_seller),
                _listing(p_pending_status, pending_seller),
            ],
        )

    report, _, _ = _seed_and_report(build)
    reasons = report["publicationIneligibilityReasons"]
    assert sum(reasons.values()) == report["totalProducts"] == 7
    # Two products are public: p_ok, and p_pending_status (sellerStatus is not a
    # visibility condition). p_unapproved has no listing, so its first failing
    # gate is noActiveListing, not seoNotApproved.
    assert reasons["publishable"] == 2
    assert reasons["noActiveListing"] == 3
    assert reasons["gstNotVerified"] == 1
    assert reasons["sellerBlocked"] == 1

    # Retired codes are never produced (services.publication_decision._RETIRED_REASONS).
    assert "seoNotApproved" not in reasons
    assert "productDeletedOrInactive" not in reasons
    assert "sellerStatusNotPublishable" not in reasons


def test_missing_seller_is_counted_as_seller_missing():
    p = _product()
    orphan_seller_id = ObjectId()  # listing points at a seller document that does not exist

    async def build(db):
        await _insert(db, products=[p], listings=[{
            "_id": ObjectId(), "productId": p["_id"], "sellerId": orphan_seller_id,
            "status": "active", "isActive": True}])

    report, _, _ = _seed_and_report(build)
    assert report["publicationIneligibilityReasons"]["sellerMissing"] == 1


def test_dry_run_is_strictly_read_only():
    seller = {"_id": ObjectId(), "sellerStatus": "active", "gst": GOOD_GST}
    p = _product(seoValidationStatus="PENDING")

    async def build(db):
        await _insert(db, products=[p], sellers=[seller], listings=[_listing(p, seller)])

    report, before, after = _seed_and_report(build)
    assert report["writes"] == 0
    assert before == after, "dry run must not modify or create any document"


def test_dry_run_never_invokes_mutating_paths(monkeypatch):
    calls = []

    async def boom(*a, **k):
        calls.append(1)
        raise AssertionError("mutating path invoked by dry run")

    monkeypatch.setattr(bf, "execute_batch", boom)
    seller = {"_id": ObjectId(), "sellerStatus": "active", "gst": GOOD_GST}
    p = _product()

    async def build(db):
        await _insert(db, products=[p], sellers=[seller], listings=[_listing(p, seller)])

    _seed_and_report(build)
    assert calls == []
