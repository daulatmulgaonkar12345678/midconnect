"""
CENTRALIZED SCHEMA REGISTRY — the single authoritative user schema
===================================================================

One definition of every persistent ``users`` document field, used by:

- the schema detector (application schema vs actual MongoDB documents),
- the admin approval workflow (fingerprint bound to an exact definition),
- the migration engine (which fields may be written, and with what value),
- registration and profile updates (defaults and validation).

This module is a *definition registry*, not a schema authority at runtime: it
holds the baseline contract. The approved/active schema state lives in the
``schema_registry`` collection (see ``schema_state_service`` inside
``schema_detection_service``) and falls back to this baseline when no approved
change exists yet. There is exactly one baseline, so no service can drift.

Business fields (roles, seller status, GST verification, account lifecycle,
subscription, ownership/permissions) are marked ``sensitive`` and listed in
``PROTECTED_PATHS``. They can be *inspected* and *reported*, but they are never
auto-defaulted, auto-backfilled or auto-rolled-back by schema synchronization.
Their values are business decisions, not schema defaults.

Nothing in this module imports the publication policy (P0 SSOT). Schema
evolution and publication eligibility stay independent.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

# Bump only when the *baseline* definition below changes. Approved extension
# fields are tracked separately by the fingerprint of the merged schema.
SCHEMA_VERSION = "1.0.0"

SCHEMA_COLLECTION = "users"


@dataclass(frozen=True)
class FieldSpec:
    """One persistent document field (nested paths use dot notation)."""

    path: str
    type: str  # string | int | float | bool | datetime | array | object | enum
    required: bool = False
    nullable: bool = True
    default: Any = None
    defaultIsSafe: bool = False
    constraints: Dict[str, Any] = field(default_factory=dict)
    sourceModel: str = "server.UserCreate"
    sourceLocation: str = "backend/server.py:1367"
    sensitive: bool = False
    # safe_default -> may be written when missing by an approved migration
    # manual_required -> needs an explicit backfill strategy before any write
    # none -> never migrated
    backfill: str = "none"
    enumValues: Tuple[str, ...] = ()
    # Mongo expression that is true only for a *present but invalid* value.
    # Used by the detector to count incompatible values accurately.
    invalidExpr: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "type": self.type,
            "required": self.required,
            "nullable": self.nullable,
            "default": _json_safe(self.default),
            "defaultIsSafe": self.defaultIsSafe,
            "constraints": self.constraints,
            "sourceModel": self.sourceModel,
            "sourceLocation": self.sourceLocation,
            "sensitive": self.sensitive,
            "backfill": self.backfill,
            "enumValues": list(self.enumValues),
        }

    def fingerprint_payload(self) -> Dict[str, Any]:
        """Semantic fields only: code motion must not invalidate an approval."""
        return {
            "path": self.path,
            "type": self.type,
            "required": self.required,
            "nullable": self.nullable,
            "default": _json_safe(self.default),
            "defaultIsSafe": self.defaultIsSafe,
            "constraints": self.constraints,
            "sensitive": self.sensitive,
            "backfill": self.backfill,
            "enumValues": list(self.enumValues),
        }


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, tuple):
        return list(value)
    return value


# ---------------------------------------------------------------------------
# Business / authorization fields — inspectable, never auto-written.
# ---------------------------------------------------------------------------
PROTECTED_PATHS = frozenset(
    {
        "_id",
        "email",
        "firebaseUid",
        "roles",
        "isAdmin",
        "isSeller",  # mirror of roles only; never an authorization source
        "sellerStatus",
        "sellerSlug",
        "accountStatus",
        "isActive",
        "canLogin",
        "deletedAt",
        "deletionReason",
        "deletionRequestedAt",
        "emailVerified",
        "gstStatus",
        "gstDocument",
        "ownerName",
        "companyId",
        "companyOwnerId",
        "employeeStatus",
        "permissions",
        "createdAt",
        "updatedAt",
    }
)

# Whole subtrees whose values are business state, not schema defaults.
PROTECTED_PREFIXES = ("gst.", "subscription.")

# Fields a user request may supply (never system-generated or protected).
INPUT_EXCLUDED_PREFIXES = ("_",)


def is_protected(path: str) -> bool:
    """True when schema synchronization must never write this path."""
    if path in PROTECTED_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in PROTECTED_PREFIXES)


# ---------------------------------------------------------------------------
# Baseline canonical schema — derived from the actual write paths:
#   registration ............ backend/server.py:2269 register_user
#   seller onboarding ....... backend/server.py:3317 (roles/isSeller/sellerStatus/sellerSlug)
#   self-service update ..... backend/server.py:3129 PUT /users/me (UserUpdate)
#   models .................. backend/models/pydantic_models.py:413-471
# ---------------------------------------------------------------------------
_STRING = "string"
_INT = "int"
_FLOAT = "float"
_BOOL = "bool"
_DATETIME = "datetime"
_ARRAY = "array"

USER_SCHEMA: Tuple[FieldSpec, ...] = (
    # --- identity -----------------------------------------------------------
    FieldSpec(
        path="email",
        type=_STRING,
        required=True,
        nullable=False,
        sensitive=True,
        constraints={"minLength": 5, "format": "email"},
        sourceLocation="backend/server.py:1369",
    ),
    FieldSpec(
        path="firebaseUid",
        type=_STRING,
        required=True,
        nullable=False,
        sensitive=True,
        constraints={"minLength": 10},
        sourceLocation="backend/server.py:1370",
    ),
    FieldSpec(
        path="roles",
        type=_ARRAY,
        required=True,
        nullable=False,
        default=["user"],
        sensitive=True,
        constraints={"items": "string"},
        sourceLocation="backend/server.py:2299",
    ),
    FieldSpec(path="isAdmin", type=_BOOL, required=True, default=False, sensitive=True, sourceLocation="backend/server.py:2342"),
    FieldSpec(path="emailVerified", type=_BOOL, required=True, default=False, sensitive=True, sourceLocation="backend/server.py:2316"),
    # --- profile ------------------------------------------------------------
    FieldSpec(
        path="profile.businessName",
        type=_STRING,
        required=True,
        nullable=False,
        sourceModel="server.UserCreate",
        sourceLocation="backend/server.py:1371",
        backfill="manual_required",
    ),
    FieldSpec(
        path="profile.phone",
        type=_STRING,
        required=True,
        nullable=False,
        constraints={"pattern": r"^\d{10,15}$"},
        sourceLocation="backend/server.py:1372",
        backfill="manual_required",
        invalidExpr={
            "$and": [
                {"$eq": [{"$type": "$profile.phone"}, "string"]},
                {"$not": [{"$regexMatch": {"input": "$profile.phone", "regex": r"^\d{10,15}$"}}]},
            ]
        },
    ),
    FieldSpec(
        path="profile.city",
        type=_STRING,
        required=True,
        nullable=False,
        sourceLocation="backend/server.py:1373",
        backfill="manual_required",
    ),
    FieldSpec(
        path="profile.state",
        type=_STRING,
        required=True,
        nullable=False,
        sourceLocation="backend/server.py:1374",
        backfill="manual_required",
    ),
    FieldSpec(
        path="profile.pincode",
        type=_STRING,
        required=True,
        nullable=False,
        constraints={"pattern": r"^\d{6}$"},
        sourceLocation="backend/server.py:1375",
        backfill="manual_required",
        invalidExpr={
            "$and": [
                {"$eq": [{"$type": "$profile.pincode"}, "string"]},
                {"$not": [{"$regexMatch": {"input": "$profile.pincode", "regex": r"^\d{6}$"}}]},
            ]
        },
    ),
    FieldSpec(path="profile.address", type=_STRING, required=False, default=None, sourceLocation="backend/server.py:1376"),
    FieldSpec(
        path="profile.latitude",
        type=_FLOAT,
        required=False,
        default=None,
        constraints={"min": -90, "max": 90},
        sourceLocation="backend/server.py:1377",
        invalidExpr={
            "$and": [
                {"$eq": [{"$type": "$profile.latitude"}, "double"]},
                {"$or": [{"$lt": ["$profile.latitude", -90]}, {"$gt": ["$profile.latitude", 90]}]},
            ]
        },
    ),
    FieldSpec(
        path="profile.longitude",
        type=_FLOAT,
        required=False,
        default=None,
        constraints={"min": -180, "max": 180},
        sourceLocation="backend/server.py:1378",
        invalidExpr={
            "$and": [
                {"$eq": [{"$type": "$profile.longitude"}, "double"]},
                {"$or": [{"$lt": ["$profile.longitude", -180]}, {"$gt": ["$profile.longitude", 180]}]},
            ]
        },
    ),
    # --- GST (business state: inspect only) ---------------------------------
    FieldSpec(path="gst.number", type=_STRING, required=False, default=None, sensitive=True, sourceLocation="backend/server.py:2311"),
    FieldSpec(path="gst.status", type=_STRING, required=False, default=None, sensitive=True, sourceLocation="backend/server.py:2312"),
    FieldSpec(path="gst.verified", type=_BOOL, required=True, default=False, sensitive=True, sourceLocation="backend/server.py:2313"),
    # --- account lifecycle (business state: inspect only) -------------------
    FieldSpec(
        path="accountStatus",
        type="enum",
        required=True,
        nullable=False,
        default="active",
        sensitive=True,
        enumValues=("active", "deleted", "archived"),
        sourceLocation="backend/server.py:2321",
    ),
    FieldSpec(path="isActive", type=_BOOL, required=True, default=True, sensitive=True, sourceLocation="backend/server.py:2322"),
    FieldSpec(path="canLogin", type=_BOOL, required=True, default=True, sensitive=True, sourceLocation="backend/server.py:2323"),
    FieldSpec(path="deletedAt", type=_DATETIME, required=False, default=None, sensitive=True, sourceLocation="backend/server.py:2324"),
    FieldSpec(path="deletionReason", type=_STRING, required=False, default=None, sensitive=True, sourceLocation="backend/server.py:2325"),
    # --- subscription (business state: inspect only) ------------------------
    FieldSpec(path="subscription.plan", type=_STRING, required=True, default="trial", sensitive=True, sourceLocation="backend/server.py:2328"),
    FieldSpec(path="subscription.status", type=_STRING, required=True, default="trial", sensitive=True, sourceLocation="backend/server.py:2329"),
    FieldSpec(path="subscription.startDate", type=_DATETIME, required=False, sensitive=True, sourceLocation="backend/server.py:2330"),
    FieldSpec(path="subscription.trialEndsAt", type=_DATETIME, required=False, sensitive=True, sourceLocation="backend/server.py:2331"),
    FieldSpec(path="subscription.endDate", type=_DATETIME, required=False, default=None, sensitive=True, sourceLocation="backend/server.py:2332"),
    FieldSpec(path="subscription.inquiryLimit", type=_INT, required=True, default=10, sensitive=True, sourceLocation="backend/server.py:2333"),
    FieldSpec(path="subscription.enquiriesThisMonth", type=_INT, required=True, default=0, sensitive=True, sourceLocation="backend/server.py:2334"),
    FieldSpec(path="subscription.enquiriesResetAt", type=_DATETIME, required=False, sensitive=True, sourceLocation="backend/server.py:2335"),
    # --- seller mirror fields (business state: inspect only) ----------------
    FieldSpec(path="isSeller", type=_BOOL, required=False, default=False, sensitive=True, sourceLocation="backend/server.py:3317"),
    FieldSpec(
        path="sellerStatus",
        type="enum",
        required=False,
        default=None,
        sensitive=True,
        enumValues=("pending", "approved", "rejected", "suspended", "banned"),
        sourceLocation="backend/server.py:3318",
    ),
    FieldSpec(path="sellerSlug", type=_STRING, required=False, default=None, sensitive=True, sourceLocation="backend/server.py:3319"),
    # --- user-owned collections --------------------------------------------
    FieldSpec(path="favourites", type=_ARRAY, required=True, default=[], constraints={"items": "string"}, sourceLocation="backend/server.py:2339"),
    FieldSpec(path="recentSearches", type=_ARRAY, required=True, default=[], constraints={"items": "string"}, sourceLocation="backend/server.py:2340"),
    # --- self-service update surface (UserUpdate, server.py:1523) ----------
    FieldSpec(path="ownerName", type=_STRING, required=False, default=None, sensitive=True, sourceLocation="backend/server.py:1531"),
    FieldSpec(path="gstDocument", type=_STRING, required=False, default=None, sensitive=True, sourceLocation="backend/server.py:1532"),
    FieldSpec(
        path="gstStatus",
        type="enum",
        required=False,
        default=None,
        sensitive=True,
        enumValues=("pending", "verified", "rejected"),
        sourceLocation="backend/server.py:1533",
    ),
    # --- timestamps ---------------------------------------------------------
    FieldSpec(path="createdAt", type=_DATETIME, required=True, sensitive=True, sourceLocation="backend/server.py:2317"),
    FieldSpec(path="updatedAt", type=_DATETIME, required=True, sensitive=True, sourceLocation="backend/server.py:2318"),
)

USER_SCHEMA_BY_PATH: Dict[str, FieldSpec] = {spec.path: spec for spec in USER_SCHEMA}

# Nested containers we scan for unknown database fields.
CONTAINER_PATHS: Tuple[str, ...] = ("profile", "gst", "subscription")


def schema_fingerprint(specs: Optional[Iterable[Any]] = None) -> str:
    """Deterministic fingerprint of a schema definition (semantic fields only)."""
    items: List[Dict[str, Any]] = []
    for spec in specs if specs is not None else baseline_schema_dicts():
        payload = spec.fingerprint_payload() if isinstance(spec, FieldSpec) else _dict_fingerprint_payload(spec)
        items.append(payload)
    items.sort(key=lambda item: item["path"])
    body = json.dumps({"collection": SCHEMA_COLLECTION, "fields": items}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _dict_fingerprint_payload(spec: Dict[str, Any]) -> Dict[str, Any]:
    keys = (
        "path",
        "type",
        "required",
        "nullable",
        "default",
        "defaultIsSafe",
        "constraints",
        "sensitive",
        "backfill",
        "enumValues",
    )
    payload = {key: _json_safe(spec.get(key)) for key in keys}
    payload["constraints"] = spec.get("constraints") or {}
    payload["enumValues"] = list(spec.get("enumValues") or [])
    return payload


def plan_fingerprint(changes: Iterable[Dict[str, Any]]) -> str:
    """
    Fingerprint of the exact migration plan an admin approves.

    Bound to the operations and the field definitions — not to live document
    counts — so unrelated data churn cannot silently invalidate an approval,
    while any change of type, default, requiredness, protection or operation
    does.
    """
    items = []
    for change in changes:
        items.append(
            {
                "kind": change.get("kind"),
                "path": change.get("path"),
                "appType": change.get("appType"),
                "required": bool(change.get("required")),
                "sensitive": bool(change.get("sensitive")),
                "default": _json_safe(change.get("default")),
                "operations": change.get("operations") or [],
            }
        )
    items.sort(key=lambda item: (item["path"], item["kind"]))
    body = json.dumps(items, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


# Paths approved as schema version 1.0.0. A field added to USER_SCHEMA below is
# part of the *application definition* but is NOT active until an administrator
# approves and activates it: registration and migrations read the active schema,
# never the code definition directly.
BASELINE_APPROVED_PATHS = frozenset(
    {
        "email",
        "firebaseUid",
        "roles",
        "isAdmin",
        "emailVerified",
        "profile.businessName",
        "profile.phone",
        "profile.city",
        "profile.state",
        "profile.pincode",
        "profile.address",
        "profile.latitude",
        "profile.longitude",
        "gst.number",
        "gst.status",
        "gst.verified",
        "accountStatus",
        "isActive",
        "canLogin",
        "deletedAt",
        "deletionReason",
        "subscription.plan",
        "subscription.status",
        "subscription.startDate",
        "subscription.trialEndsAt",
        "subscription.endDate",
        "subscription.inquiryLimit",
        "subscription.enquiriesThisMonth",
        "subscription.enquiriesResetAt",
        "isSeller",
        "sellerStatus",
        "sellerSlug",
        "favourites",
        "recentSearches",
        "ownerName",
        "gstDocument",
        "gstStatus",
        "createdAt",
        "updatedAt",
    }
)


def baseline_schema_dicts() -> List[Dict[str, Any]]:
    """The approved baseline (schema version 1.0.0) — what is active by default."""
    return [spec.to_dict() for spec in USER_SCHEMA if spec.path in BASELINE_APPROVED_PATHS]


# Fields a developer has introduced in the application definition (a new
# Pydantic field, a new key written by a document builder) but which no
# administrator has approved yet. They are DETECTED and PROPOSED; they are not
# active, so registration and migrations ignore them until approval.
_EXTRA_APPLICATION_FIELDS: List[FieldSpec] = []


def register_application_field(spec: FieldSpec) -> None:
    """Declare a new application-side field (proposal input only)."""
    if any(existing.path == spec.path for existing in _EXTRA_APPLICATION_FIELDS):
        _EXTRA_APPLICATION_FIELDS[:] = [s for s in _EXTRA_APPLICATION_FIELDS if s.path != spec.path]
    _EXTRA_APPLICATION_FIELDS.append(spec)


def clear_application_fields() -> None:
    _EXTRA_APPLICATION_FIELDS.clear()


def application_schema_dicts() -> List[Dict[str, Any]]:
    """Everything the application declares: the approved baseline plus candidates."""
    approved = [spec.to_dict() for spec in USER_SCHEMA]
    extras = [spec.to_dict() for spec in _EXTRA_APPLICATION_FIELDS if spec.path not in USER_SCHEMA_BY_PATH]
    return approved + extras


def extension_allowed(spec: Dict[str, Any]) -> bool:
    """A newly detected field may become part of the approved schema only if it
    is not a protected business field and carries a declared type."""
    path = str(spec.get("path") or "")
    if not path or is_protected(path):
        return False
    return bool(spec.get("type"))


__all__ = [
    "SCHEMA_VERSION",
    "SCHEMA_COLLECTION",
    "CONTAINER_PATHS",
    "FieldSpec",
    "USER_SCHEMA",
    "USER_SCHEMA_BY_PATH",
    "PROTECTED_PATHS",
    "PROTECTED_PREFIXES",
    "INPUT_EXCLUDED_PREFIXES",
    "is_protected",
    "schema_fingerprint",
    "plan_fingerprint",
    "BASELINE_APPROVED_PATHS",
    "baseline_schema_dicts",
    "application_schema_dicts",
    "register_application_field",
    "clear_application_fields",
    "extension_allowed",
]