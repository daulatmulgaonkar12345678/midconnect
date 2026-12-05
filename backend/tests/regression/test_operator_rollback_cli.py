"""
H3 — operator rollback CLI safety (pure target checks + disposable-DB dry-run).

The rollback path refuses any target except loopback:27117 with a Phase 1 test
database name, before a connection is opened. The dry-run default performs zero
writes; --execute is required to revert. Never executes rollback against real data.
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
sys.path.insert(0, os.path.join(_BACKEND, "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import migrate_category_versions as cli  # noqa: E402
from services import seo_category_version_migration as mig  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

GOOD_URL = "mongodb://127.0.0.1:27117/"
GOOD_DB = "midconnect_phase1_test"


@pytest.mark.parametrize("url,db", [
    ("mongodb://127.0.0.1:27017/", GOOD_DB),            # production-default port
    ("mongodb://example.com:27117/", GOOD_DB),          # non-loopback
    ("mongodb+srv://user:pw@cluster.mongodb.net/", GOOD_DB),  # Atlas
    (GOOD_URL, "midconnect"),                            # real database name
    (GOOD_URL, "b2b_marketplace"),
    (None, GOOD_DB),                                     # unset URL: no default
    (GOOD_URL, None),                                    # unset DB: no default
])
def test_rollback_refuses_unsafe_targets(url, db):
    with pytest.raises(cli.UnsafeConfiguration):
        cli.require_rollback_target(url, db)


def test_rollback_accepts_only_the_disposable_target():
    assert cli.require_rollback_target(GOOD_URL, GOOD_DB) == (GOOD_URL, GOOD_DB)


def test_refusal_message_never_echoes_credentials():
    secret_url = "mongodb://user:TOPSECRET@example.com:27017/"
    with pytest.raises(cli.UnsafeConfiguration) as exc:
        cli.require_rollback_target(secret_url, GOOD_DB)
    assert "TOPSECRET" not in str(exc.value)
    assert "user" not in str(exc.value)


def test_rollback_args_require_explicit_batch_and_default_to_dry_run():
    args = cli.parse_rollback_args(["--batch-id", str(ObjectId())])
    assert args.execute is False
    with pytest.raises(SystemExit):
        cli.parse_rollback_args([])


def test_rollback_args_reject_invalid_batch_id():
    with pytest.raises(SystemExit):
        cli.parse_rollback_args(["--batch-id", "not-an-object-id"])


@pytest.mark.skipif(not (URL and DB_NAME), reason="disposable DB not configured")
def test_dry_run_plan_performs_zero_writes():
    from motor.motor_asyncio import AsyncIOMotorClient
    from phase1_db_guard import validate_test_target
    from test_rollback_fail_closed_db import _seed

    async def go():
        iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, iso)
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso]
        try:
            _, pid = await _seed(db, cat_version=3, stamp=None)
            report = await mig.execute_restamp_batch(db)
            batch = ObjectId(report["batchId"])
            before = await db.products.find_one({"_id": pid})
            plan = await mig.plan_rollback_batch(db, batch)
            assert plan["wouldRevert"] == 1 and plan["skipped"] == 0
            assert await db.products.find_one({"_id": pid}) == before
            assert (await db.products.find_one({"_id": pid}))["seoCategoryVersion"] == 3
        finally:
            await client.drop_database(iso)
            client.close()

    asyncio.run(go())
