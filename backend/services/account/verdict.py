"""
Authorization verdicts: one small, explicit answer to "may this account do this?".

Three outcomes, kept distinct on purpose:

    ALLOWED  the required role is present
    DENIED   the role facts are present and the required role is not among them
    UNKNOWN  the role facts are missing or malformed

DENIED and UNKNOWN both keep a protected operation closed (fail closed), but they
are not the same fact: DENIED is a decision about the account, UNKNOWN is a
missing input. Collapsing them is how the old `accountType` default managed to
grant seller access to accounts that had never declared anything.

Nothing here talks to HTTP, a database or a response body it cannot express as a
stable machine reason. Callers translate a verdict to their own response.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from services.account.account_type import (
    ACCOUNT_KIND_ADMIN,
    account_kind,
)
from services.account.identity import (
    EMPLOYEE_ACCESS_ACTIVE,
    EMPLOYEE_ACCESS_DISABLED,
    ROLE_EMPLOYEE,
    ROLE_SELLER,
    AccountSnapshot,
    as_snapshot,
    employee_access_state,
    has_employee_context,
    is_deleted,
)

VERDICT_ALLOWED = "ALLOWED"
VERDICT_DENIED = "DENIED"
VERDICT_UNKNOWN = "UNKNOWN"

# Stable machine reasons. Human wording is produced by the caller, once.
REASON_ROLE_REQUIRED = "ROLE_REQUIRED"
REASON_ROLE_UNKNOWN = "ROLE_UNKNOWN"
REASON_ACCOUNT_DELETED = "ACCOUNT_DELETED"
REASON_IDENTITY_UNAVAILABLE = "IDENTITY_UNAVAILABLE"
# Employee identity is not employee authorization: a disabled employee is
# identifiable but may not act, and an unreadable status is never permission.
REASON_EMPLOYEE_DISABLED = "EMPLOYEE_DISABLED"
REASON_EMPLOYEE_STATUS_UNKNOWN = "EMPLOYEE_STATUS_UNKNOWN"
# An active employee whose employer link does not resolve to a valid seller
# account has no seller business scope. Fail closed.
REASON_EMPLOYER_INELIGIBLE = "EMPLOYER_INELIGIBLE"
REASON_PERMISSION_DENIED = "PERMISSION_DENIED"

# The role a seller business-tool operation requires.
BUSINESS_TOOL_REQUIRED_ROLE = ROLE_SELLER


@dataclass(frozen=True)
class Verdict:
    """The answer to one authorization question. Immutable and self-describing."""

    allowed: bool
    state: str
    reason: str | None = None
    role: str | None = None

    @property
    def is_denied(self) -> bool:
        return not self.allowed

    @property
    def is_unknown(self) -> bool:
        """True when the refusal was caused by missing or malformed facts."""
        return self.state == VERDICT_UNKNOWN

    def detail(self, message: str | None = None) -> dict:
        """HTTP body in the project's established authorization shape."""
        return {
            "error": self.reason or REASON_ROLE_REQUIRED,
            "message": message or default_message(self.reason, self.role),
        }


def allow(role: str | None = None) -> Verdict:
    return Verdict(allowed=True, state=VERDICT_ALLOWED, role=role)


def deny(reason: str, role: str | None = None) -> Verdict:
    return Verdict(allowed=False, state=VERDICT_DENIED, reason=reason, role=role)


def unknown(reason: str, role: str | None = None) -> Verdict:
    return Verdict(allowed=False, state=VERDICT_UNKNOWN, reason=reason, role=role)


def default_message(reason: str | None, role: str | None = None) -> str:
    """Single source of the human sentence for a refusal reason."""
    if reason == REASON_ROLE_UNKNOWN:
        return "Your account roles could not be determined, so this action is not available."
    if reason == REASON_ACCOUNT_DELETED:
        return "Account has been deactivated"
    if reason == REASON_EMPLOYEE_DISABLED:
        return "Your employee access has been disabled."
    if reason == REASON_EMPLOYEE_STATUS_UNKNOWN:
        return "Your employee access could not be verified, so this action is not available."
    if reason == REASON_EMPLOYER_INELIGIBLE:
        return "Your employer's seller account is not eligible for this action."
    if reason == REASON_PERMISSION_DENIED:
        return "Your employee role does not permit this action."
    if reason == REASON_IDENTITY_UNAVAILABLE:
        return "Account identity is incomplete, so this action is not available."
    if role == ROLE_SELLER:
        return "You must register as a seller to access this section."
    return "You do not have permission to perform this action."


def role_verdict(account: Any, required_role: str) -> Verdict:
    """Does the account hold the role this operation requires?

    Role membership comes from `roles` only. A platform admin is answered by the
    admin facts (`is_admin_account`), not here, so an admin is never turned into
    a seller by this function.
    """
    snapshot = as_snapshot(account)
    return _role_verdict(snapshot, required_role)


def _role_verdict(snapshot: AccountSnapshot, required_role: str) -> Verdict:
    if snapshot.has_role(required_role):
        return allow(required_role)
    if not snapshot.roles_known:
        return unknown(REASON_ROLE_UNKNOWN, required_role)
    return deny(REASON_ROLE_REQUIRED, required_role)


def business_tools_verdict(account: Any) -> Verdict:
    """May this account use the seller business tools?

    Allowed for a seller, for an employee whose access is explicitly active
    (whose own permission checks and company scoping run afterwards, unchanged),
    and for a platform admin through its admin facts. A buyer-only account is
    denied; a record whose roles cannot be read is UNKNOWN, which the caller must
    treat as a denial.

    Employee identity and employee authorization are decided separately: an
    employee record is always identifiable, but only `employeeStatus == "active"`
    authorizes it. A disabled employee is refused even when the same record also
    carries a seller role, and `companyId` on its own never admits a request.
    """
    snapshot = as_snapshot(account)
    if is_deleted(snapshot):
        return deny(REASON_ACCOUNT_DELETED)
    kind = account_kind(snapshot)
    if kind == ACCOUNT_KIND_ADMIN:
        return allow(ACCOUNT_KIND_ADMIN)
    if has_employee_context(snapshot):
        state = employee_access_state(snapshot)
        if state == EMPLOYEE_ACCESS_DISABLED:
            return deny(REASON_EMPLOYEE_DISABLED, ROLE_EMPLOYEE)
        if state != EMPLOYEE_ACCESS_ACTIVE:
            # Missing, empty or unrecognised employee status: fail closed.
            return unknown(REASON_EMPLOYEE_STATUS_UNKNOWN, ROLE_EMPLOYEE)
        return allow(ROLE_EMPLOYEE)
    if snapshot.has_role(ROLE_SELLER):
        return allow(ROLE_SELLER)
    if snapshot.company_id:
        # An employer link with no reusable employee status is not an employee
        # authorization and not a buyer: fail closed rather than admit on the
        # strength of companyId alone.
        return unknown(REASON_EMPLOYEE_STATUS_UNKNOWN, ROLE_EMPLOYEE)
    if not snapshot.roles_known and snapshot.declared_account_type is None:
        return unknown(REASON_ROLE_UNKNOWN, BUSINESS_TOOL_REQUIRED_ROLE)
    return deny(REASON_ROLE_REQUIRED, BUSINESS_TOOL_REQUIRED_ROLE)