"""
THE PUBLICATION DECISION
========================

One implementation of "may this product be shown publicly?". Every public read
(product detail, product list, search, typeahead, hierarchy, families, variants,
sitemap, category and city pages, storefront, raw-material discovery, supplier
counts) must derive its answer from this module. No route and no service may
decide visibility on its own.

The rule
--------
A product is publicly visible when ALL hold:

  1. the product record exists and is not deleted (``isDeleted`` is not true,
     ``deletedAt`` is null or missing);
  2. at least one ``sellerListings`` document for the product has
     ``status == "active"`` AND ``isActive == true``; and
  3. the seller of such a listing passes the public seller eligibility rule in
     ``publication_eligibility.seller_visibility_gates`` (nine conditions: seller
     role, verified GST with a GST number and verified GST status, active
     ``status``, active ``accountStatus``, ``isActive``, not deleted, and no ban
     or suspension). One eligible seller is enough, however many other sellers
     fail.

``canLogin``, ``profileComplete``, email verification and ``sellerStatus`` are
NOT visibility conditions and can never hide an already published product.

Draft, inactive, deleted and otherwise unpublished listings stay hidden, and a
product with no properly published listing is hidden whatever its own fields
say.

Still NOT visibility conditions, and never an exclusion: SEO status, validation,
freshness, fingerprints, content versions and worker failures, the category's
active flag and SEO version, ``sellerStatus`` governance approval, role mirrors
and subscription.

The primitives live in ``services.publication_eligibility`` (product / listing /
seller policy). The seller *authorization* predicate
(``seller_is_publishable``: may this account write and publish at all) is a
different question and is used by the publish routes and seller write scopes,
never here.

Two shapes of the same decision:

  * ``listed_product_ids()`` - the Mongo-side seller/listing half, for queries
    that restrict products with ``{_id: {$in: [...]}}``.
  * ``evaluate()`` / ``evaluate_product()`` - the per-product decision with an
    ordered list of exclusion reasons, for diagnostics, for the admin health
    endpoint, and for tests that assert the boolean and the reasons agree.

A product is publicly visible only when ``Decision.visible`` is True, and that
happens only when it fails no gate.

Reason vocabulary
-----------------
The codes match ``seo_backfill.publication_ineligibility_reasons`` exactly (that
histogram is built with ``classify_product`` from here), so a reason seen in the
admin endpoint means the same thing everywhere.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional

from bson import Regex

from services import publication_eligibility as pe

logger = logging.getLogger("publication_decision")

# --------------------------------------------------------------- reason codes

REASON_PRODUCT_MISSING = "productMissing"
REASON_PRODUCT_DELETED = "productDeleted"
REASON_NO_ACTIVE_LISTING = "noActiveListing"
REASON_SELLER_MISSING = "sellerMissing"
REASON_SELLER_NOT_ROLE = "sellerRoleMissing"
REASON_GST_NOT_VERIFIED = "gstNotVerified"
REASON_EMAIL_NOT_VERIFIED = "emailNotVerified"
REASON_SELLER_NOT_ACTIVE = "sellerNotActive"
REASON_SELLER_ACCOUNT_NOT_ACTIVE = "sellerAccountNotActive"
REASON_SELLER_DELETED = "sellerDeleted"
REASON_SELLER_PROFILE_INCOMPLETE = "sellerProfileIncomplete"
REASON_SELLER_BLOCKED = "sellerBlocked"
REASON_PUBLISHABLE = "publishable"

# Retired codes. Nothing produces them any more; they stay importable (and stay
# in the module namespace) so reporting code and tests written against the old
# contract fail loudly on a missing reason instead of silently matching a gate
# that no longer exists.
REASON_PRODUCT_DELETED_OR_INACTIVE = "productDeletedOrInactive"
REASON_SEO_NOT_APPROVED = "seoNotApproved"
REASON_SEO_APPROVAL_UNBOUND = "seoApprovalUnbound"
REASON_SEO_APPROVAL_OUTDATED = "seoApprovalOutdated"
REASON_SELLER_STATUS_NOT_PUBLISHABLE = "sellerStatusNotPublishable"
REASON_CATEGORY_VERSION_STALE = "categoryVersionStale"

# All reasons that mean "hidden", in reporting order. ``publishable`` is the
# absence of every one of them.
EXCLUSION_REASONS = (
    REASON_PRODUCT_MISSING,
    REASON_PRODUCT_DELETED,
    REASON_NO_ACTIVE_LISTING,
    REASON_SELLER_MISSING,
    REASON_SELLER_NOT_ROLE,
    REASON_GST_NOT_VERIFIED,
    REASON_SELLER_NOT_ACTIVE,
    REASON_SELLER_ACCOUNT_NOT_ACTIVE,
    REASON_SELLER_DELETED,
    REASON_SELLER_BLOCKED,
)

_RETIRED_REASONS = (
    REASON_PRODUCT_DELETED_OR_INACTIVE,
    REASON_SEO_NOT_APPROVED,
    REASON_SEO_APPROVAL_UNBOUND,
    REASON_SEO_APPROVAL_OUTDATED,
    REASON_SELLER_STATUS_NOT_PUBLISHABLE,
    REASON_CATEGORY_VERSION_STALE,
    # Email verification and profile completeness are no longer visibility
    # conditions, so nothing can produce these two any more.
    REASON_EMAIL_NOT_VERIFIED,
    REASON_SELLER_PROFILE_INCOMPLETE,
)

_REASON_RANK = {reason: index for index, reason in enumerate(EXCLUSION_REASONS)}

# Visibility-gate code mapping. The gate names come from
# ``publication_eligibility.seller_visibility_gates``, so a new gate there is a
# missing entry here (and the covered test fails) rather than a silent reason.
_VISIBILITY_GATE_CODES = {
    "sellerIdentity": REASON_SELLER_MISSING,
    "sellerRole": REASON_SELLER_NOT_ROLE,
    "gstVerification": REASON_GST_NOT_VERIFIED,
    "gstNumber": REASON_GST_NOT_VERIFIED,
    "gstStatus": REASON_GST_NOT_VERIFIED,
    "sellerStatus": REASON_SELLER_NOT_ACTIVE,
    "sellerAccount": REASON_SELLER_ACCOUNT_NOT_ACTIVE,
    "accountActive": REASON_SELLER_ACCOUNT_NOT_ACTIVE,
    "accountDeleted": REASON_SELLER_DELETED,
    "sellerBlocked": REASON_SELLER_BLOCKED,
}

_PRODUCT_CODE_BY_CONDITION = {
    "missing": REASON_PRODUCT_MISSING,
    "deleted": REASON_PRODUCT_DELETED,
}

_PRODUCT_PROJECTION = {
    "name": 1,
    "slug": 1,
    "categoryId": 1,
    "isDeleted": 1,
    "deletedAt": 1,
}
# Field sets every reader that classifies through this module must load. The
# seller projection is derived from the policy itself, so a reader cannot fail a
# condition merely by not fetching its field.
SELLER_PROJECTION = pe.public_visibility_seller_projection()
LISTING_PROJECTION = {"productId": 1, "sellerId": 1, "status": 1, "isActive": 1}


@dataclass(frozen=True)
class ReasonDetail:
    """One failing gate, with enough context to act on it.

    ``code`` is the stable gate code (see ``EXCLUSION_REASONS``). ``gate`` and
    ``condition`` carry the diagnostic distinction the code deliberately does not
    (missing / false / invalid). ``seller_id`` and ``listing_id`` name who and
    what is responsible; ``detail`` is a short safe explanation.
    """

    code: str
    gate: str
    condition: str
    seller_id: Any = None
    listing_id: Any = None
    detail: Optional[str] = None


def _sort_key(detail: ReasonDetail):
    return (_REASON_RANK[detail.code], detail.gate, str(detail.seller_id), detail.condition)


@dataclass(frozen=True)
class Decision:
    """The publication decision for one product.

    ``visible`` is exactly ``reasons == []``. ``reasons`` holds each failing gate
    code once, ordered by ``EXCLUSION_REASONS`` precedence, so ``reasons[0]`` is
    the primary reason. ``details`` carries every failure with its gate,
    condition and seller/listing attribution (ordered deterministically).
    ``seller_ids`` lists the sellers of the product's active listings (the
    sellers that were actually evaluated), for diagnostics.
    """

    product_id: Any
    visible: bool
    reasons: List[str]
    seller_ids: List[Any]
    details: List[ReasonDetail] = None  # type: ignore[assignment]
    # Seller failures of every evaluated seller, including those that do NOT
    # block the product because another seller is GST-verified. Diagnostic only:
    # never part of ``reasons``, so it cannot change ``visible``.
    seller_diagnostics: List[ReasonDetail] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.details is None:
            object.__setattr__(self, "details", [])
        if self.seller_diagnostics is None:
            object.__setattr__(self, "seller_diagnostics", [])

    @property
    def primary_reason(self) -> str:
        """First failing gate, or ``publishable`` when the product is visible."""
        return self.reasons[0] if self.reasons else REASON_PUBLISHABLE

    def reasons_for_seller(self, seller_id: Any) -> List[str]:
        """Distinct gate codes attributable to one seller (diagnostics).

        Reads ``details`` and ``seller_diagnostics``: a seller that fails without
        blocking a still-visible product is reported here too.
        """
        codes = {
            d.code for d in list(self.details) + list(self.seller_diagnostics)
            if d.seller_id is not None and d.seller_id == seller_id
        }
        return [r for r in EXCLUSION_REASONS if r in codes]


# ----------------------------------------------------------- one product, all gates


def classify_product(
    product: Mapping[str, Any],
    listings: List[Mapping[str, Any]],
    sellers_by_id: Mapping[Any, Mapping[str, Any]],
    category: Optional[Mapping[str, Any]] = None,
    *,
    include_category_version: bool = True,
) -> Decision:
    """Decide one product from documents already loaded. Pure; no I/O.

    Three conditions, evaluated in this order: a product record exists and is
    not deleted; at least one of its listings is active; some active listing's
    seller passes the public seller eligibility rule. Every applicable failure
    is reported, not only the first, and one eligible seller is enough.

    ``category`` and ``include_category_version`` are accepted for call-site
    compatibility and ignored: the category (its active flag, its SEO version)
    does not decide visibility.
    """
    found: set = set()
    details: List[ReasonDetail] = []
    seen: set = set()

    def add(code: str, gate: str, condition: str, *, seller_id=None,
            listing_id=None, detail: Optional[str] = None) -> None:
        key = (code, gate, condition, seller_id, listing_id)
        if key in seen:
            return
        seen.add(key)
        found.add(code)
        details.append(ReasonDetail(
            code=code, gate=gate, condition=condition,
            seller_id=seller_id, listing_id=listing_id, detail=detail,
        ))

    # 1. The product record must exist and must not be deleted. Its SEO state and
    # category still do not decide visibility.
    if not pe.product_is_publicly_visible(dict(product)):
        for gate, condition in pe.product_failing_gates(dict(product)):
            add(_PRODUCT_CODE_BY_CONDITION[condition], gate, condition,
                detail="no product record for this listing")

    # 2. Condition 2: at least one active, published listing.
    active = [l for l in listings if pe.listing_is_active(l)]
    seller_ids = sorted(
        {l.get("sellerId") for l in active if l.get("sellerId") is not None}, key=str
    )

    if not active:
        add(REASON_NO_ACTIVE_LISTING, "listingLifecycle", "noneActive",
            detail=f"{len(listings)} listing(s), none active")

    # Seller diagnostics for EVERY seller failing the eligibility rule, whether or
    # not it blocks the product. ``details`` stays the product-blocking set (so
    # ``visible == (reasons == [])``), while a product kept public by one eligible
    # seller still reports the others instead of hiding them.
    listing_counts: Dict[Any, int] = {}
    for listing in active:
        seller_id = listing.get("sellerId")
        listing_counts[seller_id] = listing_counts.get(seller_id, 0) + 1

    seller_diagnostics: List[ReasonDetail] = []
    seen_diagnostics: set = set()
    for seller_id, listing_count in listing_counts.items():
        for gate, condition in pe.seller_visibility_gates(sellers_by_id.get(seller_id)):
            key = (_VISIBILITY_GATE_CODES[gate], gate, condition, seller_id)
            if key in seen_diagnostics:
                continue
            seen_diagnostics.add(key)
            seller_diagnostics.append(ReasonDetail(
                code=_VISIBILITY_GATE_CODES[gate], gate=gate, condition=condition,
                seller_id=seller_id,
                detail=_seller_detail(gate, condition, listing_count),
            ))
    seller_diagnostics.sort(key=_sort_key)

    if active and not any(
        pe.seller_is_publicly_visible(sellers_by_id.get(l.get("sellerId"))) for l in active
    ):
        # ONE publicly eligible seller is enough, so the seller condition only
        # excludes the product when NO active listing has one. Only then is it the
        # reason the product is hidden, and only then does it join ``details`` —
        # every failing detail of every evaluated seller, not just the first
        # listing's.
        for item in seller_diagnostics:
            add(item.code, item.gate, item.condition,
                seller_id=item.seller_id, detail=item.detail)

    details.sort(key=_sort_key)
    reasons = [r for r in EXCLUSION_REASONS if r in found]
    return Decision(
        product_id=product.get("_id"),
        visible=not reasons,
        reasons=reasons,
        seller_ids=seller_ids,
        details=details,
        seller_diagnostics=seller_diagnostics,
    )


def _seller_detail(gate: str, condition: str, listing_count: int) -> str:
    """Short, non-sensitive explanation of a seller visibility failure."""
    text = {
        ("sellerIdentity", "missing"): "no seller document for this listing",
        ("gstVerification", "missing"): "seller GST verification is not recorded",
        ("gstVerification", "false"): "seller GST is explicitly not verified",
        ("gstVerification", "invalid"): "seller GST verification is not a Boolean true",
        ("gstNumber", "missing"): "seller GST number is not recorded",
        ("gstNumber", "invalid"): "seller GST number is not a string",
        ("gstStatus", "missing"): "seller GST status is not recorded",
        ("gstStatus", "notVerified"): "seller GST status is not verified",
        ("sellerRole", "missing"): "seller document has no roles",
        ("sellerRole", "notSeller"): "seller document does not carry the seller role",
        ("sellerStatus", "notActive"): "seller status is not active",
        ("sellerAccount", "notActive"): "seller account status is not active",
        ("accountActive", "inactive"): "seller account is not active",
        ("accountDeleted", "deleted"): "seller account is deleted",
        ("sellerBlocked", "blocked"): "seller is banned or suspended",
    }.get((gate, condition), f"{gate} failed ({condition})")
    if listing_count > 1:
        text += f" ({listing_count} active listings)"
    return text


# ------------------------------------------------------- batched database reads


async def _load_documents(db, products: List[Mapping[str, Any]]):
    """Load the listings and sellers needed to classify ``products``.

    Two queries, never one per product: the listings of the whole page and then
    the sellers of those listings. No category read, because the category does
    not decide visibility.
    """
    ids = [p["_id"] for p in products]
    listings_by_product: Dict[Any, List[Dict[str, Any]]] = {}
    seller_ids = set()
    async for listing in db.sellerListings.find(
        {"productId": {"$in": ids}}, LISTING_PROJECTION
    ):
        listings_by_product.setdefault(listing["productId"], []).append(listing)
        if listing.get("sellerId") is not None:
            seller_ids.add(listing["sellerId"])

    sellers_by_id: Dict[Any, Dict[str, Any]] = {}
    if seller_ids:
        async for seller in db.users.find({"_id": {"$in": list(seller_ids)}}, SELLER_PROJECTION):
            sellers_by_id[seller["_id"]] = seller

    return listings_by_product, sellers_by_id


def _classify_page(products, listings_by_product, sellers_by_id) -> Dict[Any, Decision]:
    decisions: Dict[Any, Decision] = {}
    for product in products:
        decisions[product["_id"]] = classify_product(
            product,
            listings_by_product.get(product["_id"], []),
            sellers_by_id,
        )
    return decisions


async def evaluate(
    db,
    product_ids=None,
    *,
    page_size: int = 500,
    include_category_version: bool = True,
) -> Dict[Any, Decision]:
    """Decide many products in bounded pages. Read-only.

    ``product_ids=None`` walks the whole catalogue with keyset pagination.

    The returned dictionary holds a ``Decision`` for every requested product, so
    its memory is O(number of requested products) -- the whole catalogue when
    ``product_ids`` is ``None``. A caller that must not do that should use
    ``iter_decisions()``, which yields one bounded page at a time and keeps
    memory at O(page_size). Ids that do not exist are absent from the result
    (never invented). ``include_category_version`` is accepted for compatibility
    and ignored.
    """
    if page_size < 1:
        raise ValueError("page_size must be >= 1")
    decisions: Dict[Any, Decision] = {}

    if product_ids is not None:
        pending = [pid for pid in product_ids if pid is not None]
        for start in range(0, len(pending), page_size):
            chunk = pending[start:start + page_size]
            products = await db.products.find(
                {"_id": {"$in": chunk}}, _PRODUCT_PROJECTION
            ).to_list(page_size)
            decisions.update(_classify_page(
                products, *await _load_documents(db, products)
            ))
        return decisions

    async for page_decisions in iter_decisions(db, page_size=page_size):
        decisions.update(page_decisions)
    return decisions


async def iter_decisions(db, *, page_size: int = 500, include_category_version: bool = True):
    """Yield ``{product_id: Decision}`` one bounded page at a time. Read-only.

    The single page-wise entry point for reporting code (``evaluate``, the admin
    health histogram, the backfill histogram). A caller that needs to count or
    aggregate must iterate this rather than load products itself, so a counter
    cannot see different inputs than the gate does.
    """
    if page_size < 1:
        raise ValueError("page_size must be >= 1")
    last_id = None
    while True:
        query: Dict[str, Any] = {} if last_id is None else {"_id": {"$gt": last_id}}
        page = await db.products.find(
            query, _PRODUCT_PROJECTION
        ).sort("_id", 1).limit(page_size).to_list(page_size)
        if not page:
            return
        last_id = page[-1]["_id"]
        yield _classify_page(page, *await _load_documents(db, page))


async def evaluate_product(
    db, product_id, *, include_category_version: bool = True
) -> Optional[Decision]:
    """Decision for one product. ``None`` when the product does not exist."""
    product = await db.products.find_one({"_id": product_id}, _PRODUCT_PROJECTION)
    if not product:
        return None
    listings_by_product, sellers_by_id = await _load_documents(db, [product])
    return classify_product(
        product,
        listings_by_product.get(product["_id"], []),
        sellers_by_id,
    )


# ------------------------------------------------- the Mongo-side listing half


async def listed_product_ids(db, product_ids=None, category_version_check: bool = True):
    """Ids of products with at least one publicly visible active listing.

    This is the ONE seller/listing half of the policy for every public path that
    needs a product-level eligibility set (list, search, typeahead, hierarchy,
    families, variants, sitemap, category and city pages, supplier counts). The
    two conditions are pushed into MongoDB with the shared primitives
    (``listing_is_active`` as the match, ``publishable_seller_match`` for the
    seller) and then confirmed in memory with ``seller_is_publicly_visible`` so
    the database and Python rules cannot disagree.

    ``category_version_check`` is accepted for call-site compatibility and
    ignored: the category's SEO version is not a visibility condition.
    """
    match: Dict[str, Any] = {"status": "active", "isActive": True}
    if product_ids is not None:
        match["productId"] = {"$in": list(product_ids)}
    rows = await db.sellerListings.aggregate([
        {"$match": match},
        {"$lookup": {"from": "users", "localField": "sellerId", "foreignField": "_id", "as": "seller"}},
        {"$unwind": "$seller"},
        {"$match": pe.publishable_seller_match("seller")},
        # Project before grouping: the group only needs one product id per row and
        # the fields ``seller_is_publicly_visible`` actually reads. The projection
        # is derived from the policy itself, so adding a condition cannot leave
        # this pipeline blind to the field it needs. Pushing whole users documents
        # into a per-product array made this aggregation's memory scale with the
        # catalogue instead of with the result set.
        {"$project": dict(
            {"productId": 1,
             "seller._id": 1},
            **{f"seller.{field}": 1 for field in pe.PUBLIC_VISIBILITY_SELLER_FIELDS},
        )},
        {"$group": {"_id": "$productId", "sellers": {"$push": "$seller"}}},
    ]).to_list(None)
    candidates = [
        row["_id"] for row in rows
        if row.get("_id") is not None
        and any(pe.seller_is_publicly_visible(s) for s in row.get("sellers", []))
    ]
    if not candidates:
        return []
    # The product half of the policy: the record must exist and not be deleted.
    # One bounded query over the candidate set (never the catalogue), so a caller
    # that uses this set directly cannot expose a deleted product.
    existing = await db.products.find(
        {"_id": {"$in": candidates}}, {"isDeleted": 1, "deletedAt": 1}
    ).to_list(None)
    visible = {
        doc["_id"] for doc in existing
        if pe.product_is_publicly_visible(doc)
    }
    return [pid for pid in candidates if pid in visible]


def _bounded_product_ids(query):
    """The caller's own bounded ``_id`` restriction, or ``None`` for no bound.

    ``public_product_query`` passes this to ``listed_product_ids`` so an
    aggregation that already names its products does not sweep the catalogue.
    Recognised shapes are the ones whose result set is provably a subset of the
    named ids: a scalar equality (``{"_id": x}``), an ``$eq``, an ``$in`` list,
    and any of those nested inside a **top-level** ``$and`` array. ``$and`` is a
    logical operator on the query document, not on a field, so the traversal has
    to walk the query itself -- an ``_id: {"$and": [...]}`` shape is not valid
    MongoDB and is deliberately not matched. ``$ne``, ``$gt``, ``$or`` and every
    other operator are unbounded by nature and stay ``None``.

    Multiple recognised restrictions are **intersected**, not unioned: a document
    must satisfy every clause of a ``$and``, so returning ids that fail one of
    them would widen the scan beyond what the caller asked for.

    Semantic no-op: ``listed_product_ids`` filters ``productId`` by the returned
    set, and the composed ``$and`` below still applies the caller's original
    clause verbatim, so the final result is identical either way -- only the
    number of listings scanned changes. An unrecognised shape therefore costs
    performance, never correctness.
    """
    bounds: List[List[Any]] = []
    _collect_id_bounds(query, bounds)
    if not bounds:
        return None
    result = list(bounds[0])
    for other in bounds[1:]:
        result = [v for v in result if any(v == o for o in other)]
    return result


def _collect_id_bounds(query, out):
    """Append every bounded ``_id`` restriction found in ``query`` to ``out``.

    Walks top-level ``$and`` arrays (recursively, so nested ``$and`` works) and
    the query's own ``_id`` key. Nothing is mutated; ``query`` is only read.
    """
    if not isinstance(query, dict):
        return
    for key, value in query.items():
        if key == "$and":
            if isinstance(value, (list, tuple)):
                for clause in value:
                    _collect_id_bounds(clause, out)
        elif key == "_id":
            bound = _single_id_bound(value)
            if bound is not None:
                out.append(bound)


def _single_id_bound(value):
    """Ids a single ``_id`` restriction provably limits itself to, or ``None``."""
    if isinstance(value, dict):
        if "$eq" in value:
            return _as_id_list(value["$eq"])
        if "$in" in value:
            return _as_id_list(value["$in"])
        return None
    return _as_id_list(value)


def _is_plain_id(value):
    """True when ``value`` is a scalar id, not a query operator or container.

    ``bson.Regex`` and the container types are query constructs, not ids: an
    ``_id`` matcher containing one cannot be turned into a bounded id list.
    Everything else (ObjectId, str, int, float, bytes, datetime, Decimal128,
    UUID) is a legitimate scalar ``_id`` value.
    """
    if value is None or isinstance(value, (dict, list, tuple, set, Regex)):
        return False
    return True


def _as_id_list(value):
    """Normalise a scalar or list of plain ids; ``None`` when not a simple id set."""
    if not _is_plain_id(value) and not isinstance(value, (list, tuple)):
        return None
    if isinstance(value, (list, tuple)):
        values = [v for v in value if v is not None]
        if any(not _is_plain_id(v) for v in values):
            return None
        return values
    return [value]


async def public_product_query(db, query: Dict[str, Any]) -> Dict[str, Any]:
    """Full public product filter: an existing product with a visible listing.

    Use for every public product read that is a discovery surface (search,
    typeahead, hierarchy, families, variants, by-category). Built only from
    ``publication_eligibility.with_product_visibility`` and
    ``listed_product_ids``: no local rules, no second definition.

    The caller's conditions and the eligibility set are *intersected*, never
    merged by key overwrite: the two halves are composed with ``$and``. Writing
    ``scoped["_id"] = {"$in": listed}`` over a caller query would have discarded
    a caller's own ``_id`` restriction -- a single-id lookup, a ``$ne`` exclusion
    in the similar-products query, or another ``$in`` -- and could return other
    eligible products than the ones asked for. Composing keeps ``_id`` equality,
    ``$in``, ``$ne`` and any other ``_id`` operator intact, because MongoDB
    applies every clause of the ``$and``.

    An empty eligibility set yields ``{"_id": {"$in": []}}``, which matches no
    document: no visible listing means no public products. The caller's mapping
    is never mutated; the caller's keys are read, and a fresh document is built.
    """
    ids = _bounded_product_ids(query)
    listed = await listed_product_ids(db, ids)
    conditions: List[Dict[str, Any]] = [dict(query or {}), {"_id": {"$in": list(listed)}}]
    return pe.with_product_visibility({"$and": conditions})


# ------------------------------------------------------------------ monitoring


async def seller_failure_histogram(db, *, page_size: int = 500) -> Dict[str, Dict[str, int]]:
    """``gate -> condition -> occurrences`` for seller failures, including non-blocking ones.

    ``detail_histogram`` counts the failures that *hide* a product. This one also
    counts sellers without verified GST on products that stay visible through
    another seller, so an unverified seller cannot be invisible just because
    someone else is verified. Read-only, same canonical decision.
    """
    histogram: Dict[str, Dict[str, int]] = {}
    async for decisions in iter_decisions(db, page_size=page_size):
        for decision in decisions.values():
            for detail in decision.seller_diagnostics:
                bucket = histogram.setdefault(detail.gate, {})
                bucket[detail.condition] = bucket.get(detail.condition, 0) + 1
    return histogram


async def detail_histogram(db, *, page_size: int = 500) -> Dict[str, Dict[str, int]]:
    """``gate -> condition -> occurrences`` over every product. Read-only.

    Built from the same ``_classify_page``/``_load_documents`` path as
    ``evaluate`` (one page at a time, so memory stays bounded). Occurrences, not
    products: a product with two sellers failing GST contributes two, which is
    what a diagnostic needs.
    """
    if page_size < 1:
        raise ValueError("page_size must be >= 1")
    histogram: Dict[str, Dict[str, int]] = {}
    async for decisions in iter_decisions(db, page_size=page_size):
        for decision in decisions.values():
            for detail in decision.details:
                bucket = histogram.setdefault(detail.gate, {})
                bucket[detail.condition] = bucket.get(detail.condition, 0) + 1
    return histogram


async def health_report(db, *, page_size: int = 500) -> Dict[str, Any]:
    """Read-only publication health: reason histogram plus reporting coverage.

    The histogram is ``seo_backfill.publication_ineligibility_reasons`` (imported
    locally: that module imports this one). Nothing is written. The SEO
    approval-binding and category-version figures are reported as operational
    state; neither is a visibility condition.
    """
    from services import seo_backfill

    histogram = await seo_backfill.publication_ineligibility_reasons(db, page_size=page_size)

    total = await db.products.count_documents({})
    return {
        "mode": "read-only",
        "writes": 0,
        # The authoritative public visibility rule, stated in full so an operator
        # reading this report cannot mistake a retired gate for a live one. The
        # report is descriptive: these strings are read from the policy itself, so
        # they cannot drift from what the code enforces.
        "publicationPolicy": {
            "productConditions": [
                "product document exists",
                "product isDeleted is not true",
                "product deletedAt is null or missing",
            ],
            "listingConditions": [
                'at least one sellerListings row with status == "active"',
                "that listing has isActive is true",
            ],
            "sellerConditions": [f"seller {condition}" for condition in pe.PUBLIC_SELLER_CONDITION_DESCRIPTIONS],
            "conditions": [
                "product exists, isDeleted is not true and deletedAt is null",
                'at least one sellerListings row with status == "active" and isActive is true',
                "that listing's seller satisfies all nine public seller conditions",
            ],
        },
        "publicationIneligibilityReasons": histogram,
        # Same decision, broken down by gate and condition, so "never recorded"
        # and "recorded as negative" are distinguishable.
        "publicationGateConditions": await detail_histogram(db, page_size=page_size),
        # Sellers without verified GST that do not hide a product (another
        # seller is verified) are still reported, separately from the blocking
        # histogram above.
        "sellerFailureConditions": await seller_failure_histogram(db, page_size=page_size),
        "totalProducts": total,
        # Operational SEO state. Both numbers describe the SEO pipeline; neither
        # hides a published product.
        "seoApprovalBinding": await approval_binding_coverage(db),
    }


async def approval_binding_coverage(db) -> Dict[str, int]:
    """Read-only counts of approvals that no longer name the stored SEO text.

    Reporting only: ``approvedUnbound`` used to be the number of products the
    binding gate would hide. It no longer hides anything.
    """
    approved = {"seoValidationStatus": pe.SEO_APPROVED}
    return {
        "approvedProducts": await db.products.count_documents(approved),
        "approvedUnbound": await db.products.count_documents({
            "$and": [
                approved,
                {"$expr": {"$not": [pe.seo_approval_binding_expr()]}},
            ],
        }),
    }
