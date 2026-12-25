"""Platform-admin authorization: MongoDB is the single source of truth.

These tests drive the REAL ``require_admin`` dependency through a real FastAPI
route, so the dependency is exercised exactly as production runs it -- not
inspected as source text. The chain under test is:

    HTTP bearer header -> security -> require_auth -> get_current_user
        -> verify_firebase_token (mocked)  -> db.users.find_one (fake)
        -> require_admin (real)

Only the two edges are substituted: Firebase token verification (no network, no
credentials) and the ``users`` collection lookup (no database). Everything
between is the production code, including the account-usability checks in
``require_auth`` and the admin decision in ``require_admin``.

Strict preservation: this module writes no database, touches no Firebase
project, and never reaches the network.
"""
import os

import pytest
from bson import ObjectId
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

# server.py builds its routers at import time and needs these to construct a lazy
# Motor client. No connection is opened: Motor dials on first operation, and every
# test replaces ``server.db`` with an in-memory fake before it is used. The database
# name below is deliberately one that is never read, written or created.
os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27117")
os.environ.setdefault("DB_NAME", "midconnect_admin_auth_never_used")

import server  # noqa: E402  (import after the environment is prepared)

# --------------------------------------------------------------- fake users db
class _FakeCursor:
    def __init__(self, docs):
        self._docs = docs

    async def to_list(self, length=None):
        return list(self._docs if length is None else self._docs[:length])


class _FakeUsers:
    """Just enough of an async collection for the auth path."""

    def __init__(self, doc):
        self._doc = doc
        self.inserted = []

    async def find_one(self, query=None, *a, **kw):
        if self._doc is None:
            return None
        if query and "firebaseUid" in query and self._doc.get("firebaseUid") != query["firebaseUid"]:
            return None
        return dict(self._doc) if self._doc else None

    async def insert_one(self, doc):
        self.inserted.append(dict(doc))
        self._doc = dict(doc)

    def find(self, *a, **kw):
        return _FakeCursor([self._doc] if self._doc else [])


class _FakeDb:
    def __init__(self, user_doc):
        self.users = _FakeUsers(user_doc)


def _admin_user(**overrides):
    """A minimal fully-usable admin document, as MongoDB stores it."""
    doc = {
        "_id": ObjectId(),
        "firebaseUid": "firebase-admin-uid",
        "email": "admin@example.com",
        "roles": ["admin"],
        "isAdmin": True,
        "accountStatus": "active",
        "isActive": True,
        "canLogin": True,
        "isEmailVerified": True,
    }
    doc.update(overrides)
    return doc


@pytest.fixture
def admin_app(monkeypatch):
    """Build a FastAPI app whose ONLY auth dependency is the real require_admin.

    Returns a factory: ``factory(user_doc)`` -> (TestClient, monkeypatch helpers).
    """
    def factory(user_doc, *, token_payload=None, token_error=None):
        fake_db = _FakeDb(user_doc)

        async def fake_verify(token):
            if token_error is not None:
                raise token_error
            payload = {"uid": "firebase-admin-uid", "email": "admin@example.com"}
            if token_payload:
                payload.update(token_payload)
            return payload

        # --- edges only -------------------------------------------------------
        monkeypatch.setattr(server, "verify_firebase_token", fake_verify, raising=True)
        monkeypatch.setattr(server, "firebase_initialized", True, raising=False)
        monkeypatch.setattr(server, "db", fake_db, raising=False)

        app = FastAPI()

        @app.get("/protected")
        async def protected(user=Depends(server.require_admin)):
            return {"ok": True, "email": user.get("email"), "isAdmin": user.get("isAdmin")}

        client = TestClient(app, raise_server_exceptions=False)
        return client, fake_db

    return factory


def _call(factory, user_doc, *, headers=None, **kw):
    client, fake_db = factory(user_doc, **kw)
    hdr = {"Authorization": "Bearer test-token"} if headers is None else headers
    return client.get("/protected", headers=hdr), fake_db


# ======================================================== the allow path
def test_admin_with_mongodb_isadmin_and_no_firebase_claim_is_allowed(admin_app):
    """Scenario 1: isAdmin true, token carries NO admin claim -> allow.

    This is the exact case the dual check used to reject. The token deliberately
    has no ``admin`` key, so a lingering claim dependency fails here.
    """
    doc = _admin_user()
    resp, _ = _call(admin_app, doc, token_payload={"role": "user"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["isAdmin"] is True


def test_admin_claim_alone_is_not_required_and_not_consulted(admin_app):
    """A token WITH an admin claim but isAdmin false must still be denied (403).

    Together with the allow test this pins that the claim is neither required
    nor sufficient: MongoDB decides.
    """
    doc = _admin_user(isAdmin=False)
    resp, _ = _call(admin_app, doc, token_payload={"admin": True})
    assert resp.status_code == 403, resp.text


# ======================================================== the deny paths
@pytest.mark.parametrize(
    "overrides, label",
    [
        ({"isAdmin": False}, "isAdmin false"),
        ({"accountStatus": "suspended"}, "suspended"),
        ({"accountStatus": "disabled"}, "disabled"),
        ({"accountStatus": "banned"}, "banned"),
        ({"accountStatus": "deactivated"}, "deactivated"),
        ({"accountStatus": "archived"}, "archived"),
        ({"isActive": False}, "isActive false"),
    ],
)
def test_admin_denied_for_unusable_or_unprivileged_account(admin_app, overrides, label):
    doc = _admin_user(**overrides)
    resp, _ = _call(admin_app, doc)
    assert resp.status_code == 403, f"{label}: expected 403, got {resp.status_code} {resp.text}"


def test_admin_with_missing_isadmin_is_denied(admin_app):
    """Scenario 3: the flag is absent entirely -> 403, never a default-allow."""
    doc = _admin_user()
    del doc["isAdmin"]
    resp, _ = _call(admin_app, doc)
    assert resp.status_code == 403, resp.text


def test_admin_denied_when_canlogin_is_false(admin_app):
    """canLogin restriction is preserved on the admin path."""
    doc = _admin_user(canLogin=False)
    resp, _ = _call(admin_app, doc)
    assert resp.status_code == 403, resp.text


def test_admin_denied_for_deleted_account(admin_app):
    """Deleted-account restriction is preserved (403, not 200)."""
    from datetime import datetime, timezone
    doc = _admin_user(accountStatus="deleted", deletedAt=datetime.now(timezone.utc))
    resp, _ = _call(admin_app, doc)
    assert resp.status_code == 403, resp.text


# ============================================ authentication still mandatory
def test_missing_token_is_an_authentication_failure(admin_app):
    """Scenario 10: no bearer token -> 401/403, never 200."""
    doc = _admin_user()
    resp, _ = _call(admin_app, doc, headers={})
    assert resp.status_code in (401, 403), resp.text
    assert resp.status_code != 200


def test_invalid_token_is_an_authentication_failure(admin_app):
    """A token Firebase rejects must not reach the admin decision."""
    doc = _admin_user()
    resp, _ = _call(
        admin_app, doc,
        token_error=HTTPException(status_code=401, detail="Invalid or expired token"),
    )
    assert resp.status_code == 401, resp.text


def test_unknown_user_is_not_granted_admin(admin_app):
    """A new Firebase identity gets the default buyer document, not admin."""
    resp, fake_db = _call(admin_app, None, token_payload={"admin": True})
    assert resp.status_code == 403, resp.text
    # the auto-provisioned document must never carry admin
    assert fake_db.users.inserted, "get_current_user should auto-provision a user"
    assert fake_db.users.inserted[0].get("isAdmin") is False


# ================================================ claim plumbing is gone
def test_get_current_user_no_longer_attaches_a_claim(admin_app):
    """The private claim field must not reappear on the serialized user."""
    doc = _admin_user()
    client, _ = admin_app(doc)

    captured = {}

    app = FastAPI()

    @app.get("/whoami")
    async def whoami(user=Depends(server.get_current_user)):
        captured.update(user)
        return {"ok": True}

    TestClient(app).get("/whoami", headers={"Authorization": "Bearer test-token"})
    assert "_firebase_admin_claim" not in captured
    assert "firebase_admin_claim" not in captured
