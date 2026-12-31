"""Explicit, validated web-origin allow-list for HTTP CORS and Socket.IO.

One list, two consumers. Anything that answers "may this browser origin talk to
us" reads ``resolve_allowed_origins()``, so the HTTP API and the real-time socket
cannot drift apart.

Validation is structural, not string matching: every candidate is parsed with
``urllib.parse.urlsplit`` and then checked field by field. An origin is accepted
only when it is

  * an absolute ``http`` or ``https`` URL (never protocol relative),
  * carrying no userinfo, no path beyond an optional ``/``, no query, no
    fragment and no wildcard,
  * naming a syntactically valid host (DNS name, IPv4 address or bracketed IPv6
    literal) and, when present, a port inside 1-65535;

and it is returned canonicalised: lowercase scheme and host, default port
dropped (``:443`` for https, ``:80`` for http), trailing slash removed.

``CORS_ORIGINS`` (comma separated) remains the configuration mechanism and is
authoritative whenever it yields at least one valid origin. Rejected entries are
logged with an ASCII-only prefix instead of failing silently, and if nothing
usable remains the explicit safe defaults are returned. The result is never
empty and never ``*``, because ``allow_credentials=True`` makes a wildcard
invalid per the CORS spec.

To allow a new origin (for example one Vercel Preview deployment), either add the
exact origin to ``DEFAULT_ALLOWED_ORIGINS`` or list it in ``CORS_ORIGINS``.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
from typing import Iterable, List, Mapping, Optional
from urllib.parse import urlsplit

logger = logging.getLogger("server")

# Production, preview and development origins. These are deliberately exact URLs:
# a Vercel Preview is allowed only when that precise host is named here or in
# CORS_ORIGINS.
DEFAULT_ALLOWED_ORIGINS: List[str] = [
    # UdyogConnect production
    "https://www.udyogconnect.in",
    "https://udyogconnect.in",
    # MidConnect legacy production
    "https://midconnect-ten.vercel.app",
    "https://midconnect.vercel.app",
    "https://midconnect.onrender.com",
    # Vercel preview deployments (exact URLs, never a pattern)
    "https://midconnect-git-main.vercel.app",
    "https://midconnect-git-main-daulatmulgaonkargmailcoms-projects.vercel.app",
    "https://midconnect-e2kzxlgcq-daulatmulgaonkargmailcoms-projects.vercel.app",
    # Local development
    "http://localhost:3000",
    "http://localhost:3001",
    "http://localhost:8001",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:3001",
    # Emergent preview URLs
    "https://app.emergent.sh",
    "https://seo-scaling-hub.preview.emergentagent.com",
]

ALLOWED_SCHEMES = ("http", "https")

# Port that is implied by each scheme and therefore dropped from the canonical
# form, so "https://a.example:443" and "https://a.example" cannot both appear.
DEFAULT_PORTS = {"http": 80, "https": 443}

# A DNS label: alphanumeric, optionally hyphenated internally. Hosts are matched
# after lowercasing by urlsplit.
_LABEL_RE = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_IPV4_RE = re.compile(r"^(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
                      r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$")


def _valid_host(hostname: str) -> bool:
    """True when ``hostname`` is a DNS name, an IPv4 address or an IPv6 literal."""
    if not hostname:
        return False
    if ":" in hostname:  # urlsplit strips the brackets from an IPv6 literal
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return False
        return True
    if _IPV4_RE.match(hostname):
        return True
    labels = hostname.split(".")
    if len(labels) < 1 or any(not _LABEL_RE.match(label) for label in labels):
        return False
    # A single-label host is only accepted for the loopback name, so that
    # "https://intranet" style typos are not silently trusted.
    if len(labels) == 1:
        return hostname == "localhost"
    return True


def normalize_origin(raw: str) -> Optional[str]:
    """Return the canonical form of ``raw``, or ``None`` when it must be rejected.

    A wildcard of any shape is rejected: ``*``, ``https://*.vercel.app``,
    ``https://*vercel.app`` and ``https://midconnect-*.vercel.app`` are all
    patterns, not origins.
    """
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    if "*" in value:
        return None
    # Any internal whitespace (or control character) means a malformed or
    # injected value, not an origin.
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    if "\\" in value:
        return None
    # No valid origin carries a query, a fragment or a template placeholder.
    if "?" in value or "#" in value:
        return None
    # Protocol relative ("//host") and scheme-less values are not origins.
    if value.startswith("//") or "://" not in value:
        return None

    try:
        parts = urlsplit(value)
    except ValueError:
        return None

    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        return None

    # Userinfo ("user:[credential redacted]@host") has no place in an origin.
    if "@" in parts.netloc:
        return None
    if parts.username is not None or parts.password is not None:
        return None

    hostname = parts.hostname
    if not hostname:
        return None
    hostname = hostname.lower()

    # Distinguish "no port" from "empty port": urlsplit drops ":443" into .port
    # but accepts a trailing colon without complaint.
    authority = parts.netloc
    if authority.endswith(":"):
        return None
    try:
        port = parts.port
    except ValueError:  # out of range, non-numeric, or "host:1:2"
        return None
    if port is not None and not 1 <= port <= 65535:
        return None

    if not _valid_host(hostname):
        return None

    # Only an empty path or a single trailing slash is allowed.
    if parts.path not in ("", "/"):
        return None
    if parts.query or parts.fragment:
        return None

    if port is None or port == DEFAULT_PORTS[scheme]:
        port_suffix = ""
    else:
        port_suffix = f":{port}"

    host_display = f"[{hostname}]" if ":" in hostname else hostname
    return f"{scheme}://{host_display}{port_suffix}"


def _split(raw: str) -> Iterable[str]:
    for chunk in (raw or "").split(","):
        if chunk.strip():
            yield chunk


def resolve_allowed_origins(
    env: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """The one allow-list both CORSMiddleware and Socket.IO must use.

    ``env`` defaults to ``os.environ``. ``CORS_ORIGINS`` is authoritative when it
    yields at least one valid origin; otherwise the safe defaults are returned.
    """
    source = os.environ if env is None else env
    raw = (source.get("CORS_ORIGINS") or "").strip()
    if not raw:
        return list(DEFAULT_ALLOWED_ORIGINS)

    accepted: List[str] = []
    rejected: List[str] = []
    seen = set()
    for chunk in _split(raw):
        normalized = normalize_origin(chunk)
        if normalized is None:
            rejected.append(chunk.strip())
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        accepted.append(normalized)

    for entry in rejected:
        logger.warning(
            "[CORS] CORS_ORIGINS entry %r is not an exact http(s) origin and was "
            "ignored (wildcards would allow every subdomain)",
            entry,
        )

    if not accepted:
        logger.error(
            "[CORS] CORS_ORIGINS=%r produced no usable origin; falling back to "
            "the explicit safe default allow-list",
            raw,
        )
        return list(DEFAULT_ALLOWED_ORIGINS)

    return accepted
