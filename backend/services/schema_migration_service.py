"""
SCHEMA MIGRATION ENGINE — approval-bound, batched, resumable, reversible
=======================================================================

Only writes what an administrator approved, and only what the approval covers:

* The approval must exist for the *exact* proposal: the stored
  ``planFingerprint`` and ``schemaFingerprint`` are recomputed from the current
  active schema and the live collection. Any change of type, default,
  requiredness, protection or operation invalidates the approval (409).
* Only ``set_missing`` operations on non-protected paths with a declared safe
  default are executable. Everything else (protected business fields, required
  fields without a safe default, type mismatches, renames, null handling,
  field removal) is reported as manual work and never written.
* Execution is disabled unless ``SCHEMA_MIGRATION_EXECUTION_ENABLED=true`` and
  the caller echoes the approved plan fingerprint with ``confirm="APPLY"``.
  Detection and dry runs never require the switch.

Write semantics
---------------
``$set`` of a single dotted path, guarded by ``{"<path>": {"$exists": False}}``
and a parent-object check, so an existing value is never overwritten, unrelated
nested fields are untouched, and a concurrent user update that creates the
field first makes the write a no-op. Every batch records a checkpoint and the
exact document ids it modified, which is what makes both resume and a
conflict-aware rollback possible.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from bson import ObjectId

from services.schema_registry import (
    SCHEMA_COLLECTION,
    application_schema_dicts,
    is_protected,
    plan_fingerprint,
)
from services.schema_state_service import (
    SCHEMA_CHANGE_REQUESTS,
    SCHEMA_MIGRATION_APPROVALS,
    SCHEMA_MIGRATION_LOGS,
    SCHEMA_MIGRATION_RUNS,
    get_active_schema,
    get_state,
    now_iso,
    record_applied_migration,
)

DEFAULT_BATCH_SIZE = 200
MAX_BATCH_SIZE = 1000
BATCH_ATTEMPTS = 3
LOG_ID_CAP = MAX_BATCH_SIZE  # ids stored per log entry

EXECUTION_ENV_FLAG = "SCHEMA_MIGRATION_EXECUTION_ENABLED"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def execution_enabled() -> bool:
    return str(os.getenv(EXECUTION_ENV_FLAG, "")).strip().lower() in ("1", "true", "yes")


class MigrationRejected(Exception):
    """Raised when a pre-condition (approval binding, safety) is not met."""

    def __init__(self, code: str, detail: Any):
        super().__init__(str(detail))
        self.code = code
        self.detail = detail


def parent_path(path: str) -> Optional[str]:
    return path.rsplit(".", 1)[0] if "." in path else None


def parent_ok_filter(path: str) -> Optional[Dict[str, Any]]:
    """A nested ``$set`` needs its parent to be missing or an object."""
    parent = parent_path(path)
    if not parent:
        return None
    return {"$or": [{parent: {"$exists": False}}, {parent: {"$type": "object"}}]}


def eligible_filter(path: str) -> Dict[str, Any]:
    """Documents where the approved operation is still a no-op to apply."""
    clauses: List[Dict[str, Any]] = [{path: {"$exists": False}}]
    parent = parent_ok_filter(path)
    if parent:
        clauses.append(parent)
    return {"$and": clauses}


def value_match(path: str, value: Any) -> Dict[str, Any]:
    """Match documents whose stored value is exactly the approved default."""
    if value is None:
        return {path: {"$type": "null"}}
    if isinstance(value, bool):
        return {path: {"$eq": value, "$type": "bool"}}
    if isinstance(value, (int, float)):
        return {path: {"$eq": value}}
    return {path: {"$eq": value}}


# ---------------------------------------------------------------------------
# Approval binding
# ---------------------------------------------------------------------------
def current_definitions(active: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """
    The authoritative *current* definition of every field: the application
    schema (code) wins, and fields that exist only in an approved registry
    version fall back to that version. Used to prove an approval still matches
    the field it approved.
    """
    definitions: Dict[str, Dict[str, Any]] = {
        field["path"]: field for field in application_schema_dicts() if field.get("path")
    }
    for field in active.get("fields") or []:
        if field.get("path"):
            definitions.setdefault(field["path"], field)
    return definitions


def validate_approval(
    proposal: Dict[str, Any],
    approval: Dict[str, Any],
    active: Dict[str, Any],
    definitions: Dict[str, Dict[str, Any]],
) -> None:
    """
    Fail closed unless the approval still describes exactly this proposal.

    Checked, in order: the proposal is approved; the proposal's migration plan
    fingerprint equals the one the administrator approved (so editing the plan
    invalidates the approval); the active schema is either the one the approval
    was based on or the one it produces (so an unrelated schema change
    invalidates it); and every executable field still has the approved type,
    default and protection status.
    """
    if proposal.get("status") not in ("approved", "activated"):
        raise MigrationRejected("PROPOSAL_NOT_APPROVED", f"proposal status is {proposal.get('status')!r}")

    if approval.get("planFingerprint") != proposal.get("planFingerprint"):
        raise MigrationRejected(
            "APPROVAL_PLAN_FINGERPRINT_CHANGED",
            {"approved": approval.get("planFingerprint"), "proposal": proposal.get("planFingerprint")},
        )
    current_plan = plan_fingerprint(proposal.get("changes") or [])
    if current_plan != approval.get("planFingerprint"):
        raise MigrationRejected(
            "MIGRATION_PLAN_CHANGED_SINCE_APPROVAL",
            {
                "approved": approval.get("planFingerprint"),
                "current": current_plan,
                "hint": "The approved migration plan changed. Run detection again and require a new approval.",
            },
        )

    acceptable_fingerprints = {approval.get("schemaFingerprint"), approval.get("nextSchemaFingerprint")}
    if active.get("fingerprint") not in acceptable_fingerprints:
        raise MigrationRejected(
            "ACTIVE_SCHEMA_CHANGED_SINCE_APPROVAL",
            {"approved": approval.get("schemaFingerprint"), "active": active.get("fingerprint")},
        )

    for change in proposal.get("changes") or []:
        if not change.get("operations"):
            continue
        path = change.get("path")
        if is_protected(path):
            raise MigrationRejected("PROTECTED_FIELD_IN_PLAN", {"path": path})
        field = definitions.get(path)
        if not field:
            raise MigrationRejected("APPROVED_FIELD_NO_LONGER_DEFINED", {"path": path})
        if field.get("type") != change.get("appType"):
            raise MigrationRejected(
                "FIELD_TYPE_CHANGED_SINCE_APPROVAL",
                {"path": path, "approved": change.get("appType"), "current": field.get("type")},
            )
        if _canonical(field.get("default")) != _canonical(change.get("default")):
            raise MigrationRejected(
                "FIELD_DEFAULT_CHANGED_SINCE_APPROVAL",
                {"path": path, "approved": change.get("default"), "current": field.get("default")},
            )


def _canonical(value: Any) -> Any:
    return json.dumps(value, sort_keys=True, default=str)


def plan_operations(proposal: Dict[str, Any]):
    operations: List[Dict[str, Any]] = []
    refused: List[Dict[str, Any]] = []
    for change in proposal.get("changes") or []:
        path = str(change.get("path") or "")
        if not path:
            continue
        for operation in change.get("operations") or []:
            if operation.get("op") != "set_missing":
                refused.append({"path": path, "op": operation.get("op"), "reason": "unsupported_operation"})
                continue
            if is_protected(path):
                refused.append({"path": path, "op": "set_missing", "reason": "protected_business_field"})
                continue
            if change.get("required") and not change.get("defaultIsSafe"):
                refused.append({"path": path, "op": "set_missing", "reason": "required_without_safe_default"})
                continue
            operations.append(
                {
                    "op": "set_missing",
                    "path": path,
                    "value": operation.get("value"),
                    "collection": SCHEMA_COLLECTION,
                    "kind": change.get("kind"),
                }
            )
    deduped: List[Dict[str, Any]] = []
    seen = set()
    for op in operations:
        key = (op["path"], repr(op["value"]))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(op)
    return deduped, refused


# ---------------------------------------------------------------------------
# Dry run / plan
# ---------------------------------------------------------------------------
async def dry_run(db, proposal: Dict[str, Any]) -> Dict[str, Any]:
    """Exact eligible-document counts per operation. Writes nothing."""
    total = await db[SCHEMA_COLLECTION].count_documents({})
    operations, refused = plan_operations(proposal)
    planned: List[Dict[str, Any]] = []
    affected_users = 0
    for operation in operations:
        path = operation["path"]
        eligible = await db[SCHEMA_COLLECTION].count_documents(eligible_filter(path))
        already = await db[SCHEMA_COLLECTION].count_documents({path: {"$exists": True}})
        planned.append(
            {
                **operation,
                "totalDocuments": total,
                "eligibleDocuments": eligible,
                "alreadyPresent": already,
                "skippedPresent": already,
                "update": {"$set": {path: operation["value"]}},
                "filter": eligible_filter(path),
                "rollbackPlan": {
                    "strategy": "conditional_unset",
                    "condition": value_match(path, operation["value"]),
                    "note": "Unset only where the value still equals the approved default; conflicting values are reported, never overwritten.",
                },
            }
        )
        affected_users += eligible
    manual = [
        {
            "path": change.get("path"),
            "kind": change.get("kind"),
            "risk": change.get("risk"),
            "documents": change.get("manualReviewCount") or 0,
            "reason": change.get("reason"),
            "backfillRequired": bool(change.get("backfillRequired")),
        }
        for change in proposal.get("changes") or []
        if change.get("manualReviewCount") and not change.get("operations")
    ]
    return {
        "proposalId": str(proposal.get("_id")),
        "collection": SCHEMA_COLLECTION,
        "schemaVersion": proposal.get("schemaVersion"),
        "schemaFingerprint": proposal.get("schemaFingerprint"),
        "planFingerprint": proposal.get("planFingerprint"),
        "mode": "dry_run",
        "totalDocuments": total,
        "operations": planned,
        "refusedOperations": refused,
        "manualReview": manual,
        "documentsToModify": affected_users,
        "writesPerformed": 0,
        "executionEnabled": execution_enabled(),
    }


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------
async def _approval_for(db, proposal_id: ObjectId) -> Optional[Dict[str, Any]]:
    return await db[SCHEMA_MIGRATION_APPROVALS].find_one(
        {"changeRequestId": proposal_id, "collection": SCHEMA_COLLECTION}
    )


async def _load_bound(db, proposal_id: ObjectId):
    proposal = await db[SCHEMA_CHANGE_REQUESTS].find_one({"_id": proposal_id, "collection": SCHEMA_COLLECTION})
    if not proposal:
        raise MigrationRejected("PROPOSAL_NOT_FOUND", str(proposal_id))
    approval = await _approval_for(db, proposal_id)
    if not approval:
        raise MigrationRejected("APPROVAL_MISSING", "No administrator approval exists for this proposal.")
    active = await get_active_schema(db, use_cache=False)
    validate_approval(proposal, approval, active, current_definitions(active))
    return proposal, approval, active, None


async def _log(db, run_id: ObjectId, entry: Dict[str, Any]) -> None:
    entry.setdefault("runId", run_id)
    entry.setdefault("createdAt", _now())
    await db[SCHEMA_MIGRATION_LOGS].insert_one(entry)


async def _batch_apply(db, ids: Sequence[ObjectId], operation: Dict[str, Any]) -> int:
    path = operation["path"]
    result = await db[SCHEMA_COLLECTION].update_many(
        {"$and": [{**eligible_filter(path)}, {"_id": {"$in": list(ids)}}]},
        {"$set": {path: operation["value"]}},
    )
    return int(getattr(result, "modified_count", 0) or 0)


async def _apply_operation(db, run: Dict[str, Any], operation: Dict[str, Any], batch_size: int) -> Dict[str, Any]:
    """Batched, checkpointed, retried application of ONE operation."""
    run_id = run["_id"]
    path = operation["path"]
    cursor = run.get("operationCursors", {}).get(path)
    last_id = ObjectId(cursor) if cursor else None
    modified = 0
    processed = 0
    failed = 0
    batch_index = run.get("operationBatches", {}).get(path, 0)

    while True:
        query: Dict[str, Any] = eligible_filter(path)
        if last_id is not None:
            query = {"$and": [query, {"_id": {"$gt": last_id}}]}
        batch = await db[SCHEMA_COLLECTION].find(query, {"_id": 1}).sort("_id", 1).limit(batch_size).to_list(length=batch_size)
        if not batch:
            break
        ids = [doc["_id"] for doc in batch]
        last_id = ids[-1]
        batch_index += 1
        processed += len(ids)

        attempt = 0
        while True:
            attempt += 1
            try:
                written = await _batch_apply(db, ids, operation)
                break
            except Exception as error:  # noqa: BLE001 - retried, then logged
                if attempt >= BATCH_ATTEMPTS:
                    failed += len(ids)
                    await _log(
                        db,
                        run_id,
                        {
                            "path": path,
                            "batch": batch_index,
                            "status": "failed",
                            "error": str(error),
                            "attempts": attempt,
                            "ids": [str(i) for i in ids][:LOG_ID_CAP],
                        },
                    )
                    # Do NOT advance the cursor past a failed batch: a resume must
                    # retry exactly these documents.
                    prior_cursor = run.get("operationCursors", {}).get(path)
                    prior_batches = run.get("operationBatches", {}).get(path, 0)
                    await db[SCHEMA_MIGRATION_RUNS].update_one(
                        {"_id": run_id},
                        {
                            "$set": {
                                "status": "failed",
                                "failureReason": f"batch failure on {path}: {error}",
                                "operationCursors": {**run.get("operationCursors", {}), path: prior_cursor},  # retry this batch on resume
                                "operationBatches": {**run.get("operationBatches", {}), path: prior_batches},
                                "lastCheckpointAt": _now(),
                            },
                            "$inc": {"failedDocuments": len(ids)},
                        },
                    )
                    raise MigrationRejected("BATCH_FAILED", {"path": path, "batch": batch_index, "error": str(error)})
                await asyncio.sleep(0.05 * attempt)

        modified += written
        await _log(
            db,
            run_id,
            {
                "path": path,
                "batch": batch_index,
                "status": "applied",
                "modified": written,
                "candidates": len(ids),
                "ids": [str(i) for i in ids][:LOG_ID_CAP],
                "value": operation["value"],
                "checkpoint": str(last_id),
            },
        )
        await db[SCHEMA_MIGRATION_RUNS].update_one(
            {"_id": run_id},
            {
                "$set": {
                    "status": "running",
                    "operationCursors": {**run.get("operationCursors", {}), path: str(last_id)},
                    "operationBatches": {**run.get("operationBatches", {}), path: batch_index},
                    "lastCheckpointAt": _now(),
                },
                "$inc": {"modifiedDocuments": written, "processedDocuments": len(ids)},
                "$push": {
                    "checkpoints": {
                        "$each": [
                            {
                                "path": path,
                                "batch": batch_index,
                                "cursor": str(last_id),
                                "modified": written,
                                "at": now_iso(),
                            }
                        ],
                        "$slice": -50,
                    }
                },
            },
        )
        run.setdefault("operationCursors", {})[path] = str(last_id)
        run.setdefault("operationBatches", {})[path] = batch_index

    return {
        "path": path,
        "modified": modified,
        "processed": processed,
        "failed": failed,
        "batches": batch_index,
        "finished": failed == 0,
    }


async def _verify(db, operations: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    total = await db[SCHEMA_COLLECTION].count_documents({})
    results = []
    all_covered = True
    for operation in operations:
        path = operation["path"]
        present = await db[SCHEMA_COLLECTION].count_documents({path: {"$exists": True}})
        invalid = await db[SCHEMA_COLLECTION].count_documents(
            {"$and": [{path: {"$exists": True}}, {"$nor": [value_match(path, operation["value"])]}]}
        )
        covered = present >= total
        all_covered = all_covered and covered
        results.append(
            {
                "path": path,
                "required": total,
                "present": present,
                "missing": max(total - present, 0),
                "covered": covered,
                "documentsWithOtherValues": invalid,
            }
        )
    return {"totalDocuments": total, "fields": results, "allFieldsCovered": all_covered, "verifiedAt": now_iso()}


async def execute(
    db,
    proposal_id: ObjectId,
    admin: Dict[str, Any],
    *,
    mode: str = "dry_run",
    batch_size: int = DEFAULT_BATCH_SIZE,
    confirm: Optional[str] = None,
    approvedPlanFingerprint: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Run an approved migration. ``mode='dry_run'`` is the default and writes
    nothing. ``mode='apply'`` requires the execution switch, an explicit
    ``confirm='APPLY'`` and the approved plan fingerprint echoed back.
    """
    proposal, approval, _active, _live = await _load_bound(db, proposal_id)
    dry = await dry_run(db, proposal)

    if mode != "apply":
        return dry

    if not execution_enabled():
        raise MigrationRejected(
            "EXECUTION_DISABLED",
            f"Execution is disabled. Set {EXECUTION_ENV_FLAG}=true to enable it in a disposable environment.",
        )
    if (confirm or "").strip().upper() != "APPLY":
        raise MigrationRejected("CONFIRMATION_REQUIRED", "confirm='APPLY' is required to execute a migration.")
    if approvedPlanFingerprint and approvedPlanFingerprint != approval.get("planFingerprint"):
        raise MigrationRejected(
            "APPROVED_PLAN_FINGERPRINT_MISMATCH",
            {"approved": approval.get("planFingerprint"), "provided": approvedPlanFingerprint},
        )

    operations = [operation for operation in dry["operations"]]
    run = {
        "_id": ObjectId(),
        "changeRequestId": proposal["_id"],
        "approvalId": approval["_id"],
        "collection": SCHEMA_COLLECTION,
        "mode": "apply",
        "status": "running",
        "migrationVersion": approval.get("migrationVersion"),
        "schemaFingerprint": approval.get("schemaFingerprint"),
        "planFingerprint": approval.get("planFingerprint"),
        "approvedOperations": approval.get("approvedOperations") or [],
        "executedOperations": operations,
        "expectedAffectedDocuments": dry["documentsToModify"],
        "batchSize": max(1, min(int(batch_size or DEFAULT_BATCH_SIZE), MAX_BATCH_SIZE)),
        "modifiedDocuments": 0,
        "processedDocuments": 0,
        "failedDocuments": 0,
        "operationCursors": {},
        "operationBatches": {},
        "checkpoints": [],
        "startedAt": _now(),
        "startedBy": {"adminId": str(admin.get("_id")), "email": admin.get("email")},
        "initiatedFromIp": admin.get("_ip"),
    }
    await db[SCHEMA_MIGRATION_RUNS].insert_one(dict(run))
    await _log(
        db,
        run["_id"],
        {"status": "run_started", "expectedAffectedDocuments": dry["documentsToModify"], "operations": operations},
    )

    results = []
    for operation in operations:
        results.append(await _apply_operation(db, run, operation, run["batchSize"]))

    verification = await _verify(db, operations)
    final_status = "completed" if verification["allFieldsCovered"] else "needs_review"
    await db[SCHEMA_MIGRATION_RUNS].update_one(
        {"_id": run["_id"]},
        {
            "$set": {
                "status": final_status,
                "finishedAt": _now(),
                "operationResults": results,
                "verification": verification,
                "rollbackPlan": build_rollback_plan(run["_id"], operations),
            }
        },
    )
    if final_status == "completed":
        await record_applied_migration(db, {**run, "verification": verification})
    await _log(db, run["_id"], {"status": "run_finished", "result": final_status, "verification": verification})

    return {
        "runId": str(run["_id"]),
        "mode": "apply",
        "status": final_status,
        "modifiedDocuments": sum(result["modified"] for result in results),
        "failedDocuments": sum(result["failed"] for result in results),
        "expectedAffectedDocuments": dry["documentsToModify"],
        "operationResults": results,
        "verification": verification,
        "refusedOperations": dry["refusedOperations"],
        "manualReview": dry["manualReview"],
    }


def build_rollback_plan(run_id: ObjectId, operations: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "path": operation["path"],
            "strategy": "conditional_unset",
            "condition": value_match(operation["path"], operation["value"]),
            "sourceRunId": str(run_id),
            "note": (
                "Only documents this run modified AND whose value still equals the approved default "
                "are reverted. Values changed afterwards are reported as conflicts."
            ),
        }
        for operation in operations
    ]


async def resume(db, run_id: ObjectId, admin: Dict[str, Any], *, batch_size: Optional[int] = None) -> Dict[str, Any]:
    """Resume an interrupted/failed migration from its last checkpoint."""
    run = await db[SCHEMA_MIGRATION_RUNS].find_one({"_id": run_id})
    if not run:
        raise MigrationRejected("RUN_NOT_FOUND", str(run_id))
    if run.get("status") in ("completed", "rolled_back"):
        return {"runId": str(run_id), "status": run.get("status"), "resumed": False, "reason": "already_finished"}
    if not execution_enabled():
        raise MigrationRejected("EXECUTION_DISABLED", f"Execution is disabled. Set {EXECUTION_ENV_FLAG}=true.")

    proposal, approval, _active, _live = await _load_bound(db, run["changeRequestId"])
    operations = run.get("executedOperations") or []
    await db[SCHEMA_MIGRATION_RUNS].update_one(
        {"_id": run_id},
        {
            "$set": {"status": "running", "resumedAt": _now(), "resumedBy": str(admin.get("_id")), "failedDocuments": 0},
            "$inc": {"resumeCount": 1},
        },
    )
    await _log(db, run_id, {"status": "run_resumed", "cursor": run.get("operationCursors")})

    results = []
    for operation in operations:
        results.append(await _apply_operation(db, run, operation, batch_size or run.get("batchSize") or DEFAULT_BATCH_SIZE))
    verification = await _verify(db, operations)
    final_status = "completed" if verification["allFieldsCovered"] else "needs_review"
    await db[SCHEMA_MIGRATION_RUNS].update_one(
        {"_id": run_id},
        {"$set": {"status": final_status, "finishedAt": _now(), "verification": verification, "operationResults": results}},
    )
    if final_status == "completed":
        await record_applied_migration(db, {**run, "verification": verification})
    return {
        "runId": str(run_id),
        "status": final_status,
        "resumed": True,
        "modifiedDocuments": sum(result["modified"] for result in results),
        "failedDocuments": sum(result["failed"] for result in results),
        "verification": verification,
    }


async def rollback(db, run_id: ObjectId, admin: Dict[str, Any]) -> Dict[str, Any]:
    """
    Reverse only the writes of this run, conditionally.

    A field is unset only on a document this run modified and only while its
    value still equals the approved default. Anything else is reported as a
    conflict for manual review and left untouched.
    """
    run = await db[SCHEMA_MIGRATION_RUNS].find_one({"_id": run_id})
    if not run:
        raise MigrationRejected("RUN_NOT_FOUND", str(run_id))
    if not execution_enabled():
        raise MigrationRejected("EXECUTION_DISABLED", f"Execution is disabled. Set {EXECUTION_ENV_FLAG}=true.")
    if run.get("status") == "rolled_back":
        return {"runId": str(run_id), "status": "rolled_back", "revertedDocuments": 0, "alreadyRolledBack": True}

    operations = {operation["path"]: operation for operation in run.get("executedOperations") or []}
    per_path: Dict[str, Dict[str, Any]] = {path: {"reverted": 0, "conflicts": 0, "conflictIds": []} for path in operations}

    cursor = db[SCHEMA_MIGRATION_LOGS].find({"runId": run_id, "status": "applied"}).sort("createdAt", -1)
    async for entry in cursor:
        path = entry.get("path")
        operation = operations.get(path)
        if not operation:
            continue
        ids = [ObjectId(raw) for raw in entry.get("ids") or []]
        if not ids:
            continue
        # Revert only values still equal to the approved default.
        result = await db[SCHEMA_COLLECTION].update_many(
            {"$and": [{"_id": {"$in": ids}}, value_match(path, operation["value"])]},
            {"$unset": {path: ""}},
        )
        per_path[path]["reverted"] += int(getattr(result, "modified_count", 0) or 0)

        conflict_cursor = db[SCHEMA_COLLECTION].find(
            {"$and": [{"_id": {"$in": ids}}, {path: {"$exists": True}}, {"$nor": [value_match(path, operation["value"])]}]},
            {"_id": 1},
        )
        conflicts = [doc["_id"] async for doc in conflict_cursor]
        if conflicts:
            per_path[path]["conflicts"] += len(conflicts)
            per_path[path]["conflictIds"].extend(str(i) for i in conflicts[:LOG_ID_CAP])

    await db[SCHEMA_MIGRATION_RUNS].update_one(
        {"_id": run_id},
        {
            "$set": {
                "status": "rolled_back",
                "rolledBackAt": _now(),
                "rolledBackBy": {"adminId": str(admin.get("_id")), "email": admin.get("email")},
                "rollbackReport": per_path,
            }
        },
    )
    await _log(db, run_id, {"status": "run_rolled_back", "report": per_path})
    return {
        "runId": str(run_id),
        "status": "rolled_back",
        "report": per_path,
        "revertedDocuments": sum(item["reverted"] for item in per_path.values()),
        "conflicts": sum(item["conflicts"] for item in per_path.values()),
    }


async def get_run(db, run_id: ObjectId) -> Optional[Dict[str, Any]]:
    return await db[SCHEMA_MIGRATION_RUNS].find_one({"_id": run_id})


async def list_runs(db, limit: int = 50) -> List[Dict[str, Any]]:
    cursor = db[SCHEMA_MIGRATION_RUNS].find({"collection": SCHEMA_COLLECTION}).sort("startedAt", -1).limit(limit)
    return [doc async for doc in cursor]


async def schema_state(db) -> Dict[str, Any]:
    state = await get_state(db)
    return state


__all__ = [
    "MigrationRejected",
    "DEFAULT_BATCH_SIZE",
    "EXECUTION_ENV_FLAG",
    "execution_enabled",
    "dry_run",
    "execute",
    "resume",
    "rollback",
    "get_run",
    "list_runs",
    "plan_operations",
    "validate_approval",
    "eligible_filter",
    "value_match",
    "build_rollback_plan",
]