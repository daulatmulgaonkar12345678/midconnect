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

GST_OK = {"verified": True, "status": "verified", "number": "27AAAAA0000A1Z5"}
GST_BAD = {"verified": False, "status": "pending", "number": "27AAAAA0000A1Z5"}

# AUTHORIZATION baseline. These cases test ``seller_is_publishable``, which requires an
# active account, so the account lifecycle must be present and healthy: without it every
# case fails for the same reason and the field under test - ``sellerStatus`` - is never
# exercised. Until it was added the whole matrix asserted False against True for
# ``active_verified``: the fixture was incomplete, the predicate was right.
AUTHORIZED = {"status": "active", "accountStatus": "active", "isActive": True, "deletedAt": None}


def _seller(**fields):
    base = {"_id": ObjectId(), "roles": ["seller"], "isSeller": True, "gst": dict(GST_OK),
            **AUTHORIZED}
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

# The SAME documents judged by the PUBLIC rule. This is the separation the two
# predicates exist for: ``sellerStatus`` decides who may publish, never what the public
# may see. Every document here meets the nine public conditions apart from the
# GST/governance ones, so only those may hide it.
PUBLIC_CASES = {
    "active_verified": True,
    "approved_verified": True,
    "suspended_sellerstatus": True,   # authorization only: read by seller_failing_gates
    "banned_sellerstatus": True,      # same; governance also writes top-level ``status``
    "blocked_sellerstatus": True,
    "missing_sellerstatus": True,
    "unknown_sellerstatus": True,
    "pending_sellerstatus": True,
    "unverified_gst": False,          # condition 2
    "legacy_status_only": True,
    "legacy_status_banned": False,    # conditions 5 and 9: status IS a public condition
    "governance_suspended_top_level": False,
    "is_banned_flag": False,
    "is_suspended_flag": False,
    "no_seller": False,
}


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


def test_public_predicate_matrix():
    """The public rule answers the visibility question for the same documents."""
    assert set(PUBLIC_CASES) == {name for name, _, _ in CASES}, (
        "every authorization case needs a public expectation, or one rule goes untested"
    )
    for name, doc, _ in CASES:
        assert pe.seller_is_publicly_visible(doc) is PUBLIC_CASES[name], name


def test_the_two_predicates_answer_different_questions():
    """One document, both answers: they must disagree exactly where the split matters."""
    unapproved = _seller(sellerStatus="pending")
    assert pe.seller_is_publicly_visible(unapproved) is True, "approval must not hide a listing"
    assert pe.seller_is_publishable(unapproved) is False, "an unapproved seller must not publish"

    unverified_gst = _seller(sellerStatus="active", gst=dict(GST_BAD))
    assert pe.seller_is_publicly_visible(unverified_gst) is False, "GST still gates visibility"
    assert pe.seller_is_publishable(unverified_gst) is False, "GST still gates publishing"

    approved = _seller(sellerStatus="active")
    assert pe.seller_is_publicly_visible(approved) is True
    assert pe.seller_is_publishable(approved) is True


def test_mongo_public_predicate_matches_python_for_every_case():
    """``publishable_seller_match`` is the Mongo twin of the PUBLIC predicate.

    It used to be checked here against ``seller_is_publishable``, which was a false
    parity claim: the helper emits the nine public conditions and says nothing about
    ``sellerStatus``, so the two agreed only by coincidence on documents whose
    ``sellerStatus`` happened to be approved. The parity that is real is the one below:
    Python public predicate == Mongo match, on every document in the matrix.
    """
    async def go(db):
        out = {}
        for name, doc, _ in CASES:
            # A missing seller has no document to match on: both sides answer False.
            mongo = False if doc is None else await _mongo_match(db, dict(doc))
            out[name] = (PUBLIC_CASES[name], pe.seller_is_publicly_visible(doc), mongo)
        return out

    results = _run(_with_db(go))
    for name, (expected, py, mongo) in results.items():
        assert py is expected, f"{name}: python={py} expected={expected}"
        assert mongo is py, f"{name}: mongo={mongo} python={py}"


def test_the_authorization_and_visibility_rules_disagree_only_on_approval():
    """Where the two rules differ, they differ for a stated reason - not by accident.

    For every document in the matrix the answers must be identical except where the
    document's ``sellerStatus`` is not an approved value: that single field is read by
    the authorization rule (``seller_failing_gates``) and by no public condition. A
    disagreement anywhere else would mean one of the rules has drifted.
    """
    for name, doc, authorized in CASES:
        public = PUBLIC_CASES[name]
        # A disagreement is legitimate in exactly one shape: visibility passes, the
        # authorization rule refuses, and the refusal is the unapproved sellerStatus -
        # the only field one rule reads and the other does not.
        approval_is_the_only_difference = (
            doc is not None
            and public is True
            and authorized is False
            and pe.seller_status_state(doc) != "ok"
        )
        if authorized != public:
            assert approval_is_the_only_difference, (
                f"{name}: authorization={authorized} visibility={public} disagree for a "
                "reason other than sellerStatus approval"
            )


def test_mongo_predicate_expected_values():
    async def go(db):
        out = {}
        for name, doc, _ in CASES:
            if doc is not None:
                out[name] = await _mongo_match(db, dict(doc))
        return out

    got = _run(_with_db(go))
    for name, doc, _ in CASES:
        if doc is not None:
            assert got[name] is PUBLIC_CASES[name], name


# One case per public condition, plus the eligible baseline. Section 5 requires the two
# implementations to answer identically for the SAME document, so this matrix is run
# through both and compared - not through one and asserted by hand.
CONDITION_MATRIX = [
    ("00-all-nine-hold", {}, True),
    ("01-no-seller-role", {"roles": ["buyer"]}, False),
    ("02-roles-missing", {"roles": None}, False),
    ("03-gst-verified-false", {"gst": {"number": "27AAAAA0000A1Z5", "status": "verified",
                                      "verified": False}}, False),
    ("04-gst-verified-missing", {"gst": {"number": "27AAAAA0000A1Z5",
                                         "status": "verified"}}, False),
    ("05-gst-number-missing", {"gst": {"status": "verified", "verified": True}}, False),
    ("06-gst-number-empty", {"gst": {"number": "", "status": "verified",
                                     "verified": True}}, False),
    ("07-gst-status-missing", {"gst": {"number": "27AAAAA0000A1Z5",
                                       "verified": True}}, False),
    ("08-gst-status-pending", {"gst": {"number": "27AAAAA0000A1Z5", "status": "pending",
                                       "verified": True}}, False),
    ("09-top-level-status-inactive", {"status": "inactive"}, False),
    ("10-accountStatus-inactive", {"accountStatus": "inactive"}, False),
    ("11-isActive-false", {"isActive": False}, False),
    ("12-isActive-missing", {"isActive": None}, False),
    ("13-deletedAt-set", {"deletedAt": "2026-01-01T00:00:00Z"}, False),
    ("14-isBanned", {"isBanned": True}, False),
    ("15-isSuspended", {"isSuspended": True}, False),
    ("16-top-level-status-banned", {"status": "banned"}, False),
]


def _public_baseline(**overrides):
    """A document satisfying all nine public conditions, then one override applied."""
    doc = {
        "_id": ObjectId(),
        "roles": ["seller"],
        "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
        "status": "active",
        "accountStatus": "active",
        "isActive": True,
        "deletedAt": None,
    }
    for key, value in overrides.items():
        if value is None:
            doc.pop(key, None)      # "missing" must be a missing key, not a null
        else:
            doc[key] = value
    return doc


def test_public_condition_matrix_python_expected():
    for label, overrides, expected in CONDITION_MATRIX:
        doc = _public_baseline(**overrides)
        assert pe.seller_is_publicly_visible(doc) is expected, label


def test_public_condition_matrix_python_and_mongo_agree():
    """Section 5: the same document must produce the same answer in both implementations."""
    async def go(db):
        out = {}
        for label, overrides, _ in CONDITION_MATRIX:
            doc = _public_baseline(**overrides)
            out[label] = (pe.seller_is_publicly_visible(doc), await _mongo_match(db, doc))
        return out

    results = _run(_with_db(go))
    mismatches = {k: v for k, v in results.items() if v[0] is not v[1]}
    assert not mismatches, f"Python and Mongo disagree: {mismatches}"
    # And the matrix really is discriminating: both sides must fail something.
    assert sum(1 for py, _ in results.values() if py is False) == len(CONDITION_MATRIX) - 1


def _publicly_visible_for(seller_doc, extra_seller_docs=()):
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
        for other in extra_seller_docs:
            await db.users.insert_one(other)
            await db.sellerListings.insert_one({
                "_id": ObjectId(), "productId": pid, "sellerId": other["_id"],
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
    """The central public consumers apply the PUBLIC rule, not the authorization one.

    ``expected`` is the public expectation (PUBLIC_CASES); the authorization
    expectations in CASES are covered by the predicate matrices above.
    """
    expected = PUBLIC_CASES[name]
    listed, public = _publicly_visible_for(dict(doc))
    assert listed is expected, name
    assert public is expected, name


def test_banned_or_suspended_seller_never_makes_product_public():
    # Governance blocks ARE public conditions: top-level status and the flags.
    for status in ("suspended", "banned"):
        listed, public = _publicly_visible_for(_seller(status=status))
        assert listed is False and public is False, status
    for flag in ("isBanned", "isSuspended"):
        listed, public = _publicly_visible_for(_seller(**{flag: True}))
        assert listed is False and public is False, flag
    # ``sellerStatus`` is authorization: alone it neither hides nor rescues a listing.
    listed, public = _publicly_visible_for(_seller(sellerStatus="banned"))
    assert listed is True and public is True, "sellerStatus must not decide visibility"


def test_one_eligible_seller_is_enough_when_the_other_is_blocked():
    """Condition 2 is per listing: a second, ineligible seller on the same product does
    not matter while one publicly eligible seller has a published listing."""
    eligible = _seller(sellerStatus="pending")
    blocked = _seller(status="suspended")
    listed, public = _publicly_visible_for(eligible, extra_seller_docs=[blocked])
    assert listed is True and public is True
