"""
Centralized publication eligibility for products and seller listings.

One rule, one definition. Every public exposure path (product detail, product
list and search, typeahead, hierarchy, families, variants, sitemap, category and
city pages, storefront, raw-material discovery, supplier counts) derives its
answer from this module; no path may decide visibility on its own.

A product is publicly visible when ALL of the following hold:

  1. the product record exists and is not deleted;
  2. at least one ``sellerListings`` document for the product has
     ``status == "active"`` AND ``isActive == true``; and
  3. the seller behind such a listing passes the nine-condition PUBLIC SELLER
     ELIGIBILITY rule (``seller_visibility_gates``): seller role, GST verified
     and numbered and status verified, active status and account, active and not
     deleted, and no ban/suspension.

One eligible seller is enough: a product with several sellers stays visible
while at least one of them is publicly eligible and has a published listing.

``sellerStatus == "verified"`` is deliberately NOT required - existing seller
records carry legacy or missing values there, and requiring it silently emptied
the public catalogue.

All nine conditions are read in this module and nowhere else.
``public_visibility_seller_projection()`` names the fields a reader must load so
an evaluation cannot fail a condition merely because it did not fetch the field.

``canLogin``, ``profileComplete``, email verification and ``sellerStatus`` are
deliberately absent from the visibility rule: they must never independently hide
an already published product of an otherwise eligible seller.

Authorization is a different question, and this module answers it separately.
``seller_is_publishable`` is the seller-side *authorization* predicate (role,
account lifecycle, approval status, governance blocks and GST) and is what the
publish routes and seller write scopes use. It stays stricter: an unverified or
incomplete seller may create drafts but must never publish publicly.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List

logger = logging.getLogger("publication_eligibility")

# Stored validation value of an SEO approval. Not a visibility condition; the
# SEO status projection reports it and the backfill histogram counts it.
SEO_APPROVED = "APPROVED"
GST_VERIFIED = "verified"  # legacy gst.status value; descriptive only, never authorizes

# ------------------------------------------------------- SEO approval binding
#
# NOT a visibility gate (see the module docstring). The worker stores the
# fingerprint of the text it validated in ``seoValidatedContentVersion`` and the
# fingerprint of the text it stored in ``seoContentVersion``. The helper below
# still compares the two so the admin health report can count approvals that no
# longer describe the stored text; nothing in the public path consults it.
SEO_CONTENT_VERSION_FIELD = "seoContentVersion"
SEO_VALIDATED_CONTENT_VERSION_FIELD = "seoValidatedContentVersion"

# Every field that must be a non-empty string for the binding to hold.
BINDING_REQUIRED_STRINGS = (
    SEO_CONTENT_VERSION_FIELD,
    SEO_VALIDATED_CONTENT_VERSION_FIELD,
)
# Fields that must be equal for the approval to still describe the stored text.
BINDING_EQUALITY = (SEO_VALIDATED_CONTENT_VERSION_FIELD, SEO_CONTENT_VERSION_FIELD)


def _is_non_empty_string(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def seo_approval_binding_ok(product: Dict[str, Any] | None) -> bool:
    """Diagnostic: does the stored approval name the SEO text currently stored?

    Reporting only. An unbound or outdated approval does NOT hide a product.
    """
    if not product:
        return False
    if not all(_is_non_empty_string(product.get(f)) for f in BINDING_REQUIRED_STRINGS):
        return False
    validated, current = BINDING_EQUALITY
    return product.get(validated) == product.get(current)


BINDING_GATE_ENV = "SEO_APPROVAL_BINDING_GATE"
BINDING_GATE_ENFORCE = "enforce"
BINDING_GATE_DISABLED = "disabled"


def seo_binding_gate_enabled() -> bool:
    """Legacy switch of the retired approval-binding gate. Reporting only.

    Kept so deployments that still set ``SEO_APPROVAL_BINDING_GATE`` continue to
    work; no public path branches on it any more, because the binding is not a
    visibility condition.
    """
    value = (os.getenv(BINDING_GATE_ENV) or BINDING_GATE_ENFORCE).strip().lower()
    return value != BINDING_GATE_DISABLED


def seo_approval_binding_expr(field_prefix: str = "") -> Dict[str, Any]:
    """MongoDB ``$expr`` twin of :func:`seo_approval_binding_ok` (reporting only).

    ``$type: "string"`` is required: a bare ``$eq`` would match two missing
    fields (both null) and report an unbound approval as bound.
    """
    prefix = (field_prefix + ".") if field_prefix else ""
    clauses: List[Dict[str, Any]] = [
        {"$eq": [{"$type": "$" + prefix + f}, "string"]} for f in BINDING_REQUIRED_STRINGS
    ]
    clauses.extend(
        {"$gt": ["$" + prefix + f, ""]} for f in BINDING_REQUIRED_STRINGS
    )
    validated, current = BINDING_EQUALITY
    clauses.append({"$eq": ["$" + prefix + validated, "$" + prefix + current]})
    return {"$and": clauses}


# ------------------------------------------------- authorization vocabulary
#
# Used by the seller-side AUTHORIZATION predicate only (publish routes, seller
# write scopes, canPublish hints). Public visibility ignores all of it.
BLOCKED_SELLER_STATUSES = ("suspended", "banned")
# Seller identity for authorization. ``users.roles`` is the authoritative
# representation: the seller API (seller_products.check_seller_role),
# become-seller ($addToSet), seller listings, governance, seller catalog and the
# publication dry-run all identify a seller as ``"seller" in roles``.
SELLER_ROLE = "seller"

# Human-readable statement of the nine PUBLIC SELLER conditions, in the order
# ``seller_visibility_gates`` evaluates them. Only a description: the enforcement
# is ``seller_visibility_gates``, and this tuple must be kept to one entry per
# gate so reporting (publication_decision.health_report) cannot describe a rule
# the code does not apply.
PUBLIC_SELLER_CONDITION_DESCRIPTIONS = (
    'roles contains "seller"',
    "gst.verified is the Boolean true",
    "gst.number is a non-empty string",
    'gst.status == "verified"',
    'status == "active"',
    'accountStatus == "active"',
    "isActive is true",
    "deletedAt is null or missing",
    "isBanned and isSuspended are not true",
)
# users.accountStatus values that may publish. Only "active" is allowed; a
# missing or unknown value fails closed.
ACCOUNT_PUBLISHABLE_STATUSES = ("active",)
ACCOUNT_BLOCKED_STATUSES = ("inactive", "archived", "suspended", "banned", "deleted")
# Authoritative persisted field is users.sellerStatus. Only these values may
# publish; a missing or unknown value fails closed.
PUBLISHABLE_SELLER_STATUSES = ("active", "approved")


# ------------------------------------------------- public product conditions
#
# Condition 1 is the public seller eligibility rule; condition 2 is the product
# having an active published listing; condition 3 is the product record existing
# and not being deleted. All three are checked here - seller below, listing and
# product in their own sections - and no SEO/category flag is read.
def product_visible_filter() -> Dict[str, Any]:
    """The product-level clause of the public policy: not deleted.

    Only the deletion signals are read. ``isActive``, SEO and category fields
    stay out: an inactive-but-published product is shown, and the listed
    listing's own ``status`` / ``isActive`` is what decides that instead. A
    retired lifecycle clause added ``$ne`` matches that let a missing field
    through anyway; this one is explicit.
    """
    return {"isDeleted": {"$ne": True}, "deletedAt": None}


# Kept for direct importers. An empty filter AND-ed with a query is a no-op, so a
# stale import cannot resurrect a retired restriction.
PRODUCT_VISIBLE_FILTER: Dict[str, Any] = product_visible_filter()


# Extra fields some callers want loaded with the product. The deletion flags are
# here because they are gates (``product_failing_gates`` reads them), so no
# projection may omit them; the SEO/display fields are kept because routes
# project through it when they resolve a slug.
PRODUCT_VISIBILITY_PROJECTION: Dict[str, int] = {
    "_id": 1,
    "name": 1,
    "slug": 1,
    "seoTitle": 1,
    "seoDescription": 1,
    "manufacturer": 1,
    "categoryId": 1,
    "isDeleted": 1,
    "deletedAt": 1,
}


def seller_gst_is_verified(seller: Dict[str, Any] | None) -> bool:
    """True only when users.gst.verified is the Boolean True.

    The sole GST signal, and the whole of condition 1. gst.status,
    gst.isVerified, top-level isVerified and string values such as
    "true"/"verified" never authorize.
    """
    gst = (seller or {}).get("gst") or {}
    return gst.get("verified") is True


def seller_has_role(seller: Dict[str, Any] | None) -> bool:
    """AUTHORIZATION: True only when users.roles contains the seller role."""
    roles = (seller or {}).get("roles")
    if not isinstance(roles, (list, tuple)):
        return False
    return SELLER_ROLE in roles


def seller_is_blocked(seller: Dict[str, Any] | None) -> bool:
    """AUTHORIZATION: True when governance has blocked the account.

    Governance writes top-level ``status``; the boolean flags are also honoured.
    A missing seller is NOT blocked (it is missing); callers decide that
    separately, so the two conditions keep distinct exclusion reasons.
    """
    if not seller:
        return False
    if seller.get("status") in BLOCKED_SELLER_STATUSES:
        return True
    if seller.get("isBanned") is True or seller.get("isSuspended") is True:
        return True
    return False


def seller_gst_state(seller: Dict[str, Any] | None) -> str:
    """Classify the GST condition: ok | missing | false | invalid.

    The only authorizing value is the Boolean True (``seller_gst_is_verified``).
    The distinctions are diagnostic: ``missing`` means the field was never
    recorded, ``false`` means an explicit negative, ``invalid`` means a
    non-Boolean value such as the legacy string "verified".
    """
    gst = (seller or {}).get("gst")
    if not isinstance(gst, dict) or "verified" not in gst:
        return "missing"
    value = gst.get("verified")
    if value is True:
        return "ok"
    if value is False:
        return "false"
    return "invalid"


def seller_status_state(seller: Dict[str, Any] | None) -> str:
    """AUTHORIZATION: classify users.sellerStatus.

    ``"verified"`` gets its own state because it is a legacy *GST-style* word that
    must never be read as seller approval.
    """
    value = (seller or {}).get("sellerStatus")
    if value is None or value == "":
        return "missing"
    if value in PUBLISHABLE_SELLER_STATUSES:
        return "ok"
    if value == "verified":
        return "legacyVerified"
    return "notPublishable"


def seller_account_state(seller: Dict[str, Any] | None) -> str:
    """AUTHORIZATION: classify the account lifecycle."""
    if seller is None:
        return "missing"
    if seller.get("accountStatus") not in ACCOUNT_PUBLISHABLE_STATUSES:
        value = seller.get("accountStatus")
        if value is None or value == "":
            return "missing"
        if value in ACCOUNT_BLOCKED_STATUSES:
            return "blocked"
        return "notPublishable"
    if seller.get("isActive") is not True:
        return "inactive"
    return "ok"


# ------------------------------------------------ public visibility: the seller

#: Fields a public seller evaluation reads. Every reader that classifies a seller
#: through this module must load this projection, so no condition can fail merely
#: because the caller forgot to fetch its field.
PUBLIC_VISIBILITY_SELLER_FIELDS = (
    "roles",
    "gst",
    "status",
    "accountStatus",
    "isActive",
    "deletedAt",
    "isBanned",
    "isSuspended",
)


def public_visibility_seller_projection() -> Dict[str, int]:
    """MongoDB projection loading exactly the public eligibility fields."""
    return {field: 1 for field in PUBLIC_VISIBILITY_SELLER_FIELDS}


def seller_email_is_verified(seller: Dict[str, Any] | None) -> bool:
    """True when either verified-email flag is the Boolean ``true``.

    Diagnostic only: email verification is NOT a public visibility condition, so
    an unverified email cannot hide an otherwise published product. Kept because
    reporting and account tooling still describe the state.
    """
    if not seller:
        return False
    return seller.get("isEmailVerified") is True or seller.get("emailVerified") is True


def seller_gst_number_state(seller: Dict[str, Any] | None) -> str:
    """Classify ``gst.number``: ok | missing | invalid."""
    gst = (seller or {}).get("gst")
    value = gst.get("number") if isinstance(gst, dict) else None
    if value is None or value == "":
        return "missing"
    return "ok" if isinstance(value, str) else "invalid"


def seller_gst_status_state(seller: Dict[str, Any] | None) -> str:
    """Classify ``gst.status``: ok only for the canonical verified value."""
    gst = (seller or {}).get("gst")
    value = gst.get("status") if isinstance(gst, dict) else None
    if value is None or value == "":
        return "missing"
    return "ok" if value == GST_VERIFIED else "notVerified"


def seller_visibility_gates(seller: Dict[str, Any] | None) -> List[tuple]:
    """Every way this seller fails the PUBLIC SELLER ELIGIBILITY rule.

    Returns one ``(gate, condition)`` pair per failed condition, in a stable
    order, so a caller can report *why* a seller is not publicly eligible. An
    empty list means eligible.

    The nine conditions, in the order they are evaluated:

    1. ``roles`` contains the seller role;
    2. ``gst.verified`` is the Boolean ``true``;
    3. ``gst.number`` is a non-empty string;
    4. ``gst.status == "verified"``;
    5. ``status == "active"``;
    6. ``accountStatus == "active"``;
    7. ``isActive is True``;
    8. ``deletedAt`` is null or missing;
    9. no governance block - ``isBanned``/``isSuspended`` not ``true`` and
       ``status`` naming neither banned nor suspended.

    Deliberately NOT read here, because none of them may hide an already
    published product of an eligible seller: ``canLogin``, ``profileComplete``,
    email verification, ``sellerStatus`` (approval), subscription status, SEO
    approval or freshness, and the product's own ``isActive``.
    """
    if seller is None:
        return [("sellerIdentity", "missing")]

    failures: List[tuple] = []

    if not seller_has_role(seller):
        failures.append(("sellerRole", "missing" if not seller.get("roles") else "notSeller"))

    gst = seller_gst_state(seller)
    if gst != "ok":
        failures.append(("gstVerification", gst))

    number = seller_gst_number_state(seller)
    if number != "ok":
        failures.append(("gstNumber", number))

    gst_status = seller_gst_status_state(seller)
    if gst_status != "ok":
        failures.append(("gstStatus", gst_status))

    if seller.get("status") != "active":
        failures.append(("sellerStatus", "notActive"))

    if seller.get("accountStatus") != "active":
        failures.append(("sellerAccount", "notActive"))

    if seller.get("isActive") is not True:
        failures.append(("accountActive", "inactive"))

    if seller.get("deletedAt") is not None:
        failures.append(("accountDeleted", "deleted"))

    # Condition 9: no governance block in any of its three shapes.
    if seller_is_blocked(seller):
        failures.append(("sellerBlocked", "blocked"))

    return failures


def seller_is_publicly_visible(seller: Dict[str, Any] | None) -> bool:
    """True only when every one of the nine public conditions holds.

    Derived from ``seller_visibility_gates`` so the boolean and the diagnostics
    can never drift.
    """
    return seller is not None and not seller_visibility_gates(seller)


# ------------------------------------------- authorization: the seller may write


def seller_failing_gates(seller: Dict[str, Any] | None) -> List[tuple]:
    """Every AUTHORIZATION gate this seller fails, as ``(gate, condition)`` pairs.

    Not a visibility rule. Used by the publish routes and seller write scopes, so
    a suspended, unapproved or role-less account still cannot publish anything.
    ``seller_is_publishable`` is exactly ``not seller_failing_gates(seller)``, so
    the boolean gate and the diagnostics cannot drift.
    """
    if seller is None:
        return [("sellerIdentity", "missing")]
    failures: List[tuple] = []

    if not seller_has_role(seller):
        failures.append(("sellerRole", "missing" if not seller.get("roles") else "notSeller"))

    account = seller_account_state(seller)
    if account != "ok":
        failures.append(("sellerAccount", account))

    gst = seller_gst_state(seller)
    if gst != "ok":
        failures.append(("gstVerification", gst))

    if seller_is_blocked(seller):
        failures.append(("sellerBlocked", "blocked"))

    status = seller_status_state(seller)
    if status != "ok":
        failures.append(("sellerStatus", status))

    return failures


def seller_is_publishable(seller: Dict[str, Any] | None) -> bool:
    """AUTHORIZATION: may this seller publish and manage listings?

    Requires the seller role, an active account, an approved ``sellerStatus``,
    GST verification and no governance block. This is NOT the public visibility
    rule - see ``seller_is_publicly_visible``.
    """
    return seller is not None and not seller_failing_gates(seller)


# ---------------------------------------------- public visibility: the listing


def listing_is_active(listing: Dict[str, Any]) -> bool:
    """Condition 2 of the public policy: ``status == "active"`` AND ``isActive`` is True.

    A missing ``isActive`` is not True, so a draft or a half-written row stays
    hidden. The canonical predicate, spelled once.
    """
    return (listing or {}).get("status") == "active" and (listing or {}).get("isActive") is True


def listing_is_publishable(listing: Dict[str, Any], seller: Dict[str, Any] | None) -> bool:
    """True when a listing may be shown publicly: both conditions hold."""
    if not listing_is_active(listing):
        return False
    return seller_is_publicly_visible(seller)


def publicly_visible_seller_ids(listings: List[Dict[str, Any]], sellers_by_id: Dict[Any, Dict[str, Any]]) -> List[Any]:
    """Return the ids of sellers that have at least one publicly visible listing."""
    result = []
    for listing in listings:
        seller = sellers_by_id.get(listing.get("sellerId"))
        if listing_is_publishable(listing, seller) and listing.get("sellerId") not in result:
            result.append(listing.get("sellerId"))
    return result


# ------------------------------------------------ public visibility: the product


def product_failing_gates(product: Dict[str, Any] | None) -> List[tuple]:
    """The product half of the public policy: the record must exist and not be deleted.

    Two conditions only. ``isDeleted is True`` and a non-null ``deletedAt`` are
    the deletion signals; ``isActive`` and the SEO/category fields remain NOT
    visibility conditions (an inactive-but-published product is still shown -
    the listing's own ``status``/``isActive`` decides that instead).
    """
    if not product:
        return [("productIdentity", "missing")]
    if product.get("isDeleted") is True:
        return [("productLifecycle", "deleted")]
    if product.get("deletedAt") is not None:
        return [("productLifecycle", "deleted")]
    return []


def product_is_publicly_visible(product: Dict[str, Any] | None) -> bool:
    """True when the product record exists (then conditions 1 and 2 decide).

    Missing or empty input is False, so a resolver that returns nothing cannot be
    served as a product.
    """
    return product is not None and not product_failing_gates(product)


def with_product_visibility(query: Dict[str, Any]) -> Dict[str, Any]:
    """A public query = the caller's conditions AND the product half of the policy.

    Kept as the single named entry point every public read calls, so the product
    half stays importable from one place. Composed with ``$and`` rather than
    merged by key, so a caller's own ``isDeleted`` clause is intersected, not
    overwritten. A caller that already composed its constraints under ``$and``
    is flattened into the same level instead of nesting one ``$and`` inside
    another, so the result always has exactly one ``$and`` at the top and every
    clause stays independently readable.
    """
    product_filter = product_visible_filter()
    if not product_filter:
        return dict(query)
    clauses: List[Dict[str, Any]] = []
    for clause in [query or {}, product_filter]:
        if set(clause) == {"$and"} and isinstance(clause["$and"], list):
            clauses.extend(dict(item) for item in clause["$and"])
        else:
            clauses.append(dict(clause))
    if len(clauses) == 1:
        return clauses[0]
    return {"$and": clauses}


def product_visibility_stage(field: str = "product_info") -> Dict[str, Any]:
    """Aggregation ``$match`` for the product half of the public policy.

    ``field`` is the name of the already-``$lookup``-ed product sub-document. The
    stage requires that record to exist (``$type: "object"`` does not match a
    null or missing join, so a listing whose product was deleted outright is
    dropped) and that it is not soft-deleted, mirroring
    ``product_visible_filter`` exactly. No lifecycle, SEO or category field is
    read beyond those two deletion signals.
    """
    clauses: Dict[str, Any] = {field: {"$type": "object"}}
    for key, value in product_visible_filter().items():
        clauses[f"{field}.{key}"] = value
    return {"$match": clauses}


def publishable_seller_match(field: str | None = "seller") -> Dict[str, Any]:
    """Mongo-side twin of ``seller_is_publicly_visible``, for a joined seller.

    One ``$match`` per condition in ``seller_visibility_gates``, so the
    aggregation path and the Python predicate cannot disagree. Use with
    ``$lookup`` into ``field`` followed by ``$unwind``.

    ``field=None`` emits root-level clauses, for use inside a ``$lookup``
    pipeline whose documents are already the user records (``localField`` /
    ``foreignField`` lookups, where no sub-document exists yet). Passing the
    default there would address ``seller.roles`` on a document that has no such
    key and match nothing.

    Fails closed throughout: a missing seller sub-document matches nothing, a
    missing GST block fails the ``gst.verified`` clause, and a non-Boolean value
    never equals ``True``.

    ``deletedAt`` uses ``None``, which MongoDB matches for both a JSON null and a
    missing field - the two cases the policy treats as "not deleted".
    """
    p = f"{field}." if field else ""
    return {
        f"{p}roles": SELLER_ROLE,
        f"{p}gst.verified": True,
        f"{p}gst.number": {"$type": "string", "$gt": ""},
        f"{p}gst.status": GST_VERIFIED,
        f"{p}status": "active",
        f"{p}accountStatus": "active",
        f"{p}isActive": True,
        f"{p}deletedAt": None,
        f"{p}isBanned": {"$ne": True},
        f"{p}isSuspended": {"$ne": True},
    }


async def publicly_listed_product_ids(db, product_ids=None, category_version_check: bool = True):
    """Product ids with at least one publicly visible active listing.

    Thin wrapper: ``services.publication_decision.listed_product_ids`` holds the
    single implementation, so the public paths and the admin diagnostics can
    never disagree. ``category_version_check`` is accepted for call-site
    compatibility and ignored: the category version does not decide visibility.
    """
    from services.publication_decision import listed_product_ids

    return await listed_product_ids(db, product_ids=product_ids)


async def public_product_query(db, query: Dict[str, Any]) -> Dict[str, Any]:
    """Full public product filter: an existing product with a visible listing.

    Thin wrapper over ``services.publication_decision.public_product_query``.
    """
    from services.publication_decision import public_product_query as _decision_query

    return await _decision_query(db, query)
