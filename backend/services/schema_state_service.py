"""
SCHEMA STATE SERVICE — approved / active schema state for the centralized
schema evolution capability.

Three states are kept distinct (never collapsed):

- ``proposed``  : a pending ``schemaChangeRequests`` document produced by
                  detection. It affects nothing.
- ``approved``  : an admin approved the exact proposal (fingerprint-bound); a
                  ``schemaRegistry`` version document exists, but registration
                  still uses the previous schema until activation.
- ``active``    : the approved version is the one registration, profile
                  updates, validation and future migrations derive from.

``appliedMigrationVersion`` records which approved version's migration has
actually been executed against existing documents.

Collections (camelCase to match the existing database conventions):
``schemaRegistry``, ``schemaChangeRequests``, ``schemaMigrationRuns``,
``schemaMigrationLogs``, ``schemaMigrationApprovals``.
Admin audit logging reuses the existing ``adminAuditLogs`` collection through
``services.admin_audit_service.AdminAuditService`` — this service does not
implement its own audit trail.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from bson import ObjectId

from services.schema_registry import (
    CONTAINER_PATHS,
    SCHEMA_COLLECTION,
    SCHEMA_VERSION,
    USER_SCHEMA,
    baseline_schema_dicts,
    is_protected,
    plan_fingerprint,
    schema_fingerprint,
)

SCHEMA_REGISTRY = "schemaRegistry"
SCHEMA_CHANGE_REQUESTS = "schemaChangeRequests"
SCHEMA_MIGRATION_RUNS = "schemaMigrationRuns"
SCHEMA_MIGRATION_LOGS = "schemaMigrationLogs"
SCHEMA_MIGRATION_APPROVALS = "schemaMigrationApprovals"

STATE_KIND = "schema_state"
VERSION_KIND = "schema_version"

_CACHE_TTL_SECONDS = 30.0
_active_schema_cache: Dict[str, Any] = {"key": None, "at": 0.0, "value": None}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return _now().isoformat()


def invalidate_active_schema_cache() -> None:
    _active_schema_cache["key"] = None
    _active_schema_cache["at"] = 0.0
    _active_schema_cache["value"] = None


async def ensure_indexes(db) -> None:
    await db[SCHEMA_CHANGE_REQUESTS].create_index(
        [("collection", 1), ("status", 1), ("detectionTimestamp", -1)], name="schema_change_status_idx"
    )
    await db[SCHEMA_CHANGE_REQUESTS].create_index(
        [("collection", 1), ("planFingerprint", 1), ("status", 1)], name="schema_change_plan_idx"
    )
    await db[SCHEMA_REGISTRY].create_index(
        [("collection", 1), ("kind", 1), ("status", 1)], name="schema_registry_kind_idx"
    )
    await db[SCHEMA_MIGRATION_RUNS].create_index(
        [("changeRequestId", 1), ("startedAt", -1)], name="schema_run_request_idx"
    )
    await db[SCHEMA_MIGRATION_LOGS].create_index(
        [("runId", 1), ("path", 1)], name="schema_log_run_idx"
    )
    await db[SCHEMA_MIGRATION_APPROVALS].create_index(
        [("changeRequestId", 1), ("approvedAt", -1)], name="schema_approval_request_idx"
    )


async def get_state(db) -> Dict[str, Any]:
    state = await db[SCHEMA_REGISTRY].find_one({"collection": SCHEMA_COLLECTION, "kind": STATE_KIND, "scope": "active"})
    if not state:
        return {
            "activeVersionId": None,
            "activeVersion": SCHEMA_VERSION,
            "activeFingerprint": schema_fingerprint(),
            "appliedMigrationVersion": None,
            "appliedMigrationRunId": None,
        }
    return state


async def _write_state(db, **updates) -> Dict[str, Any]:
    updates["updatedAt"] = _now()
    await db[SCHEMA_REGISTRY].update_one(
        {"collection": SCHEMA_COLLECTION, "kind": STATE_KIND, "scope": "active"},
        {
            "$set": updates,
            "$setOnInsert": {"collection": SCHEMA_COLLECTION, "kind": STATE_KIND, "scope": "active", "createdAt": _now()},
        },
        upsert=True,
    )
    invalidate_active_schema_cache()
    return await get_state(db)


async def get_active_schema(db, use_cache: bool = True) -> Dict[str, Any]:
    """
    The single authoritative schema used by detection, migration and the
    registration/profile-update paths.

    Returns ``{"fields": [...], "schemaVersion": str, "fingerprint": str,
    "source": "baseline"|"approved", "versionId": str|None}``.
    """
    cache_key = getattr(db, "name", "unknown")
    if use_cache and _active_schema_cache["key"] == cache_key and (
        time.monotonic() - _active_schema_cache["at"] < _CACHE_TTL_SECONDS
    ):
        return _active_schema_cache["value"]

    state = await get_state(db)
    version_id = state.get("activeVersionId")
    if version_id:
        version = await db[SCHEMA_REGISTRY].find_one({"_id": version_id, "status": "active"})
        if version:
            value = {
                "fields": version.get("fields") or baseline_schema_dicts(),
                "schemaVersion": version.get("version") or SCHEMA_VERSION,
                "fingerprint": version.get("fingerprint") or schema_fingerprint(version.get("fields") or []),
                "source": "approved",
                "versionId": str(version["_id"]),
                "changeRequestId": str(version.get("changeRequestId")) if version.get("changeRequestId") else None,
            }
            _active_schema_cache.update({"key": cache_key, "at": time.monotonic(), "value": value})
            return value

    value = {
        "fields": baseline_schema_dicts(),
        "schemaVersion": SCHEMA_VERSION,
        "fingerprint": schema_fingerprint(),
        "source": "baseline",
        "versionId": None,
        "changeRequestId": None,
    }
    _active_schema_cache.update({"key": cache_key, "at": time.monotonic(), "value": value})
    return value


def merged_fields(active_fields: List[Dict[str, Any]], proposal: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Fields of the schema a proposal would produce: the active schema plus the
    proposal's new field definitions. Protected fields never enter the merged
    schema from a proposal.
    """
    by_path = {field["path"]: dict(field) for field in active_fields}
    for change in proposal.get("changes") or []:
        path = change.get("path")
        if not path or change.get("kind") not in ("add_field", "backfill_missing", "type_mismatch", "rename_field"):
            continue
        if is_protected(path):
            continue
        if change.get("kind") == "rename_field":
            target = change.get("targetPath")
            if not target or is_protected(target):
                continue
            by_path[target] = {
                "path": target,
                "type": change.get("appType") or "string",
                "required": False,
                "nullable": True,
                "default": None,
                "defaultIsSafe": True,
                "constraints": {},
                "sourceModel": "schemaChangeRequests",
                "sourceLocation": f"schemaChangeRequests/{proposal.get('_id')}",
                "sensitive": False,
                "backfill": "safe_default",
                "enumValues": [],
            }
            continue
        existing = by_path.get(path) or {}
        by_path[path] = {
            "path": path,
            "type": change.get("appType") or existing.get("type") or "string",
            "required": bool(change.get("required", existing.get("required", False))),
            "nullable": bool(change.get("nullable", True)),
            "default": change.get("default", existing.get("default")),
            "defaultIsSafe": bool(change.get("defaultIsSafe", True)),
            "constraints": change.get("constraints") or existing.get("constraints") or {},
            "sourceModel": "schemaChangeRequests",
            "sourceLocation": f"schemaChangeRequests/{proposal.get('_id')}",
            "sensitive": False,
            "backfill": change.get("backfill") or existing.get("backfill") or "safe_default",
            "enumValues": list(change.get("enumValues") or existing.get("enumValues") or []),
        }
    return sorted(by_path.values(), key=lambda field: field["path"])


async def record_approval(db, proposal: Dict[str, Any], admin: Dict[str, Any], note: Optional[str]) -> Dict[str, Any]:
    """
    Persist an approval bound to the proposal's exact fingerprint, and create
    the corresponding (not yet active) schema version document.
    """
    active = await get_active_schema(db)
    fields = merged_fields(active["fields"], proposal)
    new_fingerprint = schema_fingerprint(fields)
    version_name = f"{active['schemaVersion']}+{str(proposal['_id'])[-6:]}"

    approval = {
        "_id": ObjectId(),
        "changeRequestId": proposal["_id"],
        "collection": SCHEMA_COLLECTION,
        "schemaFingerprint": proposal.get("schemaFingerprint"),
        "planFingerprint": proposal.get("planFingerprint"),
        "approvedFields": [
            {
                "path": change.get("path"),
                "kind": change.get("kind"),
                "type": change.get("appType"),
                "required": change.get("required"),
                "default": change.get("default"),
            }
            for change in proposal.get("changes") or []
        ],
        "approvedOperations": [
            operation
            for change in proposal.get("changes") or []
            for operation in (change.get("operations") or [])
        ],
        "approvedBy": {"adminId": str(admin.get("_id")), "email": admin.get("email")},
        "approvedAt": _now(),
        "note": note,
        "migrationVersion": version_name,
        "nextSchemaFingerprint": new_fingerprint,
    }
    await db[SCHEMA_MIGRATION_APPROVALS].insert_one(approval)

    version = {
        "_id": ObjectId(),
        "collection": SCHEMA_COLLECTION,
        "kind": VERSION_KIND,
        "version": version_name,
        "fingerprint": new_fingerprint,
        "fields": fields,
        "status": "approved",
        "changeRequestId": proposal["_id"],
        "planFingerprint": proposal.get("planFingerprint"),
        "approvalId": approval["_id"],
        "approvedBy": {"adminId": str(admin.get("_id")), "email": admin.get("email")},
        "approvedAt": approval["approvedAt"],
        "createdAt": _now(),
    }
    await db[SCHEMA_REGISTRY].insert_one(version)
    return {"approvalId": str(approval["_id"]), "versionId": str(version["_id"]), "version": version_name}


async def activate_version(db, change_request_id: ObjectId, admin: Dict[str, Any]) -> Dict[str, Any]:
    """Promote the approved version to active: registration now uses it."""
    version = await db[SCHEMA_REGISTRY].find_one(
        {"collection": SCHEMA_COLLECTION, "kind": VERSION_KIND, "changeRequestId": change_request_id, "status": "approved"}
    )
    if not version:
        return {"activated": False, "reason": "no_approved_version"}
    await db[SCHEMA_REGISTRY].update_many(
        {"collection": SCHEMA_COLLECTION, "kind": VERSION_KIND, "status": "active"},
        {"$set": {"status": "superseded", "supersededAt": _now()}},
    )
    await db[SCHEMA_REGISTRY].update_one(
        {"_id": version["_id"]},
        {
            "$set": {
                "status": "active",
                "activatedAt": _now(),
                "activatedBy": {"adminId": str(admin.get("_id")), "email": admin.get("email")},
            }
        },
    )
    state = await _write_state(
        db,
        activeVersionId=version["_id"],
        activeVersion=version["version"],
        activeFingerprint=version["fingerprint"],
    )
    return {"activated": True, "version": version["version"], "schemaFingerprint": version["fingerprint"], "state": state}


async def record_applied_migration(db, run: Dict[str, Any]) -> None:
    await _write_state(
        db,
        appliedMigrationVersion=run.get("migrationVersion"),
        appliedMigrationRunId=str(run.get("_id")),
        appliedMigrationAt=_now(),
    )


async def history(db, limit: int = 50) -> List[Dict[str, Any]]:
    cursor = (
        db[SCHEMA_REGISTRY]
        .find({"collection": SCHEMA_COLLECTION, "kind": VERSION_KIND})
        .sort("createdAt", -1)
        .limit(limit)
    )
    return [doc async for doc in cursor]


__all__ = [
    "SCHEMA_REGISTRY",
    "SCHEMA_CHANGE_REQUESTS",
    "SCHEMA_MIGRATION_RUNS",
    "SCHEMA_MIGRATION_LOGS",
    "SCHEMA_MIGRATION_APPROVALS",
    "STATE_KIND",
    "VERSION_KIND",
    "CONTAINER_PATHS",
    "ensure_indexes",
    "get_state",
    "get_active_schema",
    "merged_fields",
    "record_approval",
    "activate_version",
    "record_applied_migration",
    "invalidate_active_schema_cache",
    "history",
    "now_iso",
    "plan_fingerprint",
    "USER_SCHEMA",
]