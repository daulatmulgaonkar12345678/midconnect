"""
Structured-data asset regression test (no database, no network).

Every `logo` / `image` URL that the application emits in JSON-LD must point to
an asset that actually exists under frontend/public. A reference to a missing
file is an invalid structured-data property, so it fails here.

Static source scan: it reads the emitter files and extracts the asset paths.
"""
import os
import re

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_ROOT = os.path.abspath(os.path.join(_BACKEND, ".."))
_PUBLIC = os.path.join(_ROOT, "frontend", "public")

# Files that emit Organization / Product / Collection JSON-LD.
EMITTER_FILES = [
    os.path.join(_BACKEND, "services", "seo_service.py"),
    os.path.join(_BACKEND, "services", "city_seo_service.py"),
    os.path.join(_ROOT, "frontend", "src", "app", "products", "[slug]", "(main)", "layout.tsx"),
    os.path.join(_ROOT, "frontend", "src", "components", "ProductSEO.tsx"),
    os.path.join(_ROOT, "frontend", "src", "lib", "cityPageRenderer.tsx"),
]

# Matches "logo": "<...>" / logo: `<...>` where the value is a site-root asset,
# built from SITE_URL / cls.SITE_URL. Captures the path after the origin.
_LOGO_RE = re.compile(r"""["']?logo["']?\s*:\s*[`"'f]+[^`"'\n]*?/([A-Za-z0-9_\-./]+\.(?:png|jpg|jpeg|svg|webp|ico))""")


def _referenced_logo_paths():
    found = []
    for path in EMITTER_FILES:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for match in _LOGO_RE.finditer(fh.read()):
                found.append((os.path.relpath(path, _ROOT), match.group(1)))
    return found


def test_emitter_files_exist():
    for path in EMITTER_FILES:
        assert os.path.isfile(path), f"emitter missing: {path}"


def test_every_logo_reference_resolves_to_a_public_asset():
    refs = _referenced_logo_paths()
    missing = [
        (src, ref)
        for src, ref in refs
        if not os.path.isfile(os.path.join(_PUBLIC, ref))
    ]
    assert not missing, f"structured data references missing assets: {missing}"


def test_no_logo_property_references_unavailable_file():
    # Guard the specific regression: /logo.png was referenced but never shipped.
    assert not os.path.isfile(os.path.join(_PUBLIC, "logo.png"))
    for path in EMITTER_FILES:
        with open(path, encoding="utf-8", errors="replace") as fh:
            assert "/logo.png" not in fh.read(), f"{path} still references /logo.png"
