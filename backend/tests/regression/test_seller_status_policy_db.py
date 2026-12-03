"""
Seller status publication policy: sellerStatus is authoritative (disposable MongoDB only).

Covers the Python predicate (seller_is_publishable), its Mongo twin
(publishable_seller_match), parity between them, and that a suspended or banned
seller cannot make a product public through the central consumers
(publicly_listed_product_ids / public_product_query). Does not import server.py.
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
from services import publication_eligibility as pe  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

GST_OK = {"verified": True, "status": "verified"}
GST_BAD = {"verified": False, "status": "pending"}


def _seller(**fields):
    base = {"_id": ObjectId(), "roles": ["seller"], "isSeller": True, "gst": dict(GST_OK)}
    base.update(fields)
    return base


# (name, seller document, expected publishable)
CASES = [
    ("active_verified", _seller(sellerStatus="active"), True),
    ("approved_verified", _seller(sellerStatus="approved"), True),
    ("suspended_sellerstatus", _seller(sellerStatus="suspended"), False),
    ("banned_sellerstatus", _seller(sellerStatus="banned"), False),
    ("blocked_sellerstatus", _seller(sellerStatus="blocked"), False),
    ("missing_sellerstatus", _seller(), False),
    ("unknown_sellerstatus", _seller(sellerStatus="mystery"), False),
    ("pending_sellerstatus", _seller(sellerStatus="pending"), False),
    ("unverified_gst", _seller(sellerStatus="active", gst=dict(GST_BAD)), False),
    ("legacy_status_only", _seller(status="active"), False),
    ("legacy_status_banned", _seller(sellerStatus="active", status="banned"), False),
    ("governance_suspended_top_level", _seller(sellerStatus="active", status="suspended"), False),
    ("is_banned_flag", _seller(sellerStatus="active", isBanned=True), False),
    ("is_suspended_flag", _seller(sellerStatus="active", isSuspended=True), False),
    ("no_seller", None, False),
]


def test_python_predicate_matrix():
    for name, doc, expected in CASES:
        assert pe.seller_is_publishable(doc) is expected, name


def _run(coro):
    return asyncio.run(coro)


async def _mongo_match(db, doc):
    """Evaluate the real Mongo helper against a seller document."""
    if doc is None:
        return False
    await db.users.insert_one(doc)
    try:
        rows = await db.users.aggregate([
            {"$match": {"_id": doc["_id"]}},
            {"$project": {"_id": 0, "seller": "$$ROOT"}},
            {"$match": pe.publishable_seller_match("seller")},
        ]).to_list(None)
        return len(rows) == 1
    finally:
        await db.users.delete_one({"_id": doc["_id"]})


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient
    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
    try:
        return await fn(client[iso_name])
    finally:
        try:
            await client.drop_database(iso_name)
        finally:
            client.close()


def test_mongo_predicate_matches_python_for_every_case():
    async def go(db):
        results = {}
        for name, doc, _ in CASES:
            if doc is None:
                results[name] = (pe.seller_is_publishable(None), False)
                continue
            results[name] = (pe.seller_is_publishable(doc), await _mongo_match(db, dict(doc)))
        return results

    results = _run(_with_db(go))
    for name, (py, mongo) in results.items():
        assert py == mongo, f"parity mismatch for {name}: python={py} mongo={mongo}"


def test_mongo_predicate_expected_values():
    async def go(db):
        out = {}
        for name, doc, _ in CASES:
            if doc is not None:
                out[name] = await _mongo_match(db, dict(doc))
        return out

    got = _run(_with_db(go))
    for name, doc, expected in CASES:
        if doc is not None:
            assert got[name] is expected, name


def _publicly_visible_for(seller_doc):
    """Seed one approved product with one active listing from the seller and ask the
    central consumer whether the product is listed."""
    async def go(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "c", "seoVersion": 1})
        pid = ObjectId()
        await db.products.insert_one({
            "_id": pid, "name": "p", "slug": "p-" + uuid.uuid4().hex[:6], "isActive": True,
            "seoValidationStatus": "APPROVED", "categoryId": cat, "seoCategoryVersion": 1,
        })
        await db.users.insert_one(seller_doc)
        await db.sellerListings.insert_one({
            "_id": ObjectId(), "productId": pid, "sellerId": seller_doc["_id"],
            "status": "active", "isActive": True,
        })
        listed = await pe.publicly_listed_product_ids(db)
        scoped = await pe.public_product_query(db, {"_id": pid})
        found = await db.products.count_documents(scoped)
        return pid in listed, found == 1

    return _run(_with_db(go))


@pytest.mark.parametrize("name,doc,expected", [c for c in CASES if c[0] in (
    "active_verified", "suspended_sellerstatus", "banned_sellerstatus", "blocked_sellerstatus",
    "missing_sellerstatus", "unknown_sellerstatus", "unverified_gst", "legacy_status_only",
)])
def test_central_consumers_agree_with_predicate(name, doc, expected):
    listed, public = _publicly_visible_for(dict(doc))
    assert listed is expected, name
    assert public is expected, name


def test_banned_or_suspended_seller_never_makes_product_public():
    for status in ("suspended", "banned", "blocked"):
        listed, public = _publicly_visible_for(_seller(sellerStatus=status))
        assert listed is False and public is False, status
