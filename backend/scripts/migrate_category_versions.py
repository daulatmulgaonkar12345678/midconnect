"""
Category SEO version migration CLI (dry-run by default).

Restamps seoCategoryVersion ONLY on APPROVED products whose existing SEO is
proven current. Never regenerates text, never changes approval, seller, GST,
listing or category fields. See services/seo_category_version_migration.py.

Connection: MONGO_URL and DB_NAME must both be set explicitly (no defaults).
The host must be loopback. Credentials are never printed.

Usage:
    MONGO_URL=mongodb://127.0.0.1:27117/ DB_NAME=midconnect_phase1_test \
        python scripts/migrate_category_versions.py                 # dry-run (default)
    MONGO_URL=... DB_NAME=... python scripts/migrate_category_versions.py \
        --execute --batch-size 200 --max-batches 5
"""

import argparse
import asyncio
import logging
import os
import sys
from urllib.parse import urlsplit
import re

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bson import ObjectId  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from services import seo_category_version_migration as mig  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("migrate_category_versions")

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

# Migration and rollback run only against the approved disposable test instance.
ROLLBACK_ALLOWED_PORT = 27117

DISPOSABLE_DB_NAME_RE = re.compile(r"^midconnect_phase1_test(_[a-z0-9]{4,12})?$")


class UnsafeConfiguration(RuntimeError):
    pass


def require_safe_target(mongo_url, db_name):
    """Fail closed unless the target is the approved disposable test instance.

    Applies to BOTH migration execution and rollback, and runs before any client
    is constructed. Requires: explicit MONGO_URL and DB_NAME; the plain
    ``mongodb://`` scheme (no SRV); exactly one loopback host; port 27117; no
    path, query or fragment; and a Phase 1 test database name. Error messages name
    the setting, never its value, so no credential or connection string is printed.
    """
    if not mongo_url:
        raise UnsafeConfiguration("MONGO_URL is not set; refusing to fall back to a default")
    if not db_name:
        raise UnsafeConfiguration("DB_NAME is not set; refusing to fall back to a default")
    if not isinstance(mongo_url, str) or not isinstance(db_name, str):
        raise UnsafeConfiguration("MONGO_URL and DB_NAME must be strings")
    try:
        parts = urlsplit(mongo_url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise UnsafeConfiguration("MONGO_URL is malformed; refused (value not printed)")
    if parts.scheme != "mongodb":
        raise UnsafeConfiguration("MONGO_URL must use the mongodb:// scheme (SRV and other schemes are refused)")
    if "," in parts.netloc:
        raise UnsafeConfiguration("MONGO_URL must name exactly one host")
    if host not in LOOPBACK_HOSTS:
        raise UnsafeConfiguration("MONGO_URL host is not loopback; this migration runs only against local databases")
    if port != ROLLBACK_ALLOWED_PORT:
        raise UnsafeConfiguration(f"target requires the approved disposable port {ROLLBACK_ALLOWED_PORT}")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise UnsafeConfiguration("MONGO_URL must not carry a path, query or fragment")
    if not DISPOSABLE_DB_NAME_RE.fullmatch(db_name):
        raise UnsafeConfiguration("DB_NAME must be an approved Phase 1 test database name")
    return mongo_url, db_name


def require_rollback_target(mongo_url, db_name):
    """Rollback uses the same strict disposable-target check as migration execution."""
    return require_safe_target(mongo_url, db_name)


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Category SEO version stamp migration (dry-run default).")
    parser.add_argument("--execute", action="store_true", help="write restamps (default is dry-run)")
    parser.add_argument("--batch-size", type=int, default=200, help="products per page (1..1000)")
    parser.add_argument("--max-batches", type=int, default=1, help="pages to process in this run")
    parser.add_argument("--max-updates", type=int, default=200, help="restamps per page (execute only)")
    parser.add_argument("--after-id", default=None, help="resume after this product _id")
    args = parser.parse_args(argv)
    if not 1 <= args.batch_size <= 1000:
        parser.error("--batch-size must be 1..1000")
    if args.max_batches < 1:
        parser.error("--max-batches must be >= 1")
    if args.max_updates < 1:
        parser.error("--max-updates must be >= 1")
    return args


def _print_counts(counts):
    for name in mig.ALL_CLASSIFICATIONS:
        print(f"  {name}: {counts.get(name, 0)}")


async def run(args) -> int:
    # Strict target check runs before any client is constructed, for dry-run too.
    mongo_url, db_name = require_safe_target(os.environ.get("MONGO_URL"), os.environ.get("DB_NAME"))
    client = AsyncIOMotorClient(mongo_url, tz_aware=True, serverSelectionTimeoutMS=5000)
    after = ObjectId(args.after_id) if args.after_id else None
    totals = {cls: 0 for cls in mig.ALL_CLASSIFICATIONS}
    restamped = 0
    try:
        db = client[db_name]
        for batch_no in range(1, args.max_batches + 1):
            if args.execute:
                report = await mig.execute_restamp_batch(
                    db, batch_size=args.batch_size, after_id=after, max_updates=args.max_updates)
                restamped += report["restamped"]
                print(f"batch {batch_no}: scanned={report['scanned']} restamped={report['restamped']} "
                      f"staleSkipped={report['staleSkipped']} capped={report['cappedByMaxUpdates']}")
            else:
                report = await mig.dry_run_report(db, batch_size=args.batch_size, after_id=after)
                print(f"batch {batch_no}: scanned={report['scanned']} (dry-run, no writes)")
            for name, n in report["counts"].items():
                totals[name] += n
            print(f"next-after-id: {report['nextAfterId']}")
            if report["done"]:
                print("done: reached end of products")
                break
            after = ObjectId(report["nextAfterId"])
        print(f"mode: {'execute' if args.execute else 'dry-run'}")
        print("classification counts:")
        _print_counts(totals)
        if args.execute:
            print(f"total restamped: {restamped}")
    finally:
        client.close()
    return 0


def parse_rollback_args(argv):
    parser = argparse.ArgumentParser(
        prog="migrate_category_versions.py rollback",
        description="Roll back ONE category-version migration batch. Dry-run unless --execute.")
    parser.add_argument("--batch-id", required=True, help="the exact batch id to roll back (explicit; no default)")
    parser.add_argument("--execute", action="store_true", help="perform the rollback (default is dry-run)")
    args = parser.parse_args(argv)
    try:
        args.batch_oid = ObjectId(args.batch_id)
    except Exception:
        parser.error("--batch-id must be a valid ObjectId")
    return args


async def run_rollback(args) -> int:
    mongo_url, db_name = require_safe_target(os.environ.get("MONGO_URL"), os.environ.get("DB_NAME"))
    client = AsyncIOMotorClient(mongo_url, tz_aware=True, serverSelectionTimeoutMS=5000)
    try:
        db = client[db_name]
        # Only this batch's APPLIED ledger rows are considered. Audit history is kept:
        # the ledger and batch log are never deleted, and reverted rows are marked ROLLED_BACK.
        if args.execute:
            report = await mig.rollback_batch(db, args.batch_oid)
            print("mode: execute")
            print(f"batch: {args.batch_id}")
            print(f"reverted: {report['reverted']}")
            print(f"skipped: {report['skipped']}")
            print(f"failed: {report['failed']}")
            for item in report["skippedDetails"]:
                print(f"  skipped product {item['productId']}: {item['reason']}")
        else:
            report = await mig.plan_rollback_batch(db, args.batch_oid)
            print("mode: dry-run (no writes; pass --execute to roll back)")
            print(f"batch: {args.batch_id}")
            print(f"would revert: {report['wouldRevert']}")
            print(f"would skip: {report['skipped']}")
            print(f"failed: {report['failed']}")
            for item in report["skippedDetails"]:
                print(f"  would skip product {item['productId']}: {item['reason']}")
    finally:
        client.close()
    return 0


def parse_reconcile_args(argv):
    parser = argparse.ArgumentParser(
        prog="migrate_category_versions.py reconcile",
        description="Finish PENDING ledger rows whose outcome is provable. Dry-run unless --execute.")
    parser.add_argument("--execute", action="store_true", help="write ledger recovery outcomes (default is dry-run)")
    return parser.parse_args(argv)


async def run_reconcile(args) -> int:
    mongo_url, db_name = require_safe_target(os.environ.get("MONGO_URL"), os.environ.get("DB_NAME"))
    client = AsyncIOMotorClient(mongo_url, tz_aware=True, serverSelectionTimeoutMS=5000)
    try:
        db = client[db_name]
        if args.execute:
            report = await mig.reconcile_pending_rows(db)
            print("mode: execute")
        else:
            report = await mig.plan_reconcile_pending_rows(db)
            print("mode: dry-run (no writes; pass --execute to record outcomes)")
        for name in ("APPLIED", "NOT_APPLIED", "NEEDS_REVIEW"):
            print(f"  {name}: {report['counts'].get(name, 0)}")
        if args.execute:
            print(f"  alreadyReconciled: {report['counts'].get('alreadyReconciled', 0)}")
    finally:
        client.close()
    return 0


def main(argv=None) -> int:
    argv = list(argv if argv is not None else sys.argv[1:])
    try:
        if argv and argv[0] == "rollback":
            args = parse_rollback_args(argv[1:])
            return asyncio.run(run_rollback(args))
        if argv and argv[0] == "reconcile":
            return asyncio.run(run_reconcile(parse_reconcile_args(argv[1:])))
        args = parse_args(argv)
        return asyncio.run(run(args))
    except UnsafeConfiguration as exc:
        logger.error("Refused: %s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
