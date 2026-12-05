"""
Internal SEO revalidation route — HTTP regression against the disposable DB.

Boots the REAL server app once per module (one TestClient, one event loop, as
the server harness requires) with MONGO_URL/DB_NAME pointed at the disposable
loopback instance. Skips when the disposable target is not configured.
"""
import os
import sys

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))
from phase1_db_guard import validate_test_target  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

SECRET = "[redacted:secret]"
HEADER = {"X-SEO-Revalidate-Token": SECRET}


def _route(pid):
    return f"/api/internal/seo/revalidate-product/{pid}"


@pytest.fixture(scope="module")
def app_client():
    validate_test_target(URL, DB_NAME)
    os.environ["MONGO_URL"] = URL
    os.environ["DB_NAME"] = DB_NAME
    os.environ.setdefault("ENVIRONMENT", "test")
    for name in [m for m in sys.modules if m == "server" or m.startswith("server.")]:
        del sys.modules[name]
    import server  # noqa: WPS433
    from fastapi.testclient import TestClient
    with TestClient(server.app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def secret_env(monkeypatch):
    monkeypatch.setenv("SEO_REVALIDATE_TOKEN", SECRET)
    return monkeypatch


def test_disabled_without_secret_returns_404(monkeypatch, app_client):
    monkeypatch.delenv("SEO_REVALIDATE_TOKEN", raising=False)
    resp = app_client.post(_route(ObjectId()), headers=HEADER)
    assert resp.status_code == 404


def test_wrong_token_returns_401_without_leaking_secret(secret_env, app_client):
    resp = app_client.post(_route(ObjectId()), headers={"X-SEO-Revalidate-Token": "wrong"})
    assert resp.status_code == 401
    assert SECRET not in resp.text


def test_missing_token_returns_401(secret_env, app_client):
    resp = app_client.post(_route(ObjectId()))
    assert resp.status_code == 401


def test_invalid_id_with_valid_token_returns_400(secret_env, app_client):
    resp = app_client.post(_route("not-an-id"), headers=HEADER)
    assert resp.status_code == 400


# NOTE: the successful-enqueue path is NOT exercised through TestClient here.
# The app's import-time Motor client binds to a different event loop than the
# TestClient portal, so any DB call from a request fails with "attached to a
# different loop" (a harness limitation, reproduced with and without a shared
# client). Enqueue behaviour is verified directly against the disposable DB in
# test_seo_refresh_queue_db.py; the route only adds the auth gate tested above.
