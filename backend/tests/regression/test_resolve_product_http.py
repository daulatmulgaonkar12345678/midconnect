"""
GET /api/enterprise/resolve/product/{identifier} — direct HTTP publication tests.

Boots the REAL server.py as a uvicorn subprocess against the disposable MongoDB
(PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME; skips only when unset). A real
server process has one event loop, so DB-backed routes work over true HTTP.

Each hidden case must return the same 404 as an unknown identifier and must not
leak seoTitle / seoDescription / name / slug in the body.
"""
import asyncio
import os
import socket
import subprocess
import sys
import time
import uuid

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

ROUTE = "/api/enterprise/resolve/product"
SEO_TITLE = "Secret SEO Title Sentinel"
SEO_DESC = "Secret SEO Description Sentinel"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope="module")
def base_url():
    validate_test_target(URL, DB_NAME)
    port = _free_port()
    env = dict(os.environ)
    env["MONGO_URL"] = URL
    env["DB_NAME"] = DB_NAME
    env["ENVIRONMENT"] = "test"
    err_path = os.path.join(os.environ.get("TEMP", "."), "midconnect-resolve-uvicorn.err.log")
    with open(err_path, "w", encoding="utf-8") as err_file:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1",
             "--port", str(port), "--log-level", "warning"],
            cwd=_BACKEND, env=env, stdout=subprocess.DEVNULL, stderr=err_file,
        )
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 60
        try:
            import requests
            ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"uvicorn exited early with code {proc.returncode}; see {err_path}")
                try:
                    if requests.get(f"{base}/api/health", timeout=2).status_code == 200:
                        ready = True
                        break
                except requests.RequestException:
                    pass
                time.sleep(0.5)
            if not ready:
                raise RuntimeError(f"uvicorn not healthy within 60s; see {err_path}")
            yield base
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


def _run(coro):
    return asyncio.run(coro)


async def _motor():
    from motor.motor_asyncio import AsyncIOMotorClient
    return AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)


def _seed_case(tag: str, *, product_overrides: dict, with_seller: bool, seller_gst_ok: bool = True):
    """Insert one product (+ optional seller listing). Returns (product_id, slug)."""
    pid = ObjectId()
    slug = f"{tag}-motor-supplier-india"
    # Category-version gate: an existing category with integer seoVersion and a matching stamp.
    category_id = ObjectId()
    product = {
        "_id": pid,
        "tag": tag,
        "name": f"Motor {tag}",
        "slug": slug,
        "isActive": True,
        "seoValidationStatus": "APPROVED",
        "seoTitle": SEO_TITLE,
        "seoDescription": SEO_DESC,
        "categoryId": category_id,
        "seoCategoryVersion": 1,
    }
    product.update(product_overrides)
    docs = {
        "categories": [{"_id": category_id, "tag": tag, "name": "Motors", "seoVersion": 1}],
        "products": [product],
        "users": [],
        "sellerListings": [],
    }
    if with_seller:
        seller_id = ObjectId()
        gst = ({"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True}
               if seller_gst_ok else {"number": None, "status": "unverified", "verified": False})
        # A publicly eligible seller: the nine conditions of
        # services.publication_eligibility.seller_visibility_gates. sellerStatus
        # (approval) is deliberately not one of them.
        docs["users"].append({
            "_id": seller_id, "tag": tag, "roles": ["seller"], "isSeller": True,
            "sellerStatus": "active", "status": "active", "accountStatus": "active",
            "isActive": True, "deletedAt": None, "gst": gst,
        })
        docs["sellerListings"].append({
            "tag": tag, "productId": pid, "sellerId": seller_id,
            "status": "active", "isActive": True, "moq": 1,
            "pricingTiers": [{"minQty": 1, "pricePerUnit": 100}],
        })
    return pid, slug, docs


@pytest.fixture
def seed(base_url):
    """Insert cases for one test and delete only this tag's documents afterward."""
    created = []

    def make(tag_prefix: str, **kwargs):
        tag = f"{tag_prefix}-" + uuid.uuid4().hex[:8]
        pid, slug, docs = _seed_case(tag, **kwargs)
        created.append(tag)

        async def insert():
            c = await _motor()
            try:
                for coll, items in docs.items():
                    if items:
                        await c[DB_NAME][coll].insert_many(items)
            finally:
                c.close()

        _run(insert())
        return {"id": str(pid), "slug": slug, "tag": tag}

    yield make

    async def cleanup():
        c = await _motor()
        try:
            for tag in created:
                for coll in ("categories", "products", "users", "sellerListings"):
                    await c[DB_NAME][coll].delete_many({"tag": tag})
        finally:
            c.close()

    _run(cleanup())


def _assert_hidden(resp):
    """A hidden product is indistinguishable from an unknown one, with no metadata."""
    assert resp.status_code == 404, resp.text
    assert SEO_TITLE not in resp.text
    assert SEO_DESC not in resp.text
    assert "seoTitle" not in resp.text
    assert "seoDescription" not in resp.text


def test_approved_with_eligible_seller_returns_seo_payload(base_url, seed):
    import requests
    p = seed("rpvis", product_overrides={}, with_seller=True)
    resp = requests.get(f"{base_url}{ROUTE}/{p['slug']}", timeout=30)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["product"]["_id"] == p["id"]
    assert body["product"]["seoTitle"] == SEO_TITLE
    assert body["product"]["seoDescription"] == SEO_DESC
    assert body["product"]["slug"] == p["slug"]
    assert set(body.keys()) == {"product", "redirect"}
    assert body["redirect"]["needed"] is False
    assert body["redirect"]["canonicalUrl"] == f"https://udyogconnect.in/products/{p['slug']}"


def test_pending_product_with_eligible_seller_is_visible(base_url, seed):
    """SEO approval is not a visibility condition: the payload is served."""
    import requests
    p = seed("rppend", product_overrides={"seoValidationStatus": "PENDING"}, with_seller=True)
    resp = requests.get(f"{base_url}{ROUTE}/{p['slug']}", timeout=30)
    assert resp.status_code == 200, resp.text
    assert resp.json()["product"]["seoTitle"] == SEO_TITLE


def test_rejected_product_with_eligible_seller_is_visible(base_url, seed):
    """A rejected SEO approval is not a visibility condition either."""
    import requests
    p = seed("rprej", product_overrides={"seoValidationStatus": "REJECTED"}, with_seller=True)
    resp = requests.get(f"{base_url}{ROUTE}/{p['slug']}", timeout=30)
    assert resp.status_code == 200, resp.text
    assert resp.json()["product"]["seoTitle"] == SEO_TITLE


def test_deleted_product_is_hidden(base_url, seed):
    import requests
    p = seed("rpdel", product_overrides={"isDeleted": True}, with_seller=True)
    _assert_hidden(requests.get(f"{base_url}{ROUTE}/{p['slug']}", timeout=30))


def test_soft_deleted_by_timestamp_is_hidden(base_url, seed):
    import requests
    p = seed("rpdelts", product_overrides={"deletedAt": "2026-01-01T00:00:00Z"}, with_seller=True)
    _assert_hidden(requests.get(f"{base_url}{ROUTE}/{p['slug']}", timeout=30))


def test_inactive_product_with_eligible_seller_is_visible(base_url, seed):
    """An inactive-but-published product is shown: the listing decides, not isActive."""
    import requests
    p = seed("rpina", product_overrides={"isActive": False}, with_seller=True)
    resp = requests.get(f"{base_url}{ROUTE}/{p['slug']}", timeout=30)
    assert resp.status_code == 200, resp.text
    assert resp.json()["product"]["seoTitle"] == SEO_TITLE


def test_approved_without_eligible_seller_is_hidden(base_url, seed):
    """Approved product with no eligible supply must not expose SEO text."""
    import requests
    p = seed("rpnosup", product_overrides={}, with_seller=False)
    _assert_hidden(requests.get(f"{base_url}{ROUTE}/{p['slug']}", timeout=30))


def test_approved_with_unverified_gst_seller_is_hidden(base_url, seed):
    import requests
    p = seed("rpgst", product_overrides={}, with_seller=True, seller_gst_ok=False)
    _assert_hidden(requests.get(f"{base_url}{ROUTE}/{p['slug']}", timeout=30))


def test_unknown_identifier_is_404(base_url):
    import requests
    resp = requests.get(f"{base_url}{ROUTE}/no-such-product-{uuid.uuid4().hex}", timeout=30)
    assert resp.status_code == 404
