"""
Crash recovery for the category-version migration (disposable MongoDB only).

Covers:
  * strict target validation for migration EXECUTE and ROLLBACK (pure, no DB).
  * PENDING ledger rows: a crash between the product write and the APPLIED
    transition is reconciled from proof, never by guessing. Ambiguous rows stay
    PENDING and block new batches.
  * rollback after a crash that restored the product but did not mark the row
    ROLLED_BACK: the rerun recognises the restored product and reconciles it.

Runs only against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME on an isolated,
suffixed database that is dropped afterwards.
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timezone

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))
sys.path.insert(0, os.path.join(_BACKEND, "scripts"))

import migrate_category_versions as cli  # noqa: E402
from phase1_db_guard import validate_test_target  # noqa: E402
from services import seo_category_version_migration as mig  # noqa: E402
from services.seo_source_fingerprint import compute_seo_source_fingerprint  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

GOOD_URL = "mongodb://127.0.0.1:27117/"
GOOD_DB = "midconnect_phase1_test"

pytestmark_db = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


# ---------------------------------------------------------------- pure target checks

@pytest.mark.parametrize("url,db", [
    ("mongodb://127.0.0.1:27017/", GOOD_DB),                    # production-default port
    ("mongodb://example.com:27117/", GOOD_DB),                  # remote host
    ("mongodb+srv://cluster.mongodb.net/", GOOD_DB),            # SRV scheme
    ("mongodb://127.0.0.1:27117,127.0.0.1:27118/", GOOD_DB),    # multi-host
    ("mongodb://127.0.0.1/", GOOD_DB),                          # no explicit port
    ("mongodb://127.0.0.1:27117/?replicaSet=x", GOOD_DB),       # query string
    ("mongodb://127.0.0.1:27117/other", GOOD_DB),               # path database
    ("mongodb://127.0.0.1:27117/", "midconnect"),               # real database name
    ("mongodb://127.0.0.1:27117/", "b2b_marketplace"),
    ("mongodb://127.0.0.1:27117/", "midconnect_phase1_test_UPPER"),
    ("mongodb://127.0.0.1:27117/", "midconnect_phase1_test_abc"),  # suffix too short
    ("mongodb://127.0.0.1:27117/", "midconnect_phase1_test_abcdefghijklm"),  # suffix too long
    ("mongodb://127.0.0.1:27117/", "midconnect_phase1_testx"),
    ("mongodb://127.0.0.1:27117/", "midconnect_phase1_test/../x"),
    ("not a url", GOOD_DB),
    ("mongodb://127.0.0.1:notaport/", GOOD_DB),
    (None, GOOD_DB),                                             # unset URL: no default
    (GOOD_URL, None),                                            # unset DB: no default
    ("", GOOD_DB),
])
def test_execute_and_rollback_refuse_unsafe_targets(url, db):
    with pytest.raises(cli.UnsafeConfiguration):
        cli.require_safe_target(url, db)
    with pytest.raises(cli.UnsafeConfiguration):
        cli.require_rollback_target(url, db)


def test_execute_and_rollback_accept_the_disposable_target():
    assert cli.require_safe_target(GOOD_URL, GOOD_DB) == (GOOD_URL, GOOD_DB)
    assert cli.require_safe_target(GOOD_URL, "midconnect_phase1_test_ab12") == (GOOD_URL, "midconnect_phase1_test_ab12")
    assert cli.require_rollback_target(GOOD_URL, GOOD_DB) == (GOOD_URL, GOOD_DB)


def test_target_refusal_never_echoes_credentials_or_url():
    secret = "mongodb://svc_user:TOPSECRET@example.com:27017/"
    with pytest.raises(cli.UnsafeConfiguration) as exc:
        cli.require_safe_target(secret, GOOD_DB)
    text = str(exc.value)
    assert "TOPSECRET" not in text and "svc_user" not in text and "example.com" not in text


def test_main_refuses_execute_on_unsafe_target_before_any_client(monkeypatch):
    """Execute must reject a bad target before AsyncIOMotorClient is constructed."""
    constructed = []
    monkeypatch.setattr(cli, "AsyncIOMotorClient", lambda *a, **k: constructed.append(a) or None)
    monkeypatch.setenv("MONGO_URL", "mongodb+srv://cluster.mongodb.net/")
    monkeypatch.setenv("DB_NAME", GOOD_DB)
    assert cli.main([]) == 2
    assert constructed == []


# ---------------------------------------------------------------- database helpers

def _run(fn):
    return asyncio.run(_with_db(fn))


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = (DB_NAME or GOOD_DB) + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
    try:
        return await fn(client[iso])
    finally:
        try:
            await client.drop_database(iso)
        finally:
            client.close()


async def _seed(db, *, cat_version=3, stamp=None):
    cat_id = ObjectId()
    await db.categories.insert_one({"_id": cat_id, "name": "Pumps", "seoVersion": cat_version})
    pid = ObjectId()
    validated_at = datetime(2026, 6, 1, tzinfo=timezone.utc)
    product = {
        "_id": pid, "name": f"Pump {uuid.uuid4().hex[:6]}", "description": "A pump.",
        "specifications": {"power": "1hp"}, "manufacturer": "Acme", "productType": "pump",
        "attributes": {}, "categoryId": cat_id, "isActive": True, "isDeleted": False,
        "deletedAt": None, "slug": f"pump-{uuid.uuid4().hex[:6]}",
        "seoValidationStatus": "APPROVED", "seoVersion": 8, "seoContentVersion": "cv1",
        "seoTitle": "T", "seoDescription": "D", "seoContent": "C",
        "seoValidatedAt": validated_at, "seoFreshAt": validated_at, "updatedAt": validated_at,
    }
    product["seoSourceFingerprint"] = compute_seo_source_fingerprint(product, "Pumps", cat_id)
    if stamp is not None:
        product["seoCategoryVersion"] = stamp
    await db.products.insert_one(product)
    return cat_id, pid


async def _product(db, pid):
    return await db.products.find_one({"_id": pid})


async def _ledger(db, pid):
    return await db[mig.LEDGER_COLLECTION].find_one({"productId": pid})


async def _simulate_crash_after_product_write(db, pid):
    """Reproduce the crash window: the product write committed, the ledger stayed PENDING.

    Performs exactly the restamp of ``_restamp_one`` but skips the final APPLIED transition.
    """
    product = await _product(db, pid)
    cat = await db.categories.find_one({"_id": product["categoryId"]})
    batch = ObjectId()
    now = datetime(2026, 6, 2, 10, 0, 0, 123000, tzinfo=timezone.utc)
    await db[mig.LEDGER_COLLECTION].insert_one({
        "batchId": batch, "productId": pid, "categoryId": product["categoryId"],
        "previousSeoCategoryVersion": product.get("seoCategoryVersion"),
        "newSeoCategoryVersion": cat["seoVersion"], "status": "PENDING", "createdAt": now,
        "writtenAt": now, "writtenFingerprint": product["seoSourceFingerprint"],
        "writtenSeoVersion": product["seoVersion"], "writtenContentVersion": product["seoContentVersion"],
        "writtenValidatedAt": product["seoValidatedAt"],
    })
    await db.products.update_one(
        {"_id": pid},
        {"$set": {"seoCategoryVersion": cat["seoVersion"], mig.MIGRATION_MARKER_FIELD: {"batchId": batch, "at": now}}})
    return batch


# ---------------------------------------------------------------- PENDING recovery

@pytestmark_db
def test_pending_row_with_applied_product_is_reconciled_to_applied():
    async def scenario(db):
        _, pid = await _seed(db, stamp=None)
        batch = await _simulate_crash_after_product_write(db, pid)
        plan = await mig.plan_reconcile_pending_rows(db)
        assert plan["counts"]["APPLIED"] == 1 and plan["writes"] == 0
        assert (await _ledger(db, pid))["status"] == "PENDING"

        report = await mig.reconcile_pending_rows(db)
        assert report["counts"]["APPLIED"] == 1
        row = await _ledger(db, pid)
        assert row["status"] == "APPLIED" and row["recoveryOutcome"] == "reconciled_applied"
        # Reconciled rows can be rolled back like any other applied row.
        rolled = await mig.rollback_batch(db, batch)
        assert rolled["reverted"] == 1
    _run(scenario)


@pytestmark_db
def test_pending_row_with_untouched_product_is_abandoned_not_rolled_back():
    async def scenario(db):
        _, pid = await _seed(db, stamp=None)
        batch = ObjectId()
        product = await _product(db, pid)
        now = datetime(2026, 6, 2, 10, 0, 0, 123000, tzinfo=timezone.utc)
        await db[mig.LEDGER_COLLECTION].insert_one({
            "batchId": batch, "productId": pid, "categoryId": product["categoryId"],
            "previousSeoCategoryVersion": None, "newSeoCategoryVersion": 3, "status": "PENDING",
            "createdAt": now, "writtenAt": now, "writtenFingerprint": product["seoSourceFingerprint"],
            "writtenSeoVersion": 8, "writtenContentVersion": "cv1", "writtenValidatedAt": product["seoValidatedAt"],
        })
        report = await mig.reconcile_pending_rows(db)
        assert report["counts"]["NOT_APPLIED"] == 1
        row = await _ledger(db, pid)
        assert row["status"] == "ABANDONED_NOT_APPLIED"
        assert "seoCategoryVersion" not in await _product(db, pid)
    _run(scenario)


@pytestmark_db
def test_ambiguous_pending_row_fails_closed_and_blocks_new_batches():
    async def scenario(db):
        _, pid = await _seed(db, stamp=None)
        await _simulate_crash_after_product_write(db, pid)
        # Someone regenerated the SEO after the crash: the snapshot no longer matches.
        await db.products.update_one({"_id": pid}, {"$set": {"seoVersion": 9}})
        before = await _product(db, pid)
        report = await mig.reconcile_pending_rows(db)
        assert report["counts"]["NEEDS_REVIEW"] == 1
        row = await _ledger(db, pid)
        assert row["status"] == "PENDING" and row["recoveryOutcome"] == "needs_review"
        assert await _product(db, pid) == before  # never overwritten
        # A PENDING row blocks a new batch until an operator resolves it.
        with pytest.raises(mig.PendingLedgerError):
            await mig.execute_restamp_batch(db)
        # Re-running reconcile is idempotent: still NEEDS_REVIEW, nothing else changes.
        again = await mig.reconcile_pending_rows(db)
        assert again["counts"]["NEEDS_REVIEW"] == 1
        assert (await _ledger(db, pid))["status"] == "PENDING"
    _run(scenario)


@pytestmark_db
def test_reconcile_is_idempotent_on_repeat():
    async def scenario(db):
        _, pid = await _seed(db, stamp=None)
        await _simulate_crash_after_product_write(db, pid)
        first = await mig.reconcile_pending_rows(db)
        second = await mig.reconcile_pending_rows(db)
        assert first["counts"]["APPLIED"] == 1
        assert second["counts"]["APPLIED"] == 0 and second["items"] == []
        assert (await _ledger(db, pid))["status"] == "APPLIED"
    _run(scenario)


@pytestmark_db
def test_restamp_writes_snapshot_on_pending_row_before_product_write():
    async def scenario(db):
        _, pid = await _seed(db, stamp=None)
        report = await mig.execute_restamp_batch(db)
        assert report["restamped"] == 1
        row = await _ledger(db, pid)
        assert row["status"] == "APPLIED"
        assert row["writtenAt"] is not None and row["writtenFingerprint"] is not None
        assert row["writtenAt"] == (await _product(db, pid))[mig.MIGRATION_MARKER_FIELD]["at"]
    _run(scenario)


# ---------------------------------------------------------------- rollback after crash

@pytestmark_db
def test_rollback_reconciles_product_restored_before_ledger_was_marked():
    async def scenario(db):
        _, pid = await _seed(db, stamp=None)
        report = await mig.execute_restamp_batch(db)
        batch = ObjectId(report["batchId"])
        # Crash: the product revert committed, the ledger row stayed APPLIED.
        await db.products.update_one(
            {"_id": pid},
            {"$unset": {mig.MIGRATION_MARKER_FIELD: "", "seoCategoryVersion": ""}})
        plan = await mig.plan_rollback_batch(db, batch)
        assert plan["wouldReconcileAlreadyRestored"] == 1 and plan["wouldRevert"] == 0
        result = await mig.rollback_batch(db, batch)
        assert result["reconciledAlreadyRestored"] == 1 and result["reverted"] == 0
        assert result["skipped"] == 0
        row = await _ledger(db, pid)
        assert row["status"] == "ROLLED_BACK" and row["rollbackOutcome"] == "reconciled_already_restored"
        # Idempotent: a second rollback changes nothing.
        again = await mig.rollback_batch(db, batch)
        assert again["reconciledAlreadyRestored"] == 0 and again["reverted"] == 0
    _run(scenario)


@pytestmark_db
def test_rollback_does_not_treat_applied_product_as_restored():
    async def scenario(db):
        _, pid = await _seed(db, stamp=None)
        report = await mig.execute_restamp_batch(db)
        batch = ObjectId(report["batchId"])
        result = await mig.rollback_batch(db, batch)
        assert result["reverted"] == 1 and result["reconciledAlreadyRestored"] == 0
        assert (await _ledger(db, pid))["rollbackOutcome"] == "reverted"
    _run(scenario)
