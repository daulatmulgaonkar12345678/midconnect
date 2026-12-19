"""
SCHEMA SYNCHRONIZATION ROUTER — admin API for the centralized schema
evolution capability.

Mounted at ``/api/admin/schema-sync``. Every endpoint requires the existing
``require_admin`` guard (Firebase admin claim **and** ``users.isAdmin``), so no
authorization logic is duplicated here.

The workflow is deliberately two-step and never automatic:

    detect (read-only)  ->  pending proposal
    approve (admin)     ->  fingerprint-bound approval + approved schema version
    activate (admin)    ->  registration/profile updates use the new schema
    dry-run (any admin) ->  exact eligible counts, writes nothing
    execute (admin)     ->  requires SCHEMA_MIGRATION_EXECUTION_ENABLED + confirm

Every state change is written to the existing ``adminAuditLogs`` collection via
``AdminAuditService``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from services.schema_registry import (
    SCHEMA_COLLECTION,
    baseline_schema_dicts,
    extension_allowed,
    is_protected,
)
from services import schema_detection_service as detection
from services import schema_migration_service as migration
from services import schema_state_service as state_service

OBJECT_ID_PATTERN = r"^[a-f0-9]{24}$"


class DecisionRequest(BaseModel):
    note: Optional[str] = Field(None, max_length=1000)


class RejectRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=1000)


class ExecuteRequest(BaseModel):
    mode: str = Field("dry_run", pattern="^(dry_run|apply)$")
    batchSize: int = Field(200, ge=1, le=1000)
    confirm: Optional[str] = Field(None, max_length=20)
    approvedPlanFingerprint: Optional[str] = None


def _oid(raw: str) -> ObjectId:
    try:
        return ObjectId(raw)
    except (InvalidId, TypeError):
        raise HTTPException(status_code=400, detail="Invalid identifier")


def _serialize(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, dict):
        return {key: _serialize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize(item) for item in value]
    return value


def create_schema_sync_router(db, require_admin):
    router = APIRouter(prefix="/admin/schema-sync", tags=["Admin Schema Synchronization"])

    async def _audit(admin: Dict[str, Any], action: str, target_id, details: Dict[str, Any], new_value=None):
        from services.admin_audit_service import AdminAuditService

        service = AdminAuditService(db)
        await service.log(
            admin_id=admin.get("_id"),
            action=action,  # plain string action; AuditAction covers the core set
            target_type="schema_change_request",
            target_id=target_id if isinstance(target_id, ObjectId) else None,
            details=details,
            new_value=new_value,
        )

    # ------------------------------------------------------------------ state
    @router.get("/status")
    async def schema_status(admin: Dict[str, Any] = Depends(require_admin)):
        """Active schema, its source and the applied migration version."""
        active = await state_service.get_active_schema(db, use_cache=False)
        state = await state_service.get_state(db)
        total = await db[SCHEMA_COLLECTION].count_documents({})
        return {
            "collection": SCHEMA_COLLECTION,
            "activeSchema": {
                "schemaVersion": active["schemaVersion"],
                "fingerprint": active["fingerprint"],
                "source": active["source"],
                "fieldCount": len(active["fields"]),
                "versionId": active["versionId"],
            },
            "state": _serialize(state),
            "totalDocuments": total,
            "executionEnabled": migration.execution_enabled(),
            "defaultsAppliedAtRegistration": True,
            "protectedFields": sorted({field["path"] for field in active["fields"] if is_protected(field["path"])}),
        }

    @router.get("/schema")
    async def schema_definition(admin: Dict[str, Any] = Depends(require_admin)):
        """The full canonical field list the platform validates against."""
        active = await state_service.get_active_schema(db, use_cache=False)
        return {
            "collection": SCHEMA_COLLECTION,
            "schemaVersion": active["schemaVersion"],
            "fingerprint": active["fingerprint"],
            "source": active["source"],
            "fields": [
                {**field, "protected": is_protected(field["path"])} for field in active["fields"]
            ],
            "baselineFieldCount": len(baseline_schema_dicts()),
        }

    # --------------------------------------------------------------- detect
    @router.post("/detect")
    async def run_detection(admin: Dict[str, Any] = Depends(require_admin)):
        """
        Compare the application schema with the actual users collection.

        Read-only with respect to user documents: it records a pending proposal
        and never executes a migration.
        """
        proposal = await detection.detect(db, admin)
        await _audit(
            admin,
            "schema.detect",
            proposal["_id"],
            {
                "collection": SCHEMA_COLLECTION,
                "planFingerprint": proposal["planFingerprint"],
                "summary": proposal["summary"],
                "risk": proposal["risk"],
            },
        )
        return {"proposal": _serialize(proposal)}

    @router.get("/proposals")
    async def list_proposals(
        status: Optional[str] = Query(None, pattern="^(pending|approved|rejected|changes_requested|activated)$"),
        limit: int = Query(50, ge=1, le=200),
        admin: Dict[str, Any] = Depends(require_admin),
    ):
        proposals = await detection.list_proposals(db, status=status, limit=limit)
        return {"proposals": _serialize(proposals), "total": len(proposals)}

    @router.get("/proposals/{proposal_id}")
    async def get_proposal(proposal_id: str, admin: Dict[str, Any] = Depends(require_admin)):
        proposal = await detection.get_proposal(db, _oid(proposal_id))
        if not proposal:
            raise HTTPException(status_code=404, detail="Schema change request not found")
        return {"proposal": _serialize(proposal)}

    # -------------------------------------------------------------- approve
    @router.post("/proposals/{proposal_id}/approve")
    async def approve_proposal(
        proposal_id: str,
        decision: DecisionRequest,
        admin: Dict[str, Any] = Depends(require_admin),
    ):
        """
        Approve a pending proposal.

        The approval is bound to the exact proposal fingerprint. If detection
        now produces a different plan (schema, default, type, protection or
        operations changed), approval is refused with 409.
        """
        oid = _oid(proposal_id)
        proposal = await detection.get_proposal(db, oid)
        if not proposal:
            raise HTTPException(status_code=404, detail="Schema change request not found")
        if proposal.get("status") != "pending":
            raise HTTPException(status_code=409, detail=f"Proposal is {proposal.get('status')}, not pending")

        live = await detection.recompute_plan(db)
        if live["planFingerprint"] != proposal.get("planFingerprint"):
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "PLAN_CHANGED_SINCE_DETECTION",
                    "detected": proposal.get("planFingerprint"),
                    "current": live["planFingerprint"],
                    "hint": "Run detection again and review the refreshed proposal.",
                },
            )

        for change in proposal.get("changes") or []:
            if change.get("kind") == "add_field" and change.get("sensitive"):
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "PROTECTED_FIELD_IN_PROPOSAL",
                        "path": change.get("path"),
                        "hint": "Business/authorization fields are never migrated automatically.",
                    },
                )

        result = await state_service.record_approval(db, proposal, admin, decision.note)
        await db[state_service.SCHEMA_CHANGE_REQUESTS].update_one(
            {"_id": oid},
            {
                "$set": {
                    "status": "approved",
                    "approvedAt": state_service.now_iso(),
                    "approvedBy": {"adminId": str(admin.get("_id")), "email": admin.get("email")},
                    "approvalId": ObjectId(result["approvalId"]),
                    "approvalNote": decision.note,
                    "schemaVersionAfter": result["version"],
                }
            },
        )
        await _audit(
            admin,
            "schema.approve",
            oid,
            {
                "collection": SCHEMA_COLLECTION,
                "schemaFingerprint": proposal.get("schemaFingerprint"),
                "planFingerprint": proposal.get("planFingerprint"),
                "migrationVersion": result["version"],
                "approvedFields": [
                    change.get("path") for change in proposal.get("changes") or [] if change.get("operations")
                ],
            },
            new_value={"schemaFingerprint": proposal.get("schemaFingerprint"), "version": result["version"]},
        )
        return {"message": "Schema change approved", **result}

    @router.post("/proposals/{proposal_id}/reject")
    async def reject_proposal(
        proposal_id: str,
        decision: RejectRequest,
        admin: Dict[str, Any] = Depends(require_admin),
    ):
        oid = _oid(proposal_id)
        proposal = await detection.get_proposal(db, oid)
        if not proposal:
            raise HTTPException(status_code=404, detail="Schema change request not found")
        if proposal.get("status") not in ("pending", "approved", "changes_requested"):
            raise HTTPException(status_code=409, detail=f"Cannot reject a {proposal.get('status')} proposal")
        await db[state_service.SCHEMA_CHANGE_REQUESTS].update_one(
            {"_id": oid},
            {
                "$set": {
                    "status": "rejected",
                    "rejectedAt": state_service.now_iso(),
                    "rejectedBy": {"adminId": str(admin.get("_id")), "email": admin.get("email")},
                    "rejectionReason": decision.reason,
                }
            },
        )
        await _audit(admin, "schema.reject", oid, {"reason": decision.reason})
        return {"message": "Schema change rejected", "proposalId": proposal_id}

    @router.post("/proposals/{proposal_id}/request-changes")
    async def request_changes(
        proposal_id: str,
        decision: RejectRequest,
        admin: Dict[str, Any] = Depends(require_admin),
    ):
        oid = _oid(proposal_id)
        proposal = await detection.get_proposal(db, oid)
        if not proposal:
            raise HTTPException(status_code=404, detail="Schema change request not found")
        await db[state_service.SCHEMA_CHANGE_REQUESTS].update_one(
            {"_id": oid},
            {
                "$set": {
                    "status": "changes_requested",
                    "changesRequestedAt": state_service.now_iso(),
                    "changesRequestedBy": {"adminId": str(admin.get("_id")), "email": admin.get("email")},
                    "changesRequestedReason": decision.reason,
                }
            },
        )
        await _audit(admin, "schema.request_changes", oid, {"reason": decision.reason})
        return {"message": "Changes requested", "proposalId": proposal_id}

    # ------------------------------------------------------------- activate
    @router.post("/proposals/{proposal_id}/activate")
    async def activate_proposal(proposal_id: str, admin: Dict[str, Any] = Depends(require_admin)):
        """
        Activate the approved schema version.

        Only after this do registrations and profile updates validate against
        the new field.
        """
        oid = _oid(proposal_id)
        proposal = await detection.get_proposal(db, oid)
        if not proposal:
            raise HTTPException(status_code=404, detail="Schema change request not found")
        if proposal.get("status") != "approved":
            raise HTTPException(status_code=409, detail="Only an approved proposal can be activated")
        result = await state_service.activate_version(db, oid, admin)
        if not result.get("activated"):
            raise HTTPException(status_code=409, detail=result.get("reason", "activation_failed"))
        await db[state_service.SCHEMA_CHANGE_REQUESTS].update_one(
            {"_id": oid},
            {"$set": {"status": "activated", "activatedAt": state_service.now_iso()}},
        )
        await _audit(
            admin,
            "schema.activate",
            oid,
            {"schemaFingerprint": result.get("schemaFingerprint"), "version": result.get("version")},
        )
        return {"message": "Schema version activated", **{k: v for k, v in result.items() if k != "state"}}

    # ------------------------------------------------------- dry run/execute
    @router.post("/proposals/{proposal_id}/dry-run")
    async def proposal_dry_run(proposal_id: str, admin: Dict[str, Any] = Depends(require_admin)):
        """Exact eligible-document counts per approved operation. Writes nothing."""
        proposal = await detection.get_proposal(db, _oid(proposal_id))
        if not proposal:
            raise HTTPException(status_code=404, detail="Schema change request not found")
        if proposal.get("status") not in ("approved", "activated"):
            raise HTTPException(status_code=409, detail="Approve the proposal before running a dry run")
        try:
            plan = await migration.dry_run(db, proposal)
        except migration.MigrationRejected as error:
            raise HTTPException(status_code=409, detail={"error": error.code, "detail": _serialize(error.detail)})
        await _audit(admin, "schema.dry_run", _oid(proposal_id), {"documentsToModify": plan["documentsToModify"]})
        return _serialize(plan)

    @router.post("/proposals/{proposal_id}/execute")
    async def proposal_execute(
        proposal_id: str,
        request: ExecuteRequest,
        admin: Dict[str, Any] = Depends(require_admin),
    ):
        oid = _oid(proposal_id)
        proposal = await detection.get_proposal(db, oid)
        if not proposal:
            raise HTTPException(status_code=404, detail="Schema change request not found")
        if proposal.get("status") not in ("approved", "activated"):
            raise HTTPException(status_code=409, detail="Approve the proposal before executing a migration")
        try:
            result = await migration.execute(
                db,
                oid,
                admin,
                mode=request.mode,
                batch_size=request.batchSize,
                confirm=request.confirm,
                approvedPlanFingerprint=request.approvedPlanFingerprint,
            )
        except migration.MigrationRejected as error:
            status = 409 if error.code != "EXECUTION_DISABLED" else 403
            raise HTTPException(status_code=status, detail={"error": error.code, "detail": _serialize(error.detail)})
        if request.mode == "apply":
            await _audit(
                admin,
                "schema.execute",
                oid,
                {
                    "runId": result.get("runId"),
                    "status": result.get("status"),
                    "modifiedDocuments": result.get("modifiedDocuments"),
                    "expectedAffectedDocuments": result.get("expectedAffectedDocuments"),
                },
            )
        return _serialize(result)

    # ------------------------------------------------------------------ runs
    @router.get("/runs")
    async def list_runs(
        limit: int = Query(50, ge=1, le=200),
        admin: Dict[str, Any] = Depends(require_admin),
    ):
        runs = await migration.list_runs(db, limit=limit)
        return {
            "runs": [
                {
                    "runId": str(run["_id"]),
                    "changeRequestId": str(run.get("changeRequestId")),
                    "status": run.get("status"),
                    "migrationVersion": run.get("migrationVersion"),
                    "planFingerprint": run.get("planFingerprint"),
                    "expectedAffectedDocuments": run.get("expectedAffectedDocuments"),
                    "modifiedDocuments": run.get("modifiedDocuments"),
                    "failedDocuments": run.get("failedDocuments"),
                    "startedAt": run.get("startedAt").isoformat() if run.get("startedAt") else None,
                    "finishedAt": run.get("finishedAt").isoformat() if run.get("finishedAt") else None,
                    "verification": run.get("verification"),
                }
                for run in runs
            ],
            "total": len(runs),
        }

    @router.get("/runs/{run_id}")
    async def get_run(run_id: str, admin: Dict[str, Any] = Depends(require_admin)):
        run = await migration.get_run(db, _oid(run_id))
        if not run:
            raise HTTPException(status_code=404, detail="Migration run not found")
        logs = [
            _serialize(log)
            async for log in db[state_service.SCHEMA_MIGRATION_LOGS]
            .find({"runId": run["_id"]})
            .sort("createdAt", 1)
            .limit(500)
        ]
        return {"run": _serialize(run), "logs": logs}

    @router.post("/runs/{run_id}/resume")
    async def resume_run(run_id: str, admin: Dict[str, Any] = Depends(require_admin)):
        try:
            result = await migration.resume(db, _oid(run_id), admin)
        except migration.MigrationRejected as error:
            status = 403 if error.code == "EXECUTION_DISABLED" else 409
            raise HTTPException(status_code=status, detail={"error": error.code, "detail": _serialize(error.detail)})
        await _audit(admin, "schema.resume", _oid(run_id), result)
        return _serialize(result)

    @router.post("/runs/{run_id}/rollback")
    async def rollback_run(run_id: str, admin: Dict[str, Any] = Depends(require_admin)):
        try:
            result = await migration.rollback(db, _oid(run_id), admin)
        except migration.MigrationRejected as error:
            status = 403 if error.code == "EXECUTION_DISABLED" else 409
            raise HTTPException(status_code=status, detail={"error": error.code, "detail": _serialize(error.detail)})
        await _audit(admin, "schema.rollback", _oid(run_id), result)
        return _serialize(result)

    @router.get("/history")
    async def schema_history(
        limit: int = Query(50, ge=1, le=200),
        admin: Dict[str, Any] = Depends(require_admin),
    ):
        versions = await state_service.history(db, limit=limit)
        return {
            "versions": [
                {
                    "versionId": str(version["_id"]),
                    "version": version.get("version"),
                    "status": version.get("status"),
                    "schemaFingerprint": version.get("fingerprint"),
                    "planFingerprint": version.get("planFingerprint"),
                    "approvedBy": version.get("approvedBy"),
                    "approvedAt": version.get("approvedAt").isoformat() if version.get("approvedAt") else None,
                    "activatedAt": version.get("activatedAt").isoformat() if version.get("activatedAt") else None,
                    "fieldCount": len(version.get("fields") or []),
                }
                for version in versions
            ],
            "total": len(versions),
        }

    # ------------------------------------------------- unapproved new fields
    @router.get("/detected-fields")
    async def detected_fields(admin: Dict[str, Any] = Depends(require_admin)):
        """
        New fields the application definition carries but the collection does
        not, and database fields unknown to the approved schema.

        Informational: nothing here changes registration until an admin
        approves and activates a proposal.
        """
        live = await detection.recompute_plan(db)
        return {
            "collection": SCHEMA_COLLECTION,
            "planFingerprint": live["planFingerprint"],
            "newApplicationFields": [
                {
                    "path": change.get("path"),
                    "appType": change.get("appType"),
                    "required": change.get("required"),
                    "default": change.get("default"),
                    "defaultIsSafe": change.get("defaultIsSafe"),
                    "dbMissing": change.get("dbMissing"),
                    "protected": change.get("sensitive"),
                    "mayActivate": extension_allowed(change),
                }
                for change in live["changes"]
                if change.get("kind") in ("add_field", "backfill_missing")
            ],
            "unknownDatabaseFields": [
                {"path": change.get("path"), "dbPresent": change.get("dbPresent"), "protected": change.get("sensitive")}
                for change in live["changes"]
                if change.get("kind") == "unknown_database_field"
            ],
            "summary": live["summary"],
        }

    return router