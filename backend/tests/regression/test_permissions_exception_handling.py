"""
Regression tests for exception handling in utils/permissions.py.

Covers: role permission lookup failures (503 / 500 / safe denial for malformed
IDs) and employee subscription guard failures (403 / 503 / 500). MongoDB is a
MagicMock/AsyncMock; no connection is made and no credentials are used.
"""
import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import HTTPException
from pymongo.errors import ServerSelectionTimeoutError

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, _BACKEND)

from utils import permissions  # noqa: E402

ROLE_ID = "64b000000000000000000abc"


def _run(coro):
    return asyncio.run(coro)


def _expect(coro):
    with pytest.raises(HTTPException) as exc:
        _run(coro)
    return exc.value


def _db_roles(find_return=None, find_exc=None):
    db = MagicMock()
    db.roles.find_one = (
        AsyncMock(side_effect=find_exc) if find_exc is not None else AsyncMock(return_value=find_return)
    )
    return db


def _employee(**extra):
    user = {
        "_id": "e1",
        "accountType": "employee",
        "employeeStatus": "active",
        "roleId": ROLE_ID,
        "employeePermissions": None,
    }
    user.update(extra)
    return user


# ---------- role permission lookup ----------

def test_active_role_with_permission_grants():
    db = _db_roles(find_return={"permissions": ["view_reports"], "isActive": True})
    assert _run(permissions.check_user_permission(db, _employee(), "view_reports")) is True


def test_missing_role_is_denied_not_error():
    db = _db_roles(find_return=None)
    assert _run(permissions.check_user_permission(db, _employee(), "view_reports")) is False


def test_role_without_required_permission_is_denied():
    db = _db_roles(find_return={"permissions": ["other"], "isActive": True})
    assert _run(permissions.check_user_permission(db, _employee(), "view_reports")) is False


def test_role_lookup_uses_existing_filter():
    db = _db_roles(find_return=None)
    _run(permissions.check_user_permission(db, _employee(), "view_reports"))
    db.roles.find_one.assert_awaited_once_with({"_id": ObjectId(ROLE_ID), "isActive": True})


def test_mongo_failure_in_role_lookup_is_503_not_denial():
    from pymongo.errors import PyMongoError
    db = _db_roles(find_exc=PyMongoError("down"))
    err = _expect(permissions.check_user_permission(db, _employee(), "view_reports"))
    assert err.status_code == 503
    assert err.detail == "DATABASE_UNAVAILABLE"


def test_server_selection_timeout_in_role_lookup_is_503():
    db = _db_roles(find_exc=ServerSelectionTimeoutError("no server"))
    err = _expect(permissions.check_user_permission(db, _employee(), "view_reports"))
    assert err.status_code == 503
    assert err.detail == "DATABASE_UNAVAILABLE"


def test_unexpected_role_lookup_failure_is_500():
    db = _db_roles(find_exc=RuntimeError("bug"))
    err = _expect(permissions.check_user_permission(db, _employee(), "view_reports"))
    assert err.status_code == 500
    assert err.detail == "Permission check failed"


def test_require_user_permission_propagates_infrastructure_error():
    from pymongo.errors import PyMongoError
    db = _db_roles(find_exc=PyMongoError("down"))
    err = _expect(permissions.require_user_permission(db, _employee(), "view_reports"))
    assert err.status_code == 503


def test_invalid_object_id_is_safe_denial_and_no_db_call():
    db = _db_roles(find_return={"permissions": ["view_reports"]})
    user = _employee(roleId="not-an-object-id")
    assert _run(permissions.check_user_permission(db, user, "view_reports")) is False
    db.roles.find_one.assert_not_awaited()


def test_platform_admin_bypasses_role_lookup():
    db = _db_roles(find_exc=RuntimeError("must not be called"))
    admin = {"_id": "a1", "isAdmin": True}
    assert _run(permissions.check_user_permission(db, admin, "view_reports")) is True
    db.roles.find_one.assert_not_awaited()


def test_seller_account_keeps_existing_permission():
    db = _db_roles(find_exc=RuntimeError("must not be called"))
    # Seller identity is role membership: `accountType` alone is documented as
    # never sufficient (services/account/account_type.is_seller_account).
    seller = {"_id": "s1", "accountType": "seller", "roles": ["seller"]}
    assert _run(permissions.check_user_permission(db, seller, "view_reports")) is True
    db.roles.find_one.assert_not_awaited()


def test_employee_permission_mapping_is_preserved():
    db = _db_roles(find_exc=RuntimeError("must not be called"))
    user = _employee(
        employeePermissions={"modules": {"reports": {"view": True, "edit": False}}},
    )
    assert _run(permissions.check_user_permission(db, user, "view_reports")) is True
    assert _run(permissions.check_user_permission(db, user, "create_invoice")) is False
    db.roles.find_one.assert_not_awaited()


# ---------- employee subscription guard in authenticate_user ----------

def _auth_db(user):
    db = MagicMock()
    db.users.find_one = AsyncMock(return_value=user)
    return db


def _verifier():
    async def verify(token):
        return {"uid": "u1"}
    return verify


def _employee_user():
    return {
        "_id": "e1",
        "firebaseUid": "u1",
        "companyId": "c1",
        "employeeStatus": "active",
        "roles": ["employee"],
    }


def test_employee_with_zero_max_employees_is_403_blocked():
    with patch("utils.permissions.is_platform_admin", return_value=False), \
         patch("config.plan_features.get_effective_limits", AsyncMock(return_value={"maxEmployees": 0})):
        err = _expect(permissions.authenticate_user(_auth_db(_employee_user()), _verifier(), "Bearer t"))
    assert err.status_code == 403
    assert err.detail["error"] == "EMPLOYEE_ACCESS_BLOCKED"


def test_subscription_lookup_mongo_failure_is_503_not_allowed():
    from pymongo.errors import PyMongoError
    with patch("utils.permissions.is_platform_admin", return_value=False), \
         patch("config.plan_features.get_effective_limits", AsyncMock(side_effect=PyMongoError("down"))):
        err = _expect(permissions.authenticate_user(_auth_db(_employee_user()), _verifier(), "Bearer t"))
    assert err.status_code == 503
    assert err.detail == "DATABASE_UNAVAILABLE"


def test_subscription_lookup_unexpected_failure_is_500_not_allowed():
    with patch("utils.permissions.is_platform_admin", return_value=False), \
         patch("config.plan_features.get_effective_limits", AsyncMock(side_effect=ValueError("bad"))):
        err = _expect(permissions.authenticate_user(_auth_db(_employee_user()), _verifier(), "Bearer t"))
    assert err.status_code == 500
    assert err.detail == "Employee subscription check failed"


def test_positive_employee_limit_allows_authentication():
    user = _employee_user()
    with patch("utils.permissions.is_platform_admin", return_value=False), \
         patch("config.plan_features.get_effective_limits", AsyncMock(return_value={"maxEmployees": 5})):
        result = _run(permissions.authenticate_user(_auth_db(user), _verifier(), "Bearer t"))
    assert result is user


def test_platform_admin_exempt_from_subscription_lookup():
    user = _employee_user()
    user["isAdmin"] = True
    limits = AsyncMock(side_effect=RuntimeError("must not be called"))
    with patch("config.plan_features.get_effective_limits", limits):
        result = _run(permissions.authenticate_user(_auth_db(user), _verifier(), "Bearer t"))
    assert result is user
    limits.assert_not_awaited()
