"""
READ-ONLY product SEO coverage and publication-eligibility audit.

Reuses the production rules instead of re-deriving them:
  * services.publication_eligibility  -> product / seller / listing visibility
  * services.seo_source_fingerprint   -> source fingerprint (the worker's freshness rule)
  * services.seo_content_validation   -> rule-based SEO approval and error reasons
  * services.seo_refresh_reconciler   -> the reconciler's staleness predicate

Database access is limited to find(), count_documents() and aggregate(). Nothing is
inserted, updated, deleted, enqueued or migrated. For production, connect with a
read-only database user.

Usage (from backend/):
  python scripts/audit_product_seo_coverage.py --mongo-url <uri> --db <name> [--json out.json]
  python scripts/audit_product_seo_coverage.py --self-test

The URI is never printed. Local hosts are allowed by default; any other host
requires --allow-remote.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.publication_eligibility import (  # noqa: E402
    SEO_APPROVED,
    listing_is_publishable,
    product_is_publicly_visible,
    seller_is_publishable,
)
from services.seo_content_validation import (  # noqa: E402
    SEO_STATUSES,
    content_version,
    validate_product_seo,
)
from services.seo_refresh_reconciler import _stale_filter  # noqa: E402  (predicate reference)
from services.seo_source_fingerprint import compute_seo_source_fingerprint  # noqa: E402

LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
SELLER_PROJECTION = {"_id": 1, "gst": 1, "status": 1, "isBanned": 1, "isSuspended": 1}


def _to_utc_datetime(value: Any) -> Optional[datetime]:
    """Normalise a timestamp to an aware UTC datetime, or None if missing/malformed.

    Accepts datetime objects (naive values are treated as UTC, as Mongo returns them)
    and ISO-8601 strings, including a trailing 'Z' and explicit offsets. Anything else,
    including unparseable strings, returns None so the caller cannot mistake it for a
    valid time.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _ts_invalid(value: Any) -> bool:
    """True when a timestamp is present but cannot be read as a time."""
    if value is None or value == "":
        return False
    return _to_utc_datetime(value) is None


def _ts_gt(a: Any, b: Any) -> bool:
    """True only when both values are valid timestamps and a is strictly later than b.

    Missing or malformed values yield False (the same result as before for missing
    values). Comparison is by instant, so equivalent times in different offsets or
    formats compare equal.
    """
    da = _to_utc_datetime(a)
    db_ = _to_utc_datetime(b)
    if da is None or db_ is None:
        return False
    return da > db_


def classify_product(
    product: Dict[str, Any],
    *,
    listings: List[Dict[str, Any]],
    sellers_by_id: Dict[Any, Dict[str, Any]],
    category_name: Optional[str],
    duplicate_of: List[str],
) -> Dict[str, Any]:
    """Pure classification of one product. No database access."""
    status_raw = product.get("seoValidationStatus")
    status = status_raw if status_raw in SEO_STATUSES else "MISSING"

    deleted = product.get("isDeleted") is True or product.get("deletedAt") is not None
    inactive = product.get("isActive") is False

    # Worker freshness: the same fingerprint the worker stores and compares.
    current_fp = compute_seo_source_fingerprint(product, category_name, product.get("categoryId"))
    fingerprint_stored = product.get("seoSourceFingerprint")
    fingerprint_mismatch = fingerprint_stored != current_fp
    manual = product.get("seoManuallyEdited") is True

    # Validation of the text as it is stored, using the worker's own rules.
    _, errors = validate_product_seo(
        product,
        seo_title=product.get("seoTitle") or "",
        seo_description=product.get("seoDescription") or "",
        seo_content=product.get("seoContent") or "",
        duplicate_of=duplicate_of,
    )

    listed_sellers = []
    for listing in listings:
        if listing.get("status") != "active" or listing.get("isActive") is not True:
            continue
        seller = sellers_by_id.get(listing.get("sellerId"))
        listed_sellers.append({
            "eligible": listing_is_publishable(listing, seller),
            "seller_exists": seller is not None,
            "seller_gst_verified": bool(seller) and (
                (seller.get("gst") or {}).get("verified") is True
                or (seller.get("gst") or {}).get("status") == "verified"
            ),
            "seller_blocked": bool(seller) and (
                seller.get("status") in ("suspended", "banned")
                or seller.get("isBanned") is True
                or seller.get("isSuspended") is True
            ),
        })
    has_active_listing = bool(listed_sellers)
    has_eligible_seller = any(s["eligible"] for s in listed_sellers)
    # Missing seller records are reported separately; they are never "unverified GST".
    has_unverified_active_listing = any(
        s["seller_exists"] and not s["seller_gst_verified"] for s in listed_sellers
    )
    has_missing_seller_active_listing = any(not s["seller_exists"] for s in listed_sellers)

    public_eligible = (
        not deleted and not inactive
        and product_is_publicly_visible(product)
        and has_eligible_seller
    )

    return {
        "status": status,
        "deleted": deleted,
        "inactive": inactive,
        "missing_title": not (product.get("seoTitle") or "").strip(),
        "missing_description": not (product.get("seoDescription") or "").strip(),
        "validation_errors": errors,
        "insufficient_content": bool(errors),
        "fingerprint_mismatch": fingerprint_mismatch,
        "fingerprint_missing": not fingerprint_stored,
        "updated_after_fresh": _ts_gt(product.get("updatedAt"), product.get("seoFreshAt")),
        "fresh_at_missing": product.get("seoFreshAt") is None,
        "timestamp_invalid": _ts_invalid(product.get("updatedAt")) or _ts_invalid(product.get("seoFreshAt")),
        "manual": manual,
        "needs_regeneration": (not manual) and (fingerprint_mismatch or bool(errors)),
        "reconciler_stale": _reconciler_stale(product),
        "has_active_listing": has_active_listing,
        "has_eligible_seller": has_eligible_seller,
        "has_unverified_active_listing": has_unverified_active_listing,
        "has_missing_seller_active_listing": has_missing_seller_active_listing,
        "public_eligible": public_eligible,
        "content_version": content_version(
            product.get("seoTitle") or "", product.get("seoDescription") or "",
            product.get("seoContent") or "",
        ),
    }


def _reconciler_stale(product: Dict[str, Any]) -> bool:
    """Mirror of seo_refresh_reconciler._stale_filter evaluated in memory."""
    if product.get("isActive") is False:
        return False
    if product.get("seoFreshAt") in (None,) or "seoFreshAt" not in product:
        return True
    if _ts_gt(product.get("updatedAt"), product.get("seoFreshAt")):
        return True
    return product.get("seoValidationStatus") not in ("APPROVED", "REJECTED")


def summarise(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate per-product classifications into the report counts."""
    total = len(rows)

    def pct(n: int) -> str:
        return f"{(100.0 * n / total):.1f}%" if total else "n/a"

    def count(pred) -> int:
        return sum(1 for r in rows if pred(r))

    status = Counter(r["status"] for r in rows)
    eligible_sellers = Counter(
        "eligible_seller" if r["has_eligible_seller"]
        else ("active_listing_no_eligible_seller" if r["has_active_listing"] else "no_active_listing")
        for r in rows
    )
    inconsistencies = {
        "APPROVED_without_eligible_seller": count(lambda r: r["status"] == "APPROVED" and not r["has_eligible_seller"]),
        "PENDING_with_eligible_listing": count(lambda r: r["status"] == "PENDING" and r["has_eligible_seller"]),
        "REJECTED_with_eligible_listing": count(lambda r: r["status"] == "REJECTED" and r["has_eligible_seller"]),
        "MISSING_status_with_eligible_listing": count(lambda r: r["status"] == "MISSING" and r["has_eligible_seller"]),
        "public_but_deleted_or_inactive": count(lambda r: r["public_eligible"] and (r["deleted"] or r["inactive"])),
        "approved_but_stale_source": count(lambda r: r["status"] == "APPROVED" and r["fingerprint_mismatch"]),
        "unverified_seller_active_listing": count(lambda r: r["has_unverified_active_listing"]),
        "missing_seller_active_listing": count(lambda r: r["has_missing_seller_active_listing"]),
    }
    return {
        "total_products": total,
        "status_distribution": {k: {"count": v, "pct": pct(v)} for k, v in sorted(status.items())},
        "deleted": {"count": count(lambda r: r["deleted"]), "pct": pct(count(lambda r: r["deleted"]))},
        "inactive": {"count": count(lambda r: r["inactive"]), "pct": pct(count(lambda r: r["inactive"]))},
        "missing_title": count(lambda r: r["missing_title"]),
        "missing_description": count(lambda r: r["missing_description"]),
        "insufficient_content": count(lambda r: r["insufficient_content"]),
        "fingerprint_missing": count(lambda r: r["fingerprint_missing"]),
        "fingerprint_mismatch": count(lambda r: r["fingerprint_mismatch"]),
        "updated_after_fresh": count(lambda r: r["updated_after_fresh"]),
        "fresh_at_missing": count(lambda r: r["fresh_at_missing"]),
        "timestamp_invalid": count(lambda r: r["timestamp_invalid"]),
        "manual_seo": count(lambda r: r["manual"]),
        "needs_regeneration": count(lambda r: r["needs_regeneration"]),
        "reconciler_stale": count(lambda r: r["reconciler_stale"]),
        "seller_eligibility": {k: {"count": v, "pct": pct(v)} for k, v in sorted(eligible_sellers.items())},
        "publicly_eligible": {"count": count(lambda r: r["public_eligible"]), "pct": pct(count(lambda r: r["public_eligible"]))},
        "inconsistencies": inconsistencies,
    }


def duplicate_sets(products: List[Dict[str, Any]]) -> Dict[Any, set]:
    """For each product, the normalised texts that another product also publishes.

    Uses the same normalisation as the worker. One global count per text replaces a
    per-product list of every other product's text, so memory grows with the number of
    distinct texts rather than with products squared. A text is a duplicate for P when
    its total count minus P's own occurrences is above zero. That is exactly the set of
    other-product texts the validator checks against, so classifications are unchanged.
    """
    own = {
        p["_id"]: [
            " ".join(str(p.get(f)).lower().split())
            for f in ("seoDescription", "seoContent") if p.get(f)
        ]
        for p in products
    }
    corpus: Counter = Counter()
    for texts in own.values():
        corpus.update(texts)
    result: Dict[Any, set] = {}
    for pid, texts in own.items():
        mine = Counter(texts)
        result[pid] = {t for t in mine if corpus[t] - mine[t] > 0}
    return result


async def run_audit(db) -> Dict[str, Any]:
    """Read-only audit of one database. Uses find/count/aggregate only."""
    products = await db.products.find({}).to_list(None)
    categories = {c["_id"]: c.get("name") async for c in db.categories.find({}, {"name": 1})}
    listings = await db.sellerListings.find(
        {}, {"productId": 1, "sellerId": 1, "status": 1, "isActive": 1}
    ).to_list(None)
    seller_ids = list({l.get("sellerId") for l in listings if l.get("sellerId") is not None})
    sellers = {
        s["_id"]: s
        async for s in db.users.find({"_id": {"$in": seller_ids}}, SELLER_PROJECTION)
    }

    listings_by_product: Dict[Any, List[Dict[str, Any]]] = {}
    for l in listings:
        listings_by_product.setdefault(l.get("productId"), []).append(l)

    duplicates = duplicate_sets(products)
    rows = []
    for p in products:
        rows.append(classify_product(
            p,
            listings=listings_by_product.get(p["_id"], []),
            sellers_by_id=sellers,
            category_name=categories.get(p.get("categoryId")),
            duplicate_of=duplicates.get(p["_id"], set()),
        ))
    return summarise(rows)


_DNS_LABEL = re.compile(r"[A-Za-z0-9-]{1,63}")
_DOTTED_NUMERIC = re.compile(r"\d+(\.\d+){3}")


def _valid_dns_hostname(host: str) -> bool:
    """Validate a DNS name label by label (RFC 1035 syntax, 253-char total limit).

    Dotted-numeric names must also be valid IPv4 addresses, so 999.1.1.1 is refused.
    """
    if not host or len(host) > 253:
        return False
    for label in host.split("."):
        if not _DNS_LABEL.fullmatch(label):
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
    if _DOTTED_NUMERIC.fullmatch(host):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
    return True


def _parse_host_entry(entry: str) -> Optional[str]:
    """Return the lowercased host of one netloc entry, or None if it is malformed.

    Accepts host, host:port, [ipv6], and [ipv6]:port. Rejects empty hosts, bad ports,
    unbalanced brackets, and stray characters after a bracketed literal.
    """
    if not entry:
        return None
    if entry.startswith("["):
        end = entry.find("]")
        if end <= 1:
            return None
        host = entry[1:end]
        rest = entry[end + 1:]
        if rest and not re.fullmatch(r":\d{1,5}", rest):
            return None
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None
    else:
        if "[" in entry or "]" in entry:
            return None
        if entry.count(":") > 1:
            return None
        host, sep, port = entry.partition(":")
        if sep and not re.fullmatch(r"\d{1,5}", port):
            return None
        if not _valid_dns_hostname(host):
            return None
    port_match = re.search(r":(\d{1,5})$", entry)
    if port_match and not (1 <= int(port_match.group(1)) <= 65535):
        return None
    return host.lower()


def _uri_hosts(uri: str) -> Optional[List[str]]:
    """Return the lowercased host of every host in a mongodb URI, or None if malformed.

    Credentials, path, and query are never read as hosts. Multi-host lists are checked
    entry by entry, so one invalid or remote entry fails the whole list. mongodb+srv
    takes exactly one host with no port. Error messages never include the URI.
    """
    if not isinstance(uri, str) or not uri.strip():
        return None
    try:
        parts = urlsplit(uri.strip())
        if parts.scheme not in ("mongodb", "mongodb+srv"):
            return None
        if "@" in parts.netloc and parts.netloc.count("@") != 1:
            return None
        netloc = parts.netloc.rsplit("@", 1)[-1]
        if not netloc:
            return None
        entries = netloc.split(",")
        hosts: List[str] = []
        for entry in entries:
            host = _parse_host_entry(entry)
            if host is None:
                return None
            hosts.append(host)
        if parts.scheme == "mongodb+srv":
            # SRV URIs take exactly one plain hostname: no port, no IP literal, no list.
            if len(entries) != 1 or entries[0].startswith("[") or ":" in entries[0]:
                return None
        return hosts
    except ValueError:
        return None


def _check_local(uri: str, allow_remote: bool) -> None:
    hosts = _uri_hosts(uri)
    if hosts is None:
        raise SystemExit("malformed MONGO URL refused (URL not printed)")
    if not all(h in LOCAL_HOSTS for h in hosts) and not allow_remote:
        raise SystemExit("refusing non-local MONGO URL without --allow-remote (URL not printed)")


async def _main_async(args) -> int:
    from motor.motor_asyncio import AsyncIOMotorClient

    _check_local(args.mongo_url, args.allow_remote)
    client = AsyncIOMotorClient(args.mongo_url, serverSelectionTimeoutMS=8000)
    try:
        report = await run_audit(client[args.db])
    finally:
        client.close()
    report["database"] = args.db
    report["generated_at_utc"] = datetime.now(timezone.utc).isoformat()
    text = json.dumps(report, indent=2, default=str)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            fh.write(text)
    print(text)
    return 0


def self_test() -> int:
    """Pure fixtures, no database. Exercises the production rules."""
    from bson import ObjectId

    def good_text():
        name = "Test Relay Module"
        title = "Buy Test Relay Module Online in India 2026 Price Guide"
        desc = ("Test Relay Module from verified manufacturers. Compare prices, specifications "
                "and bulk rates for industrial use with fast dispatch and reliable quality checks ready.")
        content = " ".join(["word"] * 650) + " Frequently asked questions follow."
        return name, title, desc, content

    name, title, desc, content = good_text()
    cat = ObjectId()
    seller_ok = {
        "_id": "s1",
        "sellerStatus": "active",
        "gst": {"verified": True},
        "status": "active",
    }
    seller_unverified = {
        "_id": "s2",
        "sellerStatus": "active",
        "gst": {"verified": False},
        "status": "active",
    }
    seller_banned = {
        "_id": "s3",
        "sellerStatus": "active",
        "gst": {"verified": True},
        "status": "banned",
    }
    sellers = {"s1": seller_ok, "s2": seller_unverified, "s3": seller_banned}
    live = {"status": "active", "isActive": True, "sellerId": "s1"}

    def product(**kw):
        base = {"_id": ObjectId(), "name": name, "categoryId": cat, "seoTitle": title,
                "seoDescription": desc, "seoContent": content, "seoValidationStatus": "APPROVED",
                "isActive": True, "updatedAt": datetime(2026, 1, 1), "seoFreshAt": datetime(2026, 1, 2)}
        base.update(kw)
        base["seoSourceFingerprint"] = compute_seo_source_fingerprint(base, "Cat", cat)
        return base

    cases = {
        "approved_eligible": (product(), [live], True),
        "approved_no_listing": (product(), [], False),
        "approved_unverified_seller_only": (product(), [{**live, "sellerId": "s2"}], False),
        "approved_banned_seller_only": (product(), [{**live, "sellerId": "s3"}], False),
        "pending_with_listing": (product(seoValidationStatus="PENDING"), [live], False),
        "deleted_approved": (product(isDeleted=True), [live], False),
        "inactive_approved": (product(isActive=False), [live], False),
    }
    failures = []
    for label, (doc, listings, expect_public) in cases.items():
        r = classify_product(doc, listings=listings, sellers_by_id=sellers, category_name="Cat", duplicate_of=[])
        if r["public_eligible"] is not expect_public:
            failures.append(f"{label}: public_eligible={r['public_eligible']} expected {expect_public}")

    stale = product(name="Renamed Test Relay Module")  # fingerprint stored from old name
    stale["seoSourceFingerprint"] = compute_seo_source_fingerprint(product(), "Cat", cat)
    r = classify_product(stale, listings=[live], sellers_by_id=sellers, category_name="Cat", duplicate_of=[])
    if not (r["fingerprint_mismatch"] and r["needs_regeneration"]):
        failures.append("stale_fingerprint: expected mismatch and needs_regeneration")

    manual = product(seoManuallyEdited=True)
    manual["seoSourceFingerprint"] = "old"
    r = classify_product(manual, listings=[live], sellers_by_id=sellers, category_name="Cat", duplicate_of=[])
    if r["needs_regeneration"]:
        failures.append("manual_seo: must not be marked needs_regeneration")

    if failures:
        print("SELF-TEST FAILED")
        for f in failures:
            print(" -", f)
        return 1
    print(f"SELF-TEST PASSED ({len(cases) + 2} fixture cases, production rules, no database)")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mongo-url", default=os.environ.get("MONGO_URL"))
    ap.add_argument("--db", default=os.environ.get("DB_NAME"))
    ap.add_argument("--json", help="write the report to this file")
    ap.add_argument("--allow-remote", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.mongo_url or not args.db:
        ap.error("--mongo-url and --db are required (or MONGO_URL / DB_NAME)")
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
