"""
Frontend cache purge notifier — regression (no database, real local HTTP).

Runs the REAL seo_cache_invalidation.purge_product against a local HTTP server
that records what it receives. Verifies:
  * a confirmed purge sends exactly the product's own tags,
  * a non-200 or transport failure raises InvalidationError (retryable),
  * the secret is sent only as a header, never in the body or logs,
  * unset configuration skips cleanly without any network call.
"""

import asyncio
import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from services import seo_cache_invalidation as inv

PRODUCT_ID = "6a44cd478b430643bfad1873"
OTHER_ID = "6a44cd478b430643bfad1874"
SECRET = "unit-test-revalidate-secret-value"


class _Recorder(BaseHTTPRequestHandler):
    status = 200
    received = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        _Recorder.received.append({
            "path": self.path,
            "secret": self.headers.get("x-revalidate-secret"),
            "body": body,
        })
        self.send_response(_Recorder.status)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"revalidated":1}')

    def log_message(self, *args):  # silence test output
        return


@pytest.fixture()
def server(monkeypatch):
    _Recorder.received = []
    _Recorder.status = 200
    httpd = HTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv(inv.URL_ENV, f"http://127.0.0.1:{httpd.server_port}/internal/revalidate-tags")
    monkeypatch.setenv(inv.SECRET_ENV, SECRET)
    yield _Recorder
    httpd.shutdown()
    httpd.server_close()


def test_product_tags_are_scoped_to_one_product():
    tags = inv.product_tags(PRODUCT_ID, "vfd-supplier-india")
    assert tags == [f"product:{PRODUCT_ID}", "productSlug:vfd-supplier-india"]
    assert all(OTHER_ID not in t for t in tags)


def test_product_tags_without_slug_send_only_the_id_tag():
    assert inv.product_tags(PRODUCT_ID, None) == [f"product:{PRODUCT_ID}"]


def test_confirmed_purge_sends_only_this_products_tags(server):
    status = asyncio.run(inv.purge_product(PRODUCT_ID, "vfd-supplier-india"))
    assert status == inv.STATUS_PURGED
    assert len(server.received) == 1
    sent = json.loads(server.received[0]["body"])
    assert sent == {"tags": [f"product:{PRODUCT_ID}", "productSlug:vfd-supplier-india"]}
    assert OTHER_ID not in server.received[0]["body"]


def test_secret_travels_only_in_the_header_never_in_the_body(server):
    asyncio.run(inv.purge_product(PRODUCT_ID, "vfd-supplier-india"))
    assert server.received[0]["secret"] == SECRET
    assert SECRET not in server.received[0]["body"]


def test_frontend_refusal_is_retryable_and_observable(server):
    server.status = 401
    with pytest.raises(inv.InvalidationError, match="401"):
        asyncio.run(inv.purge_product(PRODUCT_ID, "vfd-supplier-india"))


def test_transport_failure_is_retryable_and_secret_free(monkeypatch, caplog):
    monkeypatch.setenv(inv.URL_ENV, "http://127.0.0.1:9/unreachable")
    monkeypatch.setenv(inv.SECRET_ENV, SECRET)
    caplog.set_level(logging.DEBUG, logger="seo_cache_invalidation")
    with pytest.raises(inv.InvalidationError):
        asyncio.run(inv.purge_product(PRODUCT_ID, "vfd-supplier-india"))
    assert SECRET not in caplog.text


def test_unconfigured_notifier_skips_without_network(monkeypatch):
    monkeypatch.delenv(inv.URL_ENV, raising=False)
    monkeypatch.delenv(inv.SECRET_ENV, raising=False)
    assert asyncio.run(inv.purge_product(PRODUCT_ID, "x")) == inv.STATUS_SKIPPED


def test_missing_secret_skips_even_with_url_set(monkeypatch):
    monkeypatch.setenv(inv.URL_ENV, "http://127.0.0.1:9/x")
    monkeypatch.delenv(inv.SECRET_ENV, raising=False)
    assert asyncio.run(inv.purge_product(PRODUCT_ID, "x")) == inv.STATUS_SKIPPED
