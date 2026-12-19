"""
SCHEMA DETECTION SERVICE — application schema vs the actual ``users`` documents
==============================================================================

Read-only. Detection never writes a user document and never executes a
migration; it produces a ``schemaChangeRequests`` proposal for an administrator.

Accuracy rules
--------------
* The database side comes from a collection-wide aggregation (``$facet`` with a
  single ``$group`` of counters plus one key inventory), never from a sample
  document. Presence, nulls, type distribution, constraint violations and
  unknown fields are all counted over every document.
* The application side comes from ``schema_state_service.get_active_schema``:
  the baseline registry merged with approved/active extension fields. A new
  field is *proposed*, never activated, by being detected.
* Protected business fields (``roles``, ``sellerStatus``, ``gst.*``,
  ``accountStatus``, ``isActive``, ``deletedAt``, ``subscription.*`` …) are
  reported separately as informational gaps and are never turned into an
  executable operation. A buyer account legitimately has no ``sellerStatus``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

from bson import ObjectId

from services.schema_registry import (
    CONTAINER_PATHS,
    SCHEMA_COLLECTION,
    SCHEMA_VERSION,
    USER_SCHEMA_BY_PATH,
    is_protected,
    plan_fingerprint,
    schema_fingerprint,
)
from services.schema_registry import application_schema_dicts
from services.schema_state_service import (
    SCHEMA_CHANGE_REQUESTS,
    now_iso,
    get_active_schema,
)

TRACKED_MONGO_TYPES = (
    "string",
    "int",
    "long",
    "double",
    "decimal",
    "bool",
    "date",
    "array",
    "object",
    "null",
    "objectId",
    "binData",
)

_TYPE_MAP: Dict[str, set] = {
    "string": {"string"},
    "enum": {"string"},
    "int": {"int", "long"},
    "float": {"double", "int", "long", "decimal"},
    "bool": {"bool"},
    "datetime": {"date"},
    "array": {"array"},
    "object": {"object"},
}

_SCALAR_TYPES = {"string", "enum", "int", "float", "bool", "datetime"}


def _allowed_types(field: Dict[str, Any]) -> set:
    return _TYPE_MAP.get(str(field.get("type") or "string"), {"string"})


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# 1. Collection-wide statistics (read-only)
# ---------------------------------------------------------------------------
async def collect_stats(
    db,
    fields: Sequence[Dict[str, Any]],
    collection: str = SCHEMA_COLLECTION,
) -> Dict[str, Any]:
    """One collection scan for presence/null/type/violation counts per field."""
    unique_fields: List[Dict[str, Any]] = []
    seen = set()
    for field in fields:
        path = field.get("path")
        if path and path not in seen:
            seen.add(path)
            unique_fields.append(field)

    counters: Dict[str, Any] = {"_id": None, "__total": {"$sum": 1}}
    for index, field in enumerate(unique_fields):
        path = field["path"]
        ref = "$" + path
        missing = {"$eq": [{"$type": ref}, "missing"]}
        counters[f"p{index}__present"] = {"$sum": {"$cond": [{"$not": [missing]}, 1, 0]}}
        counters[f"p{index}__null"] = {
            "$sum": {"$cond": [{"$and": [{"$not": [missing]}, {"$eq": [ref, None]}]}, 1, 0]}
        }
        for mongo_type in TRACKED_MONGO_TYPES:
            counters[f"p{index}__t_{mongo_type}"] = {
                "$sum": {"$cond": [{"$eq": [{"$type": ref}, mongo_type]}, 1, 0]}
            }
        invalid_expr = _invalid_expr(field)
        if invalid_expr:
            counters[f"p{index}__invalid"] = {"$sum": {"$cond": [invalid_expr, 1, 0]}}

    key_arrays: List[Any] = [
        {"$map": {"input": {"$objectToArray": "$$ROOT"}, "as": "entry", "in": "$$entry.k"}}
    ]
    for container in CONTAINER_PATHS:
        key_arrays.append(
            {
                "$map": {
                    "input": {
                        "$objectToArray": {
                            "$cond": [{"$eq": [{"$type": f"${container}"}, "object"]}, f"${container}", {}]
                        }
                    },
                    "as": "entry",
                    "in": {"$concat": [f"{container}.", "$$entry.k"]},
                }
            }
        )

    pipeline = [
        {
            "$facet": {
                "main": [{"$group": counters}],
                "keys": [
                    {"$project": {"entries": {"$concatArrays": key_arrays}}},
                    {"$unwind": "$entries"},
                    {"$group": {"_id": "$entries", "n": {"$sum": 1}}},
                ],
            }
        }
    ]
    result = await db[collection].aggregate(pipeline, allowDiskUse=True).to_list(length=1)
    facet = result[0] if result else {}
    main = (facet.get("main") or [{}])[0]
    total = int(main.get("__total") or 0)

    stats_fields: Dict[str, Any] = {}
    for index, field in enumerate(unique_fields):
        path = field["path"]
        present = int(main.get(f"p{index}__present") or 0)
        nulls = int(main.get(f"p{index}__null") or 0)
        types = {
            mongo_type: int(main.get(f"p{index}__t_{mongo_type}") or 0)
            for mongo_type in TRACKED_MONGO_TYPES
            if int(main.get(f"p{index}__t_{mongo_type}") or 0) > 0
        }
        stats_fields[path] = {
            "present": present,
            "missing": max(total - present, 0),
            "null": nulls,
            "types": types,
            "invalid": int(main.get(f"p{index}__invalid") or 0),
        }

    database_keys = {entry["_id"]: int(entry.get("n") or 0) for entry in facet.get("keys") or [] if entry.get("_id")}

    return {
        "collection": collection,
        "totalDocuments": total,
        "fields": stats_fields,
        "databaseKeys": database_keys,
        "scannedAt": now_iso(),
    }


def _invalid_expr(field: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Mongo expression true only for a present-but-invalid value."""
    path = field.get("path")
    spec = USER_SCHEMA_BY_PATH.get(path) if path else None
    if spec is not None and spec.invalidExpr:
        return spec.invalidExpr

    constraints = field.get("constraints") or {}
    ref = "$" + str(path)
    is_string = {"$eq": [{"$type": ref}, "string"]}
    pattern = constraints.get("pattern")
    if pattern and str(field.get("type")) in ("string", "enum"):
        return {
            "$and": [
                is_string,
                {"$not": [{"$regexMatch": {"input": ref, "regex": str(pattern)}}]},
            ]
        }
    if constraints.get("min") is not None or constraints.get("max") is not None:
        clauses: List[Any] = []
        if constraints.get("min") is not None:
            clauses.append({"$lt": [ref, constraints["min"]]})
        if constraints.get("max") is not None:
            clauses.append({"$gt": [ref, constraints["max"]]})
        return {
            "$and": [
                {"$in": [{"$type": ref}, ["int", "long", "double", "decimal"]]},
                {"$or": clauses},
            ]
        }
    enum_values = field.get("enumValues") or []
    if field.get("type") == "enum" and enum_values:
        return {
            "$and": [
                is_string,
                {"$not": [{"$in": [ref, list(enum_values)]}]},
            ]
        }
    return None


# ---------------------------------------------------------------------------
# 2. Proposal generation (no writes to users)
# ---------------------------------------------------------------------------
def _change(
    *,
    kind: str,
    path: str,
    field: Dict[str, Any],
    stats_field: Dict[str, Any],
    reason: str,
    risk: str,
    operations: Optional[List[Dict[str, Any]]] = None,
    affected: int = 0,
    manual_review: int = 0,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    change = {
        "kind": kind,
        "path": path,
        "collection": SCHEMA_COLLECTION,
        "appType": field.get("type"),
        "dbTypes": stats_field.get("types") or {},
        "required": bool(field.get("required")),
        "nullable": bool(field.get("nullable", True)),
        "sensitive": is_protected(path),
        "default": field.get("default"),
        "defaultIsSafe": bool(field.get("defaultIsSafe")),
        "enumValues": list(field.get("enumValues") or []),
        "dbPresent": stats_field.get("present", 0),
        "dbMissing": stats_field.get("missing", 0),
        "dbNull": stats_field.get("null", 0),
        "dbInvalid": stats_field.get("invalid", 0),
        "affectedCount": affected,
        "manualReviewCount": manual_review,
        "risk": risk,
        "reason": reason,
        "operations": operations or [],
        "rollbackStrategy": (
            "unset_path_when_value_still_equals_approved_default" if operations else "not_applicable"
        ),
        "source": {
            "model": field.get("sourceModel"),
            "location": field.get("sourceLocation"),
        },
    }
    if extra:
        change.update(extra)
    return change


def build_proposal(stats: Dict[str, Any], active: Dict[str, Any]) -> Dict[str, Any]:
    """
    Compare the application schema with the measured collection.

    ``active['fields']`` carries only approved fields. Application-side
    candidates (a developer-introduced field) arrive as ``pendingFields``: they
    are always proposed, never assumed active.
    """
    total = int(stats.get("totalDocuments") or 0)
    fields = list(active.get("fields") or [])
    seen_paths = {field.get("path") for field in fields}
    candidates = [field for field in active.get("pendingFields") or [] if field.get("path") not in seen_paths]
    fields.extend(candidates)
    changes: List[Dict[str, Any]] = []
    informational: List[Dict[str, Any]] = []

    for field in fields:
        path = field.get("path")
        if not path:
            continue
        measured = (stats.get("fields") or {}).get(path) or {
            "present": 0,
            "missing": total,
            "null": 0,
            "types": {},
            "invalid": 0,
        }
        allowed = _allowed_types(field)
        observed = {name: count for name, count in (measured.get("types") or {}).items() if name != "missing"}
        wrong_type = sum(count for name, count in observed.items() if name not in allowed and name != "null")
        nulls = int(measured.get("null") or 0)
        present = int(measured.get("present") or 0)
        missing = int(measured.get("missing") or 0)
        invalid = int(measured.get("invalid") or 0)
        # An approved explicit null default ({"profile.x": null}) is a valid,
        # safe operation: it makes "missing" an explicit, queryable null.
        safe_default = bool(field.get("defaultIsSafe"))

        if is_protected(path):
            if missing or nulls or wrong_type or invalid:
                informational.append(
                    {
                        "path": path,
                        "collection": SCHEMA_COLLECTION,
                        "appType": field.get("type"),
                        "dbPresent": present,
                        "dbMissing": missing,
                        "dbNull": nulls,
                        "dbTypes": observed,
                        "dbInvalid": invalid,
                        "protected": True,
                        "note": (
                            "Business/authorization field. Reported for visibility only — "
                            "never defaulted, backfilled, renamed or removed by schema synchronization."
                        ),
                    }
                )
            continue

        if total == 0:
            continue

        if present == 0:
            if safe_default:
                changes.append(
                    _change(
                        kind="add_field",
                        path=path,
                        field=field,
                        stats_field=measured,
                        reason="Field is defined in the application schema but no document contains it.",
                        risk="low",
                        operations=[{"op": "set_missing", "path": path, "value": field.get("default")}],
                        affected=missing,
                    )
                )
            else:
                changes.append(
                    _change(
                        kind="add_field",
                        path=path,
                        field=field,
                        stats_field=measured,
                        reason=(
                            "Field is defined in the application schema, missing everywhere, and has no safe "
                            "automatic default. A valid backfill plan is required before any write."
                        ),
                        risk="high",
                        affected=0,
                        manual_review=missing,
                        extra={"backfillRequired": True},
                    )
                )
            continue

        if missing and field.get("required") and not safe_default:
            changes.append(
                _change(
                    kind="backfill_missing",
                    path=path,
                    field=field,
                    stats_field=measured,
                    reason="Required field is absent on some documents and has no safe automatic default.",
                    risk="high",
                    manual_review=missing,
                    extra={"backfillRequired": True},
                )
            )
        elif missing and safe_default:
            changes.append(
                _change(
                    kind="backfill_missing",
                    path=path,
                    field=field,
                    stats_field=measured,
                    reason="Optional field with a safe default is absent on some documents.",
                    risk="low",
                    operations=[{"op": "set_missing", "path": path, "value": field.get("default")}],
                    affected=missing,
                )
            )
        elif missing:
            changes.append(
                _change(
                    kind="backfill_missing",
                    path=path,
                    field=field,
                    stats_field=measured,
                    reason="Field is absent on some documents and no safe automatic default exists.",
                    risk="medium",
                    manual_review=missing,
                    extra={"backfillRequired": True},
                )
            )

        if nulls and not field.get("nullable", True):
            changes.append(
                _change(
                    kind="null_values",
                    path=path,
                    field=field,
                    stats_field=measured,
                    reason="Field is declared non-nullable but explicitly null on some documents.",
                    risk="high",
                    manual_review=nulls,
                )
            )
        if wrong_type:
            changes.append(
                _change(
                    kind="type_mismatch",
                    path=path,
                    field=field,
                    stats_field=measured,
                    reason=(
                        "Stored BSON type is incompatible with the application type "
                        f"({', '.join(sorted(observed))} vs {field.get('type')})."
                    ),
                    risk="high",
                    manual_review=wrong_type,
                )
            )
        if invalid:
            changes.append(
                _change(
                    kind="incompatible_values",
                    path=path,
                    field=field,
                    stats_field=measured,
                    reason="Values violate the declared constraints (pattern/min/max/enum).",
                    risk="medium",
                    manual_review=invalid,
                )
            )

    known_paths = {field.get("path") for field in fields}
    known_paths.update(active.get("observedPaths") or [])
    container_names = {container.split(".")[0] for container in CONTAINER_PATHS}
    for key, count in sorted((stats.get("databaseKeys") or {}).items()):
        if key in known_paths or key in container_names or key.startswith("_"):
            continue
        changes.append(
            {
                "kind": "unknown_database_field",
                "path": key,
                "collection": SCHEMA_COLLECTION,
                "appType": None,
                "dbTypes": {},
                "required": False,
                "nullable": True,
                "sensitive": is_protected(key),
                "default": None,
                "defaultIsSafe": False,
                "enumValues": [],
                "dbPresent": count,
                "dbMissing": max(total - count, 0),
                "dbNull": 0,
                "dbInvalid": 0,
                "affectedCount": count,
                "manualReviewCount": count,
                "risk": "low",
                "reason": (
                    "Document field not present in the approved application schema. "
                    "Detected for review; schema synchronization never deletes a field."
                ),
                "operations": [],
                "rollbackStrategy": "not_applicable",
                "source": {"model": None, "location": None},
            }
        )

    schema_fp = active.get("fingerprint") or schema_fingerprint(fields)
    executable = [change for change in changes if change.get("operations")]
    manual = [change for change in changes if change.get("manualReviewCount")]
    documents_affected = sum(change.get("affectedCount") or 0 for change in executable)
    summary = {
        "totalDocuments": total,
        "changeCount": len(changes),
        "executableChangeCount": len(executable),
        "manualReviewChangeCount": len(manual),
        "documentsAffected": documents_affected,
        "documentsNeedingManualReview": sum(change.get("manualReviewCount") or 0 for change in manual),
        "informationalGapCount": len(informational),
    }
    risk = "low"
    if any(change.get("risk") == "medium" for change in changes):
        risk = "medium"
    if any(change.get("risk") == "high" for change in changes):
        risk = "high"

    return {
        "collection": SCHEMA_COLLECTION,
        "schemaVersion": active.get("schemaVersion") or SCHEMA_VERSION,
        "schemaFingerprint": schema_fp,
        "planFingerprint": plan_fingerprint(changes),
        "appSchemaSource": "backend/services/schema_registry.py (baseline + approved extensions)",
        "changes": changes,
        "informationalGaps": informational,
        "summary": summary,
        "risk": risk,
    }


# ---------------------------------------------------------------------------
# 3. Persist a pending proposal (never a migration)
# ---------------------------------------------------------------------------
def schema_comparison_view(active: Dict[str, Any]) -> Dict[str, Any]:
    """
    Build the application side of the comparison: the approved/active fields
    plus every application-side candidate (code-introduced, not yet approved).
    """
    approved_paths = {field.get("path") for field in active.get("fields") or []}
    pending = [field for field in application_schema_dicts() if field.get("path") not in approved_paths]
    return {
        **active,
        "pendingFields": pending,
        "observedPaths": sorted(approved_paths),
        "applicationFingerprint": schema_fingerprint(list(active.get("fields") or []) + pending),
    }


async def detect(db, admin: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Run detection and record/refresh a pending ``schemaChangeRequests`` entry.

    Detection NEVER executes a migration and NEVER activates a schema.
    """
    active = schema_comparison_view(await get_active_schema(db))
    stats = await collect_stats(db, list(active["fields"]) + list(active["pendingFields"]))
    proposal = build_proposal(stats, active)
    proposal["applicationFingerprint"] = active["applicationFingerprint"]
    proposal.update(
        {
            "status": "pending",
            "detectionTimestamp": now_iso(),
            "detectedAt": _now(),
            "detectionStats": {
                "scannedAt": stats.get("scannedAt"),
                "totalDocuments": stats.get("totalDocuments"),
                "databaseKeyCount": len(stats.get("databaseKeys") or {}),
            },
            "detectedBy": (
                {"adminId": str(admin.get("_id")), "email": admin.get("email")} if admin else None
            ),
        }
    )

    existing = await db[SCHEMA_CHANGE_REQUESTS].find_one(
        {"collection": SCHEMA_COLLECTION, "status": "pending", "planFingerprint": proposal["planFingerprint"]}
    )
    if existing:
        await db[SCHEMA_CHANGE_REQUESTS].update_one(
            {"_id": existing["_id"]},
            {
                "$set": {
                    "changes": proposal["changes"],
                    "informationalGaps": proposal["informationalGaps"],
                    "summary": proposal["summary"],
                    "risk": proposal["risk"],
                    "schemaFingerprint": proposal["schemaFingerprint"],
                    "detectionTimestamp": proposal["detectionTimestamp"],
                    "detectedAt": proposal["detectedAt"],
                    "detectionStats": proposal["detectionStats"],
                    "detectedBy": proposal["detectedBy"],
                    "revision": int(existing.get("revision") or 1) + 1,
                }
            },
        )
        proposal["_id"] = existing["_id"]
        proposal["revision"] = int(existing.get("revision") or 1) + 1
        proposal["refreshed"] = True
        return proposal

    proposal["_id"] = ObjectId()
    proposal["revision"] = 1
    proposal["createdAt"] = _now()
    proposal["refreshed"] = False
    await db[SCHEMA_CHANGE_REQUESTS].insert_one(dict(proposal))
    return proposal


async def get_proposal(db, proposal_id: ObjectId) -> Optional[Dict[str, Any]]:
    return await db[SCHEMA_CHANGE_REQUESTS].find_one({"_id": proposal_id, "collection": SCHEMA_COLLECTION})


async def list_proposals(db, status: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    query: Dict[str, Any] = {"collection": SCHEMA_COLLECTION}
    if status:
        query["status"] = status
    cursor = db[SCHEMA_CHANGE_REQUESTS].find(query).sort("detectionTimestamp", -1).limit(limit)
    return [doc async for doc in cursor]


def current_plan_fingerprint(active: Dict[str, Any], stats: Dict[str, Any]) -> str:
    """Fingerprint of the plan detection would produce right now."""
    return build_proposal(stats, active)["planFingerprint"]


async def recompute_plan(db) -> Dict[str, Any]:
    active = schema_comparison_view(await get_active_schema(db, use_cache=False))
    stats = await collect_stats(db, list(active["fields"]) + list(active["pendingFields"]))
    proposal = build_proposal(stats, active)
    proposal["applicationFingerprint"] = active["applicationFingerprint"]
    return proposal


__all__ = [
    "collect_stats",
    "schema_comparison_view",
    "build_proposal",
    "detect",
    "get_proposal",
    "list_proposals",
    "recompute_plan",
    "current_plan_fingerprint",
    "TRACKED_MONGO_TYPES",
]