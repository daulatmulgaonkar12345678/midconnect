"""
Account kind: the single derivation of "what kind of account is this".

Rules (P1)
----------
1. `roles` is authoritative for role membership. The kind is derived from
   membership in `roles`, never from the position of a role in that list.
2. `isSeller` is not role membership and never grants seller status.
3. A missing `accountType` is a missing fact, never a `"seller"` default.
4. `accountType` is read for compatibility only. It is not a source of truth and
   nothing in this codebase writes it (`grep '"accountType"'` finds no writer in
   server.py, routers/ or services/), so it can only ever confirm or contradict
   the roles; where it would invent a seller, the kind is `unknown` instead.
5. An admin stays an admin: admin is never classified as a seller.
6. Anything unrecognised or absent resolves to `unknown`, which protected seller
   operations must treat as a denial.

Derivation order (fixed, so multi-role users resolve deterministically):
    admin     isAdmin is True, or "admin" in roles
    employee  employee-shaped account whose employee access is NOT active
              (disabled, or status unreadable) - it may not act, so it is never
              reported as an *active* seller account even when roles also holds
              "seller"
    seller    "seller" in roles                     <- the only way to be a seller
    employee  employee-shaped account with active employee access
    buyer     "buyer" in roles, or accountType "buyer"
    unknown   none of the above, or malformed role facts

Label versus authorization (P1b)
--------------------------------
This function is a *descriptive* label and never grants anything. Authorization
answers through `business_tools_verdict` and `resolve_seller_id`, which both
evaluate employee context before seller membership; the derivation above mirrors
that precedence for the one case where it changes the answer (an employee that
may not act), so the label and the decision cannot contradict each other there.

The label is consumed to choose a *response shape* in exactly one place,
`GET /permissions` (routers/business_tools_router.py), where "seller" means "the
seller admin gets the full permission set". An *active* seller+employee record is
therefore still labelled `seller` for compatibility with that mapping, while its
access is scoped as an employee by `resolve_seller_id`. Changing that label
would silently downgrade a seller who is also an employee, so it is left as is
and documented here instead.
"""

from __future__ import annotations

from typing import Any

from services.account.identity import (
    EMPLOYEE_ACCESS_ACTIVE,
    ROLE_ADMIN,
    ROLE_BUYER,
    ROLE_EMPLOYEE,
    ROLE_SELLER,
    AccountSnapshot,
    as_snapshot,
    employee_access_state,
    has_employee_context,
)

ACCOUNT_KIND_ADMIN = "admin"
ACCOUNT_KIND_SELLER = "seller"
ACCOUNT_KIND_EMPLOYEE = "employee"
ACCOUNT_KIND_BUYER = "buyer"
ACCOUNT_KIND_UNKNOWN = "unknown"

ACCOUNT_KINDS = (
    ACCOUNT_KIND_ADMIN,
    ACCOUNT_KIND_SELLER,
    ACCOUNT_KIND_EMPLOYEE,
    ACCOUNT_KIND_BUYER,
)


def account_kind(account: Any) -> str:
    """Resolve the account kind from role membership and account facts.

    Accepts an `AccountSnapshot` or a raw user document. Never raises, never
    defaults to a privileged kind, never reads `roles[0]`.
    """
    snapshot = as_snapshot(account)
    return _kind_of(snapshot)


def _kind_of(snapshot: AccountSnapshot) -> str:
    if snapshot.is_admin_flag or snapshot.has_role(ROLE_ADMIN):
        return ACCOUNT_KIND_ADMIN
    in_employee_context = has_employee_context(snapshot)
    if in_employee_context and employee_access_state(snapshot) != EMPLOYEE_ACCESS_ACTIVE:
        # Employee identity is present but employee authorization is not: a
        # disabled (or unverifiable) employee may not act. Reporting it as a
        # seller because `roles` also carries "seller" would contradict the
        # decision `business_tools_verdict` and `resolve_seller_id` make, which
        # both evaluate employee context first.
        return ACCOUNT_KIND_EMPLOYEE
    if snapshot.has_role(ROLE_SELLER):
        return ACCOUNT_KIND_SELLER
    if in_employee_context:
        return ACCOUNT_KIND_EMPLOYEE
    if snapshot.has_role(ROLE_BUYER) or snapshot.declared_account_type == ROLE_BUYER:
        return ACCOUNT_KIND_BUYER
    return ACCOUNT_KIND_UNKNOWN


def is_seller_account(account: Any) -> bool:
    """Seller membership, strictly: the `seller` role must be present.

    `isSeller`, `accountType` and any other stored flag are never sufficient.
    """
    return as_snapshot(account).has_role(ROLE_SELLER)


def is_buyer_only_account(account: Any) -> bool:
    """Buyer membership with no seller, employee or admin role.

    A buyer+seller account is not buyer-*only*: its seller access is evaluated
    separately, by the operation that needs it.
    """
    snapshot = as_snapshot(account)
    if snapshot.has_role(ROLE_SELLER) or snapshot.has_role(ROLE_EMPLOYEE):
        return False
    if snapshot.is_admin_flag or snapshot.has_role(ROLE_ADMIN):
        return False
    return snapshot.has_role(ROLE_BUYER) or snapshot.declared_account_type == ROLE_BUYER


def roles_of(account: Any) -> frozenset:
    """Role membership as authorization sees it."""
    return as_snapshot(account).roles