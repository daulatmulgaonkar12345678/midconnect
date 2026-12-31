"""Regression tests: one validated origin allow-list for HTTP CORS and Socket.IO.

These drive the REAL objects the application serves with:

  * HTTP  -> ``server._fastapi_app.user_middleware`` (the constructed
            CORSMiddleware and the keyword arguments it was given);
  * socket -> ``server.sio.eio`` (the Engine.IO server that validates the
            ``Origin`` header on every handshake).

Nothing here reads source text, so a list that is correct as a string but not
wired into the middleware cannot pass. Importing ``server`` follows the existing
regression pattern (see ``test_platform_admin_db_only_auth.py``): the Motor client
is constructed lazily and never dialled, and no test in this file performs a
database operation.
"""
import logging
import os
import pathlib
import sys

import pytest

# The backend package root (``backend/``), so ``server`` and ``web_origins`` are
# importable when this file is run from the repository root without PYTHONPATH:
#     python -m pytest backend/tests/regression/test_web_origin_allowlist.py -q
_BACKEND_DIR = pathlib.Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# server.py builds its routers at import time and needs a Mongo URL to construct
# a lazy Motor client. No connection is opened and this database is never used.
os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27117")
os.environ.setdefault("DB_NAME", "midconnect_origins_never_used")

import server  # noqa: E402  (import after sys.path and the environment are set)
import web_origins  # noqa: E402
from starlette.middleware.cors import CORSMiddleware  # noqa: E402


# --------------------------------------------------------------------- helpers

def _cors_middleware():
    for middleware in server._fastapi_app.user_middleware:
        if middleware.cls is CORSMiddleware:
            return middleware
    raise AssertionError("CORSMiddleware is not installed on the FastAPI app")


def http_origins():
    """The exact origins the HTTP middleware was constructed with."""
    return list(_cors_middleware().kwargs["allow_origins"])


def socket_origins():
    """The exact origins Engine.IO validates each handshake against."""
    return list(server.sio.eio.cors_allowed_origins)


PRODUCTION_ORIGINS = (
    "https://udyogconnect.in",
    "https://www.udyogconnect.in",
    "https://midconnect-ten.vercel.app",
    "https://midconnect.vercel.app",
    "https://midconnect.onrender.com",
)

LOCAL_ORIGINS = (
    "http://localhost:3000",
    "http://localhost:3001",
    "http://localhost:8001",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:3001",
)

EXISTING_PREVIEW_ORIGINS = (
    "https://midconnect-git-main.vercel.app",
    "https://midconnect-git-main-daulatmulgaonkargmailcoms-projects.vercel.app",
    "https://midconnect-e2kzxlgcq-daulatmulgaonkargmailcoms-projects.vercel.app",
)

APPROVED_PREVIEW = "https://udyogconnect-git-feature-cors-team.vercel.app"

UNAPPROVED_PREVIEWS = (
    "https://udyogconnect-git-somebody-else.vercel.app",
    "https://udyogconnect-abc123deploy.vercel.app",
    "https://midconnect-zzz9.vercel.app",
)


# ----------------------------------------------------------------- production

@pytest.mark.parametrize("origin", PRODUCTION_ORIGINS)
def test_production_origin_allowed_by_http_and_socket(origin):
    assert origin in http_origins()
    assert origin in socket_origins()


@pytest.mark.parametrize("origin", EXISTING_PREVIEW_ORIGINS)
def test_existing_preview_origin_allowed_by_http_and_socket(origin):
    assert origin in http_origins()
    assert origin in socket_origins()


def test_default_allowlist_is_the_documented_fifteen():
    assert len(web_origins.DEFAULT_ALLOWED_ORIGINS) == 15
    assert sorted(web_origins.DEFAULT_ALLOWED_ORIGINS) == sorted(http_origins())


# ------------------------------------------------------------------ localhost

@pytest.mark.parametrize("origin", LOCAL_ORIGINS)
def test_localhost_origin_allowed_by_http_and_socket(origin):
    assert origin in http_origins()
    assert origin in socket_origins()


# ------------------------------------------------ preview origins (approved)

def test_approved_preview_origin_can_be_configured():
    resolved = server.get_allowed_origins(
        {"CORS_ORIGINS": f"https://udyogconnect.in,{APPROVED_PREVIEW}"}
    )
    assert APPROVED_PREVIEW in resolved
    assert "https://udyogconnect.in" in resolved


def test_approved_preview_origin_is_valid_as_a_bare_origin():
    assert web_origins.normalize_origin(APPROVED_PREVIEW) == APPROVED_PREVIEW


# ------------------------------------------------ preview origins (rejected)

@pytest.mark.parametrize("origin", UNAPPROVED_PREVIEWS)
def test_unapproved_preview_origin_is_not_allowed(origin):
    assert origin not in http_origins()
    assert origin not in socket_origins()
    assert origin not in web_origins.DEFAULT_ALLOWED_ORIGINS


def test_unapproved_preview_origin_is_rejected_even_when_sibling_is_approved():
    resolved = server.get_allowed_origins({"CORS_ORIGINS": APPROVED_PREVIEW})
    assert APPROVED_PREVIEW in resolved
    for origin in UNAPPROVED_PREVIEWS:
        assert origin not in resolved


# ----------------------------------------------------------- wildcard rejection

@pytest.mark.parametrize(
    "wildcard",
    [
        "*",
        "https://*.vercel.app",
        "https://*vercel.app",
        "https://midconnect-*.vercel.app",
    ],
)
def test_wildcard_origin_is_rejected(wildcard):
    assert web_origins.normalize_origin(wildcard) is None


@pytest.mark.parametrize(
    "wildcard",
    [
        "*",
        "https://*.vercel.app",
        "https://*vercel.app",
        "https://midconnect-*.vercel.app",
    ],
)
def test_wildcard_configuration_falls_back_to_safe_defaults(wildcard):
    resolved = server.get_allowed_origins({"CORS_ORIGINS": wildcard})
    assert "*" not in resolved
    assert resolved == list(web_origins.DEFAULT_ALLOWED_ORIGINS)


def test_wildcard_is_dropped_while_valid_origins_survive():
    resolved = server.get_allowed_origins(
        {"CORS_ORIGINS": "https://udyogconnect.in,https://*.vercel.app"}
    )
    assert resolved == ["https://udyogconnect.in"]


def test_running_app_contains_no_wildcard_origin():
    for origin in http_origins() + socket_origins():
        assert "*" not in origin


def test_cors_origins_list_never_resolves_to_star():
    assert server.get_allowed_origins({"CORS_ORIGINS": "*"}) != ["*"]


# ------------------------------------------------------- normalization rules

@pytest.mark.parametrize(
    "raw,expected",
    [
        # Accepted, canonicalised
        ("  https://udyogconnect.in  ", "https://udyogconnect.in"),
        ("https://udyogconnect.in/", "https://udyogconnect.in"),
        ("https://UDYOGCONNECT.IN", "https://udyogconnect.in"),
        ("HTTPS://UdyogConnect.In/", "https://udyogconnect.in"),
        ("http://localhost:3000", "http://localhost:3000"),
        ("http://LOCALHOST:8001", "http://localhost:8001"),
        ("http://localhost:8001/", "http://localhost:8001"),
        ("http://127.0.0.1:3001", "http://127.0.0.1:3001"),
        ("http://[::1]:3000", "http://[::1]:3000"),
        ("https://a.example:8443", "https://a.example:8443"),
        ("https://a.example/path", None),
    ],
)
def test_normalize_origin_accepted_forms(raw, expected):
    assert web_origins.normalize_origin(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        # Wildcards (any shape)
        "*",
        "https://*.vercel.app",
        "https://*vercel.app",
        "https://midconnect-*.vercel.app",
        "https://a.example/*",
    ],
)
def test_normalize_origin_rejects_wildcards(raw):
    assert web_origins.normalize_origin(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "udyogconnect.in",              # missing scheme
        "//udyogconnect.in",            # protocol relative
        "//a.example:3000",
        "",                              # empty
        "   ",                           # whitespace only
        "https://",                      # scheme only, no host
        "https://:443",                  # port but no host
        "http:/a.example",               # single slash after scheme
    ],
)
def test_normalize_origin_rejects_scheme_and_host_omissions(raw):
    assert web_origins.normalize_origin(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "https://user:[redacted:password]@a.example",
        "https://user@a.example",
        "https://@a.example",
        "https://:pw@a.example",
    ],
)
def test_normalize_origin_rejects_credentials(raw):
    assert web_origins.normalize_origin(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "https://a.example/path",
        "https://a.example//",
        "https://a.example/api",
        "https://a.example/.",
        "https://a.example/%2e%2e/",
    ],
)
def test_normalize_origin_rejects_paths_beyond_trailing_slash(raw):
    assert web_origins.normalize_origin(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "https://a.example?x=1",
        "https://a.example/?x=1",
        "https://a.example#fragment",
        "https://a.example/#fragment",
        "https://a.example?",
        "https://a.example#",
    ],
)
def test_normalize_origin_rejects_query_and_fragment(raw):
    assert web_origins.normalize_origin(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "https://a.example:",         # empty port
        "https://a.example:0",        # port zero
        "https://a.example:65536",    # out of range
        "https://a.example:99999",
        "https://a.example:-1",
        "https://a.example:abc",      # non numeric
        "https://a.example:1:2",      # repeated port separator
        "https://a.example:443:443",
    ],
)
def test_normalize_origin_rejects_invalid_ports(raw):
    assert web_origins.normalize_origin(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "https://a..b",               # empty label
        "https://a_b.example",        # underscore not valid in a hostname
        "https://-a.example",         # leading hyphen
        "https://a-.example",         # trailing hyphen
        "https://intranet",           # single label that is not localhost
        "https://a.example\\c",      # backslash
        "https://a example.com",      # internal space
        "https://a.exa\tmple.com",   # internal tab
        "https://[::1",               # unterminated IPv6 literal
        "ftp://a.example",            # unsupported scheme
        "javascript://a.example",
    ],
)
def test_normalize_origin_rejects_malformed_authorities(raw):
    assert web_origins.normalize_origin(raw) is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://a.example:443", "https://a.example"),
        ("https://a.example:0443", "https://a.example"),
        ("http://a.example:80", "http://a.example"),
        ("http://a.example:443", "http://a.example:443"),
        ("https://a.example:80", "https://a.example:80"),
        ("https://a.example:8443", "https://a.example:8443"),
        ("http://127.0.0.1:80", "http://127.0.0.1"),
    ],
)
def test_normalize_origin_normalizes_default_ports_consistently(raw, expected):
    assert web_origins.normalize_origin(raw) == expected


def test_default_port_and_bare_host_deduplicate_to_one_entry():
    resolved = server.get_allowed_origins(
        {"CORS_ORIGINS": "https://a.example:443,https://A.EXAMPLE/,https://a.example"}
    )
    assert resolved == ["https://a.example"]


def test_hostname_case_is_normalized_so_case_variants_deduplicate():
    resolved = server.get_allowed_origins(
        {"CORS_ORIGINS": "HTTPS://A.EXAMPLE,https://a.example"}
    )
    assert resolved == ["https://a.example"]


def test_every_default_origin_is_canonical_already():
    for origin in web_origins.DEFAULT_ALLOWED_ORIGINS:
        assert web_origins.normalize_origin(origin) == origin


def test_cors_origins_parsing_trims_and_deduplicates():
    resolved = server.get_allowed_origins(
        {"CORS_ORIGINS": " https://a.example , https://b.example/ , https://a.example "}
    )
    assert resolved == ["https://a.example", "https://b.example"]


def test_missing_cors_origins_uses_defaults():
    assert server.get_allowed_origins({}) == list(web_origins.DEFAULT_ALLOWED_ORIGINS)


def test_cors_origins_with_only_invalid_entries_uses_defaults():
    assert server.get_allowed_origins(
        {"CORS_ORIGINS": "udyogconnect.in, not-an-origin"}
    ) == list(web_origins.DEFAULT_ALLOWED_ORIGINS)


def test_log_prefixes_are_ascii_only():
    """Warnings and errors must survive a cp1252 console without mojibake."""
    source = pathlib.Path(web_origins.__file__).read_text(encoding="utf-8")
    for line in source.splitlines():
        if "logger.warning(" in line or "logger.error(" in line:
            assert line.isascii(), f"non-ASCII log prefix: {line.strip()}"
    assert "[CORS]" in source


# ------------------------------------------------------------- HTTP/socket parity

def test_http_and_socket_origin_lists_are_identical():
    assert http_origins() == socket_origins()


def test_socket_never_allows_more_than_http():
    assert set(socket_origins()) <= set(http_origins())


def test_get_cors_origins_matches_the_wired_http_list():
    assert server.get_cors_origins() == http_origins()


def test_get_cors_origins_returns_a_copy():
    first = server.get_cors_origins()
    first.append("https://evil.example")
    assert "https://evil.example" not in server.get_cors_origins()
    assert "https://evil.example" not in http_origins()


# ------------------------------------------- unchanged middleware behaviour

def test_cors_credentials_methods_and_headers_unchanged():
    kwargs = _cors_middleware().kwargs
    assert kwargs["allow_credentials"] is True
    assert kwargs["allow_methods"] == ["*"]
    assert kwargs["allow_headers"] == ["*"]
    assert kwargs["expose_headers"] == ["X-Request-ID"]


def test_socket_options_unchanged():
    assert server.sio.eio.cors_credentials is True
    assert server.sio.eio.async_mode == "asgi"
    # engineio converts ``logger=False`` into a disabled (ERROR-level) logger
    # rather than storing False, so the real invariant is that debug logging
    # stays off and both transports remain enabled.
    assert server.sio.eio.logger.getEffectiveLevel() >= logging.ERROR
    assert server.sio.logger.getEffectiveLevel() >= logging.ERROR
    assert server.sio.eio.transports == ["polling", "websocket"]


def test_socket_path_and_asgi_wrapper_unchanged():
    assert server.app.engineio_path == "/api/socket.io/"
    assert server._fastapi_app is not None
    assert server._fastapi_app is not server.app


def test_authentication_is_still_wired():
    """Guard against a refactor that silently drops the auth dependency."""
    assert callable(server.verify_firebase_token)
    assert callable(server.get_current_user)


# ----------------------------------------- end-to-end through the real ASGI app

@pytest.fixture(scope="module")
def client():
    """Real ASGI app: Socket.IO wrapper in front, FastAPI behind."""
    from fastapi.testclient import TestClient

    return TestClient(server.app)


@pytest.mark.parametrize("origin", ("https://udyogconnect.in", "http://localhost:8001"))
def test_http_response_echoes_an_allowed_origin(client, origin):
    response = client.get("/health", headers={"Origin": origin})
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == origin


@pytest.mark.parametrize(
    "origin", ("https://evil.example",) + UNAPPROVED_PREVIEWS
)
def test_http_response_withholds_the_header_for_an_unlisted_origin(client, origin):
    response = client.get("/health", headers={"Origin": origin})
    assert response.headers.get("access-control-allow-origin") is None


def test_preflight_succeeds_for_an_allowed_origin_and_carries_credentials(client):
    response = client.options(
        "/api/health",
        headers={
            "Origin": "https://udyogconnect.in",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "https://udyogconnect.in"
    assert response.headers.get("access-control-allow-credentials") == "true"


def test_preflight_is_refused_for_an_unlisted_origin(client):
    response = client.options(
        "/api/health",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.status_code == 400
    assert response.headers.get("access-control-allow-origin") is None


@pytest.mark.parametrize("origin", ("https://udyogconnect.in", "http://localhost:8001"))
def test_socket_handshake_accepts_an_allowed_origin(client, origin):
    response = client.get(
        "/api/socket.io/?EIO=4&transport=polling", headers={"Origin": origin}
    )
    assert response.status_code == 200


@pytest.mark.parametrize(
    "origin", ("https://evil.example",) + UNAPPROVED_PREVIEWS
)
def test_socket_handshake_refuses_an_unlisted_origin(client, origin):
    response = client.get(
        "/api/socket.io/?EIO=4&transport=polling", headers={"Origin": origin}
    )
    assert response.status_code == 400
    assert "not an accepted origin" in response.text
