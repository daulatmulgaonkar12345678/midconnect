"""
Capped-batch cursor and reconcile CLI regression tests (disposable MongoDB only).

Runs only against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME on a suffixed, isolated
database that is dropped afterwards. Never touches port 27017 or production.
"""
import asyncio
import io
import os
import sys
import uuid
from contextlib import redirect_stdout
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
needs_db = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

GOOD_URL = "mongodb://127.0.0.1:27117/"
GOOD_DB = "midconnect_phase1_test"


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


def _run(fn):
    return asyncio.run(_with_db(fn))


def _product(cat_id, *, approved=True):
    pid = ObjectId()
    doc = {
        "_id": pid, "name": f"Pump {uuid.uuid4().hex[:6]}", "description": "A pump.",
        "specifications": {"power": "1hp"}, "manufacturer": "Acme", "productType": "pump",
        "attributes": {}, "categoryId": cat_id, "isActive": True, "isDeleted": False,
        "deletedAt": None, "slug": f"s-{uuid.uuid4().hex[:8]}",
        "seoValidationStatus": "APPROVED" if approved else "PENDING",
        "seoVersion": 8, "seoContentVersion": "cv1",
        "seoValidatedAt": datetime(2026, 6, 1, tzinfo=timezone.utc),
    }
    doc["seoSourceFingerprint"] = compute_seo_source_fingerprint(doc, "Pumps", cat_id)
    return doc


# ---------------------------------------------------------------- capped-batch cursor

@needs_db
def test_capped_batches_resume_from_next_after_id_without_skipping():
    """Walk the catalogue with a tiny cap. Every eligible product must be restamped
    exactly once, no ineligible product may be stamped, and the walk must terminate."""
    async def scenario(db):
        cat_id = ObjectId()
        await db.categories.insert_one({"_id": cat_id, "name": "Pumps", "seoVersion": 3})
        eligible = [_product(cat_id) for _ in range(7)]
        ineligible = [_product(cat_id, approved=False) for _ in range(3)]
        await db.products.insert_many(eligible + ineligible)
        eligible_ids = {p["_id"] for p in eligible}
        ineligible_ids = {p["_id"] for p in ineligible}

        after = None
        restamped_ids = []
        for _ in range(50):  # bounded: a correct cursor terminates well before this
            report = await mig.execute_restamp_batch(
                db, batch_size=4, after_id=after, max_updates=2)
            assert report["restamped"] <= 2
            if report["restamped"]:
                ledger = [r async for r in db[mig.LEDGER_COLLECTION].find(
                    {"batchId": ObjectId(report["batchId"]), "status": "APPLIED"})]
                restamped_ids.extend(r["productId"] for r in ledger)
            if report["done"]:
                break
            assert report["nextAfterId"] is not None
            after = ObjectId(report["nextAfterId"])
        else:
            pytest.fail("cursor did not terminate")

        # Every eligible product restamped exactly once: none skipped, none duplicated.
        assert sorted(restamped_ids) == sorted(eligible_ids)
        assert len(set(restamped_ids)) == len(restamped_ids)
        async for p in db.products.find({"_id": {"$in": list(ineligible_ids)}}):
            assert p.get("seoCategoryVersion") is None
        async for p in db.products.find({"_id": {"$in": list(eligible_ids)}}):
            assert p.get("seoCategoryVersion") == 3
    _run(scenario)


@needs_db
def test_capped_batch_scanned_counts_only_processed_rows():
    """A capped batch reports only the rows it actually handled, and the cursor points at the last one."""
    async def scenario(db):
        cat_id = ObjectId()
        await db.categories.insert_one({"_id": cat_id, "name": "Pumps", "seoVersion": 3})
        products = [_product(cat_id) for _ in range(5)]
        await db.products.insert_many(products)
        report = await mig.execute_restamp_batch(db, batch_size=5, max_updates=2)
        assert report["cappedByMaxUpdates"] is True
        assert report["restamped"] == 2
        assert report["done"] is False
        # Processed stops at the row that would have exceeded the cap; the cursor is that
        # product's predecessor, so the next call restarts with the unprocessed product.
        assert report["scanned"] == 2
        assert report["nextAfterId"] == str(products[1]["_id"])
    _run(scenario)


# ---------------------------------------------------------------- reconcile CLI

def test_reconcile_default_is_dry_run_and_parses_without_execute():
    args = cli.parse_reconcile_args([])
    assert args.execute is False


def test_reconcile_default_invocation_performs_no_writes(monkeypatch):
    """Without --execute the CLI must call the planner and never the writer."""
    called = {"plan": 0, "execute": 0}

    async def fake_plan(db):
        called["plan"] += 1
        return {"counts": {}, "items": []}

    async def fake_execute(db):
        called["execute"] += 1
        return {"counts": {}, "items": []}

    monkeypatch.setattr(mig, "plan_reconcile_pending_rows", fake_plan)
    monkeypatch.setattr(mig, "reconcile_pending_rows", fake_execute)
    monkeypatch.setenv("MONGO_URL", GOOD_URL)
    monkeypatch.setenv("DB_NAME", GOOD_DB)

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __getitem__(self, name):
            return object()

        def close(self):
            pass

    monkeypatch.setattr(cli, "AsyncIOMotorClient", _Client)
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert cli.main(["reconcile"]) == 0
    assert called == {"plan": 1, "execute": 0}
    assert "dry-run" in buf.getvalue()


def test_reconcile_explicit_execute_invokes_reconciliation(monkeypatch):
    called = {"plan": 0, "execute": 0}

    async def fake_plan(db):
        called["plan"] += 1
        return {"counts": {}, "items": []}

    async def fake_execute(db):
        called["execute"] += 1
        return {"counts": {"APPLIED": 0}, "items": []}

    monkeypatch.setattr(mig, "plan_reconcile_pending_rows", fake_plan)
    monkeypatch.setattr(mig, "reconcile_pending_rows", fake_execute)
    monkeypatch.setenv("MONGO_URL", GOOD_URL)
    monkeypatch.setenv("DB_NAME", GOOD_DB)

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __getitem__(self, name):
            return object()

        def close(self):
            pass

    monkeypatch.setattr(cli, "AsyncIOMotorClient", _Client)
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert cli.main(["reconcile", "--execute"]) == 0
    assert called == {"plan": 0, "execute": 1}
    assert "mode: execute" in buf.getvalue()


@pytest.mark.parametrize("url,db", [
    ("mongodb://127.0.0.1:27017/", GOOD_DB),                    # production-default port
    ("mongodb+srv://cluster.mongodb.net/", GOOD_DB),            # SRV
    ("mongodb://example.com:27117/", GOOD_DB),                  # remote host
    ("mongodb://127.0.0.1:27117/", "midconnect"),               # non-test database
    (None, GOOD_DB),                                            # unset URL
    (GOOD_URL, None),                                           # unset DB
])
def test_reconcile_rejects_invalid_targets_before_creating_a_client(monkeypatch, url, db):
    constructed = []
    monkeypatch.setattr(cli, "AsyncIOMotorClient", lambda *a, **k: constructed.append(a) or None)
    if url is None:
        monkeypatch.delenv("MONGO_URL", raising=False)
    else:
        monkeypatch.setenv("MONGO_URL", url)
    if db is None:
        monkeypatch.delenv("DB_NAME", raising=False)
    else:
        monkeypatch.setenv("DB_NAME", db)
    assert cli.main(["reconcile", "--execute"]) == 2
    assert cli.main(["reconcile"]) == 2
    assert constructed == []


def test_reconcile_refusal_output_never_contains_url_or_credentials(monkeypatch, caplog):
    secret_user = "svc_user_zz"
    secret_pass = "pw_zz_secret"
    url = f"mongodb://{secret_user}:{secret_pass}@example.com:27017/"
    constructed = []
    monkeypatch.setattr(cli, "AsyncIOMotorClient", lambda *a, **k: constructed.append(a) or None)
    monkeypatch.setenv("MONGO_URL", url)
    monkeypatch.setenv("DB_NAME", GOOD_DB)
    buf = io.StringIO()
    with redirect_stdout(buf), caplog.at_level("ERROR"):
        assert cli.main(["reconcile", "--execute"]) == 2
    combined = buf.getvalue() + caplog.text
    for leaked in (secret_user, secret_pass, "example.com", url):
        assert leaked not in combined
    assert constructed == []


@needs_db
def test_reconcile_cli_leaves_ambiguous_pending_rows_pending(monkeypatch):
    """Through the real CLI reconcile path (--execute) on the disposable DB: an ambiguous
    PENDING row stays PENDING, is reported as NEEDS_REVIEW, and blocks a new batch."""
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = (DB_NAME or GOOD_DB) + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)

    async def seed():
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso]
        try:
            cat_id = ObjectId()
            await db.categories.insert_one({"_id": cat_id, "name": "Pumps", "seoVersion": 3})
            product = _product(cat_id)
            await db.products.insert_one(product)
            pid = product["_id"]
            now = datetime(2026, 6, 2, 10, 0, 0, 123000, tzinfo=timezone.utc)
            await db[mig.LEDGER_COLLECTION].insert_one({
                "batchId": ObjectId(), "productId": pid, "categoryId": cat_id,
                "previousSeoCategoryVersion": None, "newSeoCategoryVersion": 3, "status": "PENDING",
                "createdAt": now, "writtenAt": now, "writtenFingerprint": product["seoSourceFingerprint"],
                "writtenSeoVersion": product["seoVersion"], "writtenContentVersion": product["seoContentVersion"],
                "writtenValidatedAt": product["seoValidatedAt"],
            })
            # The product was not written by the crash window, and its source changed since the
            # snapshot: the row is ambiguous, not provably applied.
            await db.products.update_one({"_id": pid}, {"$set": {"seoVersion": 9}})
            return pid
        finally:
            client.close()

    async def check(pid):
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso]
        try:
            row = await db[mig.LEDGER_COLLECTION].find_one({"productId": pid})
            assert row["status"] == "PENDING"
            with pytest.raises(mig.PendingLedgerError):
                await mig.execute_restamp_batch(db)
        finally:
            await client.drop_database(iso)
            client.close()

    pid = asyncio.run(seed())
    try:
        # The CLI runs its own event loop, so it is called outside any running loop.
        monkeypatch.setenv("MONGO_URL", URL)
        monkeypatch.setenv("DB_NAME", iso)
        buf = io.StringIO()
        with redirect_stdout(buf):
            assert cli.main(["reconcile", "--execute"]) == 0
        assert "NEEDS_REVIEW: 1" in buf.getvalue()
        assert "APPLIED: 0" in buf.getvalue()
    finally:
        pass
    asyncio.run(check(pid))
