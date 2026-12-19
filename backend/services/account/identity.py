"""
Account identity: the single reading of a `users` document that authorization uses.

Why this module exists
----------------------
Authorization bugs in this codebase came from reading `users` fields ad hoc and
filling the gaps with guesses (`user.get("accountType", "seller")`). This module
turns a user document into an `AccountSnapshot` once, normalizes the fact that
carries role membership (`roles`), and records explicitly which facts are present
and which are missing, so callers can fail closed instead of guessing.

Scope
-----
Identity facts only: role membership, the platform-admin flag, the declared
`accountType` (read for compatibility, never a default), lifecycle status, and
the employee/company linkage needed to scope a request. Seller approval, GST and
publication state are deliberately *not* interpreted here; they belong to the
publication/seller policy modules (P2 and later).

Nothing in this module writes, defaults, or mutates the document it receives.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

# Canonical role names. `roles` holds these strings; nothing else is a role.
ROLE_ADMIN = "admin"
ROLE_SELLER = "seller"
ROLE_EMPLOYEE = "employee"
ROLE_BUYER = "buyer"

KNOWN_ROLES = (ROLE_ADMIN, ROLE_SELLER, ROLE_EMPLOYEE, ROLE_BUYER)

# Account lifecycle values recorded on users.accountStatus.
ACCOUNT_STATUS_DELETED = "deleted"
ACCOUNT_STATUS_ACTIVE = "active"

# Employee linkage states that make a record *identifiable* as an employee with an
# employer. Identity only: a disabled employee is still an employee, so
# `has_employee_context` must keep returning True for it. Authorization never
# reads this tuple - it calls `employee_access_state`, which authorizes `active`
# alone.
EMPLOYEE_LINKED_STATUSES = ("active", "disabled")

# `users.employeeStatus` values, and the authorization state they produce.
EMPLOYEE_STATUS_ACTIVE = "active"
EMPLOYEE_STATUS_DISABLED = "disabled"

EMPLOYEE_ACCESS_ACTIVE = "active"
EMPLOYEE_ACCESS_DISABLED = "disabled"
EMPLOYEE_ACCESS_UNKNOWN = "unknown"


@dataclass(frozen=True)
class AccountSnapshot:
    """Normalized authorization facts for one authenticated account.

    `roles_known` is the difference between "this account has no seller role"
    (facts present, membership empty) and "this account's roles are missing or
    malformed" (facts absent). Callers must treat both as a denial for protected
    operations, but the reason differs and is surfaced that way.
    """

    user_id: Any = None
    roles: frozenset = field(default_factory=frozenset)
    roles_known: bool = False
    is_admin_flag: bool = False
    declared_account_type: str | None = None
    account_status: str | None = None
    is_active_flag: bool | None = None
    can_login: bool | None = None
    legacy_status: str | None = None
    company_id: Any = None
    employee_status: str | None = None
    employee_role_id: Any = None
    linked_seller_id: Any = None

    def has_role(self, role: str) -> bool:
        return _clean_role(role) in self.roles

    def missing_facts(self) -> tuple:
        """Which authorization facts the document did not provide."""
        missing = []
        if self.user_id is None:
            missing.append("_id")
        if not self.roles_known:
            missing.append("roles")
        return tuple(missing)


def _clean_role(value: Any) -> str | None:
    """Return a canonical role string, or None when the value is not one."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    return cleaned or None


def _clean_str(value: Any) -> str | None:
    """Return a stripped lowercase string, or None for anything else."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def normalize_roles(raw: Any) -> tuple:
    """Normalize a `roles` field to `(frozenset[str], known)`.

    Accepts the shapes actually present in this database and in its legacy
    writers: a list/tuple/set of strings, or a plain string (the sync script at
    scripts/sync_firebase_mongo_users.py reads both). Anything else is malformed
    and reported as unknown rather than coerced into a role.

    An empty list is *known* membership with no roles; a missing or malformed
    value is *unknown*, which authorization must treat as fail-closed.
    """
    if raw is None:
        return frozenset(), False
    if isinstance(raw, str):
        role = _clean_role(raw)
        return (frozenset({role}), True) if role else (frozenset(), False)
    if isinstance(raw, (list, tuple, set, frozenset)):
        if len(raw) == 0:
            return frozenset(), True
        roles = {role for role in (_clean_role(item) for item in raw) if role}
        # A list of values that are not role names is malformed, not "no roles".
        return (frozenset(roles), True) if roles else (frozenset(), False)
    return frozenset(), False


def load_account(user: Any) -> AccountSnapshot:
    """Build an `AccountSnapshot` from a user document.

    Never raises and never connects to anything: a missing, partial or malformed
    record yields a snapshot whose missing facts are visible to the caller.
    """
    if user is None:
        return AccountSnapshot()
    if isinstance(user, AccountSnapshot):
        return user
    if not isinstance(user, Mapping):
        return AccountSnapshot()

    roles, roles_known = normalize_roles(user.get("roles"))
    is_active_flag = user.get("isActive")
    can_login = user.get("canLogin")

    return AccountSnapshot(
        user_id=user.get("_id"),
        roles=roles,
        roles_known=roles_known,
        is_admin_flag=user.get("isAdmin") is True,
        declared_account_type=_clean_str(user.get("accountType")),
        account_status=_clean_str(user.get("accountStatus")),
        is_active_flag=is_active_flag if isinstance(is_active_flag, bool) else None,
        can_login=can_login if isinstance(can_login, bool) else None,
        legacy_status=_clean_str(user.get("status")),
        company_id=user.get("companyId"),
        employee_status=_clean_str(user.get("employeeStatus")),
        employee_role_id=user.get("roleId"),
        linked_seller_id=user.get("sellerId"),
    )


def as_snapshot(value: Any) -> AccountSnapshot:
    """Accept a snapshot or a raw user document and return a snapshot."""
    if isinstance(value, AccountSnapshot):
        return value
    return load_account(value)


def has_role(account: Any, role: str) -> bool:
    """True only when the role is explicitly present in `roles`."""
    return as_snapshot(account).has_role(role)


def is_admin_account(account: Any) -> bool:
    """Platform admin: the `isAdmin` flag, or legacy read-compat `roles: admin`.

    Admin is an authorization bypass, not a seller classification - see
    account_type.account_kind, which never turns an admin into a seller.
    """
    snapshot = as_snapshot(account)
    return snapshot.is_admin_flag or snapshot.has_role(ROLE_ADMIN)


def has_employee_context(account: Any) -> bool:
    """IDENTITY: is this account an employee, or linked to an employer?

    Identity question only, and deliberately answers True for a *disabled*
    employee: such a record is still an employee (its account kind stays
    `employee`, its employer link is still readable), it simply may not act.
    Authorization must therefore never branch on this function; it calls
    `employee_access_state` (or `is_active_employee`) instead.
    """
    snapshot = as_snapshot(account)
    if snapshot.has_role(ROLE_EMPLOYEE):
        return True
    if snapshot.declared_account_type == ROLE_EMPLOYEE:
        return True
    return bool(snapshot.company_id) and snapshot.employee_status in EMPLOYEE_LINKED_STATUSES


def employee_access_state(account: Any) -> str:
    """AUTHORIZATION: may this employee act right now?

    Only an explicit `employeeStatus == "active"` authorizes. `disabled` is a
    refusal. Anything else - missing, empty, or an unrecognised value - is
    `unknown`, which callers must treat as a refusal (fail closed), so that a
    record carrying `companyId` but no usable employee status can never be
    admitted on the strength of the employer link alone.
    """
    status = as_snapshot(account).employee_status
    if status == EMPLOYEE_STATUS_ACTIVE:
        return EMPLOYEE_ACCESS_ACTIVE
    if status == EMPLOYEE_STATUS_DISABLED:
        return EMPLOYEE_ACCESS_DISABLED
    return EMPLOYEE_ACCESS_UNKNOWN


def is_active_employee(account: Any) -> bool:
    """True only for an employee-shaped record whose access is explicitly active."""
    snapshot = as_snapshot(account)
    return has_employee_context(snapshot) and employee_access_state(snapshot) == EMPLOYEE_ACCESS_ACTIVE


def is_deleted(account: Any) -> bool:
    """Account marked deleted. The only lifecycle state that blocks every call."""
    return as_snapshot(account).account_status == ACCOUNT_STATUS_DELETED


def account_state(account: Any) -> str:
    """Lifecycle state of the account, in one place.

    `deleted`      accountStatus == "deleted"
    `inactive`     deleted, isActive False, or canLogin False
    `unknown`      no usable lifecycle facts on the record
    `active`       facts present and none of the above
    """
    snapshot = as_snapshot(account)
    if snapshot.account_status == ACCOUNT_STATUS_DELETED:
        return "deleted"
    if snapshot.is_active_flag is False or snapshot.can_login is False:
        return "inactive"
    if snapshot.account_status is None and snapshot.is_active_flag is None and snapshot.can_login is None:
        return "unknown"
    return "active"


def missing_identity_facts(user: Any) -> tuple:
    """Convenience for diagnostics: which identity facts a record lacks."""
    return load_account(user).missing_facts()


def role_names(account: Any) -> tuple:
    """Sorted canonical roles, for stable logging and test assertions."""
    return tuple(sorted(as_snapshot(account).roles))