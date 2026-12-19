"""
USER SCHEMA CONTRACT — one schema for registration, profile updates and
migrations.

Registration, profile update and the migration engine all read the *same*
``get_active_schema`` result from ``schema_state_service``. This module is the
only place that turns an approved schema into request handling, so a field can
never be validated one way at registration and another way at update time.

Behaviour:
* Baseline fields keep exactly the validation the endpoints already apply
  (Pydantic models). This module adds **only** approved extension fields.
* A field that has merely been *detected* or *proposed* — not approved and
  activated — is ignored, so an unapproved proposal cannot reach production
  registrations.
* Protected business fields (roles, GST verification, seller status, account
  lifecycle, subscription, permissions) are never accepted through this path.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from services.schema_registry import BASELINE_APPROVED_PATHS, USER_SCHEMA_BY_PATH, is_protected

_SCALAR_TYPES = {"string", "enum", "int", "float", "bool", "datetime"}  # noqa: F841 - documented set


def _is_missing(document: Dict[str, Any], path: str) -> bool:
    node: Any = document
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return True
        node = node[part]
    return False


def set_path(document: Dict[str, Any], path: str, value: Any) -> None:
    """Set a dotted path, creating intermediate objects, never replacing them."""
    parts = path.split(".")
    node = document
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def apply_registration_defaults(document: Dict[str, Any], fields: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Apply approved, safe, non-protected defaults to a new user document.

    Only fills paths that are absent, so a value supplied by the user or by the
    endpoint is never overwritten. Protected business fields are skipped: their
    values are business decisions, not schema defaults.
    """
    for field in fields:
        path = field.get("path")
        if not path or is_protected(path) or field.get("sensitive"):
            continue
        if not field.get("defaultIsSafe"):
            continue
        if not _is_missing(document, path):
            continue
        set_path(document, path, field.get("default"))
    return document


def _validate_value(field: Dict[str, Any], value: Any) -> Tuple[bool, Any, Optional[str]]:
    path = field.get("path")
    field_type = str(field.get("type") or "string")
    nullable = bool(field.get("nullable", True))
    if value is None:
        if nullable:
            return True, None, None
        return False, None, f"{path} is not nullable"

    if field_type in ("string", "enum"):
        if not isinstance(value, str):
            return False, None, f"{path} must be a string"
        constraints = field.get("constraints") or {}
        min_length = constraints.get("minLength")
        max_length = constraints.get("maxLength")
        pattern = constraints.get("pattern")
        if min_length is not None and len(value) < int(min_length):
            return False, None, f"{path} is shorter than {min_length}"
        if max_length is not None and len(value) > int(max_length):
            return False, None, f"{path} is longer than {max_length}"
        if pattern:
            import re

            if not re.match(str(pattern), value):
                return False, None, f"{path} does not match the required pattern"
        enum_values = field.get("enumValues") or []
        if enum_values and value not in enum_values:
            return False, None, f"{path} must be one of {', '.join(enum_values)}"
        return True, value, None

    if field_type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            return False, None, f"{path} must be an integer"
        return True, value, None

    if field_type == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False, None, f"{path} must be a number"
        return True, float(value), None

    if field_type == "bool":
        if not isinstance(value, bool):
            return False, None, f"{path} must be a boolean"
        return True, value, None

    if field_type == "datetime":
        if isinstance(value, datetime):
            return True, value, None
        if isinstance(value, str):
            try:
                return True, datetime.fromisoformat(value.replace("Z", "+00:00")), None
            except ValueError:
                return False, None, f"{path} must be an ISO-8601 datetime"
        return False, None, f"{path} must be an ISO-8601 datetime"

    if field_type == "array":
        if not isinstance(value, list):
            return False, None, f"{path} must be a list"
        return True, value, None

    if field_type == "object":
        if not isinstance(value, dict):
            return False, None, f"{path} must be an object"
        return True, value, None

    return False, None, f"{path} has an unsupported schema type"


def extension_fields(fields: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Non-protected fields the request paths may accept."""
    return [field for field in fields if field.get("path") and not is_protected(field["path"]) and not field.get("sensitive")]


def collect_approved_inputs(
    payload: Optional[Dict[str, Any]],
    fields: Iterable[Dict[str, Any]],
) -> Tuple[Dict[str, Any], List[Dict[str, str]], List[str]]:
    """
    Split an incoming payload into approved extension values, validation errors
    and ignored (unapproved or protected) keys.

    Only paths present in the approved schema are accepted. A field that was
    only *proposed* is ignored here — it stays inactive.
    """
    accepted: Dict[str, Any] = {}
    errors: List[Dict[str, str]] = []
    ignored: List[str] = []
    if not payload:
        return accepted, errors, ignored

    by_path = {field["path"]: field for field in fields if field.get("path")}
    by_leaf: Dict[str, Dict[str, Any]] = {}
    for path, field in by_path.items():
        leaf = path.rsplit(".", 1)[-1]
        by_leaf[leaf] = field if leaf not in by_leaf else {}
    for key, value in payload.items():
        field = by_path.get(key) or by_leaf.get(key)
        if not field:
            ignored.append(key)
            continue
        if is_protected(key) or field.get("sensitive"):
            ignored.append(key)
            continue
        ok, coerced, error = _validate_value(field, value)
        if not ok:
            errors.append({"path": field["path"], "error": error or "invalid value"})
            continue
        accepted[field["path"]] = coerced
    return accepted, errors, ignored


def apply_approved_inputs(document: Dict[str, Any], payload: Optional[Dict[str, Any]], fields: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge approved extension values into a document (never replaces objects)."""
    accepted, _errors, _ignored = collect_approved_inputs(payload, fields)
    for path, value in accepted.items():
        set_path(document, path, value)
    return document


def approved_extension_fields(fields: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Fields that exist only because an admin approved and activated them.

    Restricting the request integration to these keeps every baseline field on
    exactly the validation path it used before this feature existed.
    """
    return [field for field in extension_fields(fields) if field.get("path") not in BASELINE_APPROVED_PATHS]


async def active_schema_fields(db) -> List[Dict[str, Any]]:
    """Fields of the active schema; falls back to the baseline on any error."""
    try:
        from services.schema_state_service import get_active_schema

        schema = await get_active_schema(db)
        return schema.get("fields") or []
    except Exception:  # noqa: BLE001 - registration must not fail on schema state
        from services.schema_registry import baseline_schema_dicts

        return baseline_schema_dicts()


async def apply_approved_schema_to_registration(db, document: Dict[str, Any], payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    The registration path's single entry point: approve-and-activated fields
    only. Called by ``POST /users/register`` after the document is built.
    """
    fields = approved_extension_fields(await active_schema_fields(db))
    if not fields:
        return document
    apply_approved_inputs(document, payload, fields)
    apply_registration_defaults(document, fields)
    return document


async def validated_profile_update(db, update: Dict[str, Any], payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    The profile-update path's single entry point: validate approved extension
    fields from the request and merge them into the ``$set`` document.

    Raises ``SchemaValidationError`` for an invalid approved value. Baseline
    fields and unknown/unapproved fields are left to the endpoint's existing
    model, so this cannot widen what a user may write.
    """
    fields = approved_extension_fields(await active_schema_fields(db))
    if not fields or not payload:
        return update
    accepted, errors, _ignored = collect_approved_inputs(payload, fields)
    if errors:
        raise SchemaValidationError(errors)
    update.update(accepted)
    return update


class SchemaValidationError(ValueError):
    def __init__(self, errors: List[Dict[str, str]]):
        super().__init__("schema validation failed")
        self.errors = errors


__all__ = [
    "apply_registration_defaults",
    "apply_approved_inputs",
    "collect_approved_inputs",
    "active_schema_fields",
    "approved_extension_fields",
    "extension_fields",
    "apply_approved_schema_to_registration",
    "validated_profile_update",
    "SchemaValidationError",
    "set_path",
]