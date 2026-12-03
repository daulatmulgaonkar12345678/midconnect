"""
Legacy bulk SEO script — pure safety tests plus disposable-DB behaviour.

Proves:
- The script never writes product SEO fields (it only enqueues refresh jobs).
- It refuses to run without explicit MONGO_URL / DB_NAME.
- It refuses non-loopback hosts (no default to localhost, no production URI).
- Dry-run performs no writes at all.

DB-backed tests use PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME and skip when unset.
"""
import asyncio
import importlib.util
import os
import sys
import uuid

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402

SCRIPT_PATH = os.path.join(_BACKEND, "scripts", "update_seo_for_all_products.py")


def _load_script():
    spec = importlib.util.spec_from_file_location("legacy_bulk_seo", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


legacy = _load_script()

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")


# ---------------------------------------------------------------- pure safety

def test_source_has_no_direct_product_seo_writes():
    src = open(SCRIPT_PATH, encoding="utf-8").read()
    assert "update_one" not in src
    assert "update_many" not in src
    assert "insert_one" not in src
    assert "$set" not in src
    assert "generate_seo_title" not in src
    assert "generate_seo_content" not in src


def test_source_uses_refresh_queue():
    src = open(SCRIPT_PATH, encoding="utf-8").read()
    assert "SEORefreshQueue" in src
    assert "ENTITY_PRODUCT" in src


def test_missing_mongo_url_is_refused(monkeypatch):
    with pytest.raises(legacy.UnsafeConfiguration, match="MONGO_URL is not set"):
        legacy.require_safe_target(None, "midconnect_phase1_test")


def test_missing_db_name_is_refused():
    with pytest.raises(legacy.UnsafeConfiguration, match="DB_NAME is not set"):
        legacy.require_safe_target("mongodb://127.0.0.1:27117/", None)


@pytest.mark.parametrize("url", [
    "mongodb+srv://cluster0.example.mongodb.net/",
    "mongodb://prod-db.internal:27017/",
    "mongodb://user:pw@db.example.com:27017/b2b_marketplace",
])
def test_non_loopback_host_is_refused(url):
    with pytest.raises(legacy.UnsafeConfiguration, match="not loopback"):
        legacy.require_safe_target(url, "midconnect_phase1_test")


def test_explicit_loopback_target_is_accepted():
    url, name = legacy.require_safe_target("mongodb://127.0.0.1:27117/", "midconnect_phase1_test")
    assert name == "midconnect_phase1_test"


def test_script_main_fails_closed_without_env(monkeypatch):
    monkeypatch.delenv("MONGO_URL", raising=False)
    monkeypatch.delenv("DB_NAME", raising=False)
    with pytest.raises(legacy.UnsafeConfiguration):
        asyncio.run(legacy.main(force=False, dry_run=True))


# ------------------------------------------------------- disposable DB tests

pytestmark_db = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


@pytestmark_db
def test_enqueue_does_not_modify_products_and_queues_jobs():
    from motor.motor_asyncio import AsyncIOMotorClient

    validate_test_target(URL, DB_NAME)
    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)

    async def run():
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso]
        try:
            pid = ObjectId()
            original = {"_id": pid, "name": "steel", "isActive": True,
                        "seoTitle": "short", "seoVersion": 0, "seoValidationStatus": "APPROVED"}
            await db.products.insert_one(dict(original))
            summary = await legacy.bulk_enqueue_seo(db, force=False, dry_run=False)
            after = await db.products.find_one({"_id": pid})
            jobs = await db.seo_refresh_jobs.find({}).to_list(10)
            return summary, original, after, jobs
        finally:
            await client.drop_database(iso)
            client.close()

    summary, original, after, jobs = asyncio.run(run())
    assert after == original, "legacy script must not modify product SEO fields"
    assert summary["enqueued"] == 1
    assert len(jobs) == 1 and jobs[0]["eventType"] == legacy.EVENT_TYPE


@pytestmark_db
def test_dry_run_writes_nothing():
    from motor.motor_asyncio import AsyncIOMotorClient

    validate_test_target(URL, DB_NAME)
    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)

    async def run():
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=3000, tz_aware=True)
        db = client[iso]
        try:
            await db.products.insert_one({"_id": ObjectId(), "name": "x", "isActive": True})
            summary = await legacy.bulk_enqueue_seo(db, force=True, dry_run=True)
            jobs = await db.seo_refresh_jobs.count_documents({})
            return summary, jobs
        finally:
            await client.drop_database(iso)
            client.close()

    summary, jobs = asyncio.run(run())
    assert jobs == 0
    assert summary["wouldEnqueue"] == 1
