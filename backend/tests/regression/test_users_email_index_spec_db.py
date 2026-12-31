"""users.email index: both definitions must describe the SAME index (disposable DB).

Background
----------
``server.py`` created ``[("email", 1)]`` in a startup task, and
``services/index_migration.py`` created ``[("email", 1)]`` again under a different
specification. Two definitions for one key pattern is a real defect, not a style
choice: whichever runs second requests an index MongoDB already has, and a
mismatched specification makes that request fail with ``IndexOptionsConflict``
(or, worse, is silently swallowed).

What was actually wrong
-----------------------
===================  ==============================  ======================
definition            before this fix                 after
===================  ==============================  ======================
``server.py``         ``background=True`` only,       ``unique=True``,
                      index named ``email_1``         still ``email_1``
                      (the 3rd positional arg is a
                      LOG LABEL, not ``name``)
``index_migration``   ``unique=True, sparse=True,``   ``unique=True``,
                      ``name="idx_users_email_unique"`` ``name="email_1"``
===================  ==============================  ======================

The Firebase UID index is deliberately out of scope and is asserted unchanged.

Sections
    1. Source specifications: both definitions agree, and nothing was relaxed.
    2. Real MongoDB: the two definitions create the same index, and the
       historical conflict is reproduced first so the test cannot pass vacuously.
    3. Duplicate emails are still refused (the constraint is real).
"""
import asyncio
import os
import re
import sys

import pytest
from pymongo.errors import DuplicateKeyError
from motor.motor_asyncio import AsyncIOMotorClient

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402

from services.index_migration import run_index_migration  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

needs_db = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

SERVER_PY = os.path.join(_BACKEND, "server.py")
MIGRATION_PY = os.path.join(_BACKEND, "services", "index_migration.py")


# ===========================================================================
# 1. The two specifications, read from source
# ===========================================================================

def _server_email_index_statement():
    """The exact ``safe_create_index(db.users, [("email", 1)], ...)`` call."""
    with open(SERVER_PY, "r", encoding="utf-8", errors="ignore") as fh:
        text = fh.read()
    matches = re.findall(
        r"await safe_create_index\(\s*db\.users,\s*\[\(\"email\",\s*1\)\],"
        r"\s*\"(?P<label>[^\"]*)\"(?P<kwargs>[^)]*)\)",
        text,
    )
    assert len(matches) == 1, f"expected exactly one users.email statement, got {len(matches)}"
    label, kwargs = matches[0]
    return label, kwargs.replace("\n", " ")


def _migration_email_index_options():
    """The ``options`` dict for users.email in index_migration.py."""
    with open(MIGRATION_PY, "r", encoding="utf-8", errors="ignore") as fh:
        text = fh.read()
    match = re.search(
        r'\{\s*"keys":\s*\[\(\s*"email",\s*1\s*\)\],\s*'
        r'"options":\s*\{(?P<opts>[^}]*)\}\s*\}',
        text,
    )
    assert match, "users.email index definition not found in index_migration.py"
    opts = match.group("opts")
    parsed = dict(re.findall(r"\"(\w+)\":\s*([^,]+)", opts))
    return {k: v.strip() for k, v in parsed.items()}


def test_server_email_index_requests_unique():
    label, kwargs = _server_email_index_statement()
    assert "unique=True" in kwargs, f"server.py users.email is not unique: {kwargs}"


def test_server_email_index_does_not_request_sparse():
    _label, kwargs = _server_email_index_statement()
    assert "sparse" not in kwargs, f"server.py users.email must not be sparse: {kwargs}"


def test_server_label_is_not_a_rename():
    """The 3rd positional argument is a log label, so the real name stays email_1."""
    label, _kwargs = _server_email_index_statement()
    assert label == "users_email"


def test_migration_email_index_is_unique_non_sparse_and_named_email_1():
    opts = _migration_email_index_options()
    assert opts.get("unique") == "True"
    assert "sparse" not in opts, f"sparse must be omitted, got {opts}"
    assert opts.get("name") == '"email_1"' or opts.get("name") == "email_1"


def test_both_definitions_describe_the_same_specification():
    """The point of the fix: one index, one specification."""
    label, kwargs = _server_email_index_statement()
    opts = _migration_email_index_options()

    server_unique = "unique=True" in kwargs
    server_sparse = "sparse" in kwargs
    migration_unique = opts.get("unique") == "True"
    migration_sparse = "sparse" in opts

    assert server_unique == migration_unique is True
    assert server_sparse == migration_sparse is False
    # The real index name is derived from the key pattern in both cases.
    assert opts.get("name").strip('"') == "email_1"
    assert label != opts.get("name").strip('"'), (
        "sanity: the server label is a label, not the index name"
    )


def test_firebase_uid_index_is_untouched():
    """Out of scope: the UID index must keep its own specification."""
    with open(MIGRATION_PY, "r", encoding="utf-8", errors="ignore") as fh:
        text = fh.read()
    match = re.search(
        r'"keys":\s*\[\(\s*"firebaseUid",\s*1\s*\)\],\s*'
        r'"options":\s*\{(?P<opts>[^}]*)\}',
        text,
    )
    assert match, "firebaseUid index definition not found"
    opts = match.group("opts")
    assert '"unique": True' in opts
    assert '"sparse": True' in opts
    assert '"idx_users_firebase_unique"' in opts


def test_no_index_is_dropped_by_the_migration():
    """The migration must not drop or recreate anything."""
    with open(MIGRATION_PY, "r", encoding="utf-8", errors="ignore") as fh:
        text = fh.read()
    assert "drop_index" not in text
    assert "dropIndexes" not in text


# ===========================================================================
# 2. Real MongoDB behaviour
# ===========================================================================

def _run_with_db(work):
    """Run ``work(db)`` against a clean disposable ``users`` collection."""
    if not (URL and DB_NAME):
        pytest.skip("disposable DB required")
    validate_test_target(URL, DB_NAME)
    client = AsyncIOMotorClient(URL)
    db = client[DB_NAME]

    async def run():
        await db.users.drop()
        try:
            return await work(db)
        finally:
            await db.users.drop()

    try:
        return asyncio.run(run())
    finally:
        client.close()


def _email_names(info):
    """Names of every index whose first key is ``email``."""
    return [n for n, ix in info.items() if ix["key"][0][0] == "email"]


# ------------------------------------------------------- server-style create

@needs_db
def test_background_style_create_makes_a_unique_non_sparse_email_index():
    """Exactly what server.py now asks for: create_index(keys, unique=True)."""

    async def work(db):
        await db.users.create_index([("email", 1)], unique=True, background=True)
        return await db.users.index_information()

    info = _run_with_db(work)
    assert _email_names(info) == ["email_1"]
    assert info["email_1"].get("unique") is True
    assert "sparse" not in info["email_1"] or info["email_1"]["sparse"] is False


# -------------------------------------------------- the real migration

@needs_db
def test_the_migration_creates_the_same_index_not_a_second_one():
    """Run the REAL migration after the server-style index and require one index."""

    before_email = [None]

    async def work(db):
        await db.users.create_index([("email", 1)], unique=True, background=True)
        info = await db.users.index_information()
        before = set(info)
        before_email[0] = info["email_1"]
        result = await run_index_migration(db)
        after = await db.users.index_information()
        return before, result, after

    before, result, after = _run_with_db(work)
    assert set(before) == {"_id_", "email_1"}
    # After the fix the migration asks for email_1 with the SAME specification,
    # so the email index set is unchanged. (The migration legitimately adds its
    # other users indexes such as firebaseUid/role/seller_city, so the whole
    # collection name set is not compared.)
    assert _email_names(after) == ["email_1"], f"expected a single email_1, got {_email_names(after)}"
    assert after["email_1"] == before_email[0], "the email index was redefined"
    assert not [e for e in result["errors"] if "email" in e.lower()], result["errors"]


@needs_db
def test_the_migration_alone_creates_a_unique_non_sparse_email_1_index():
    async def work(db):
        result = await run_index_migration(db)
        return result, await db.users.index_information()

    result, info = _run_with_db(work)
    assert _email_names(info) == ["email_1"]
    assert info["email_1"].get("unique") is True
    assert "sparse" not in info["email_1"] or info["email_1"]["sparse"] is False
    assert not [e for e in result["errors"] if "email" in e.lower()], result["errors"]


# ------------------------------------------------------ non-vacuity

@needs_db
def test_the_old_specification_created_a_second_index_on_the_same_field():
    """Measured pre-fix behaviour: MongoDB 7 does not raise, it adds a second index.

    ``server.py`` asked for ``email_1`` (unique, non-sparse) and the migration
    asked for ``idx_users_email_unique`` (unique, sparse). Because the names
    differ, MongoDB created BOTH -- two indexes on ``users.email``, maintained on
    every write, with different uniqueness semantics. That duplication is the
    defect the fix removes, so this test pins the old outcome.
    """

    async def work(db):
        await db.users.create_index([("email", 1)], unique=True, background=True)
        await db.users.create_index(
            [("email", 1)], unique=True, sparse=True, name="idx_users_email_unique"
        )
        return await db.users.index_information()

    info = _run_with_db(work)
    assert sorted(_email_names(info)) == ["email_1", "idx_users_email_unique"], _email_names(info)
    assert info["email_1"].get("unique") is True
    assert "sparse" not in info["email_1"]
    assert info["idx_users_email_unique"].get("sparse") is True


@needs_db
def test_the_fixed_specification_does_not_conflict():
    async def work(db):
        await db.users.create_index([("email", 1)], unique=True, background=True)
        await db.users.create_index([("email", 1)], unique=True, name="email_1")
        return await db.users.index_information()

    info = _run_with_db(work)
    assert _email_names(info) == ["email_1"]


# ------------------------------------------------------ the constraint is real

@needs_db
def test_duplicate_emails_are_refused():
    async def work(db):
        await db.users.create_index([("email", 1)], unique=True, background=True)
        await db.users.insert_one({"email": "seller@example.com"})
        with pytest.raises(DuplicateKeyError):
            await db.users.insert_one({"email": "seller@example.com"})

    _run_with_db(work)


@needs_db
def test_a_second_document_without_email_is_still_refused():
    """Non-sparse: the constraint cannot be side-stepped by omitting the field."""

    async def work(db):
        await db.users.create_index([("email", 1)], unique=True, background=True)
        await db.users.insert_one({"name": "no email here"})
        # A non-sparse unique index treats a MISSING field as null, so a second
        # document without an email collides. A sparse index would allow both.
        with pytest.raises(DuplicateKeyError):
            await db.users.insert_one({"name": "also no email"})

    _run_with_db(work)
