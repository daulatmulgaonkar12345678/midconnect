"""
Shared permission utilities for all routers.
Single source of truth for auth, role checks, and seller scoping.

Role membership comes from the account's `roles` array (services/account/identity.py);
the account kind is derived once (services/account/account_type.py); and every
authorization answer is an explicit allowed/denied/unknown verdict
(services/account/verdict.py). Nothing here defaults a missing `accountType` to
"seller", and `isSeller` never grants seller access.
"""

from dataclasses import dataclass

from fastapi import HTTPException
from bson import ObjectId
from bson.errors import InvalidId
from pymongo.errors import PyMongoError
import logging

from services.account.account_type import (
    ACCOUNT_KIND_EMPLOYEE,
    account_kind,
    is_seller_account,
)
from services.account.identity import (
    EMPLOYEE_ACCESS_ACTIVE,
    EMPLOYEE_ACCESS_DISABLED,
    ROLE_EMPLOYEE,
    employee_access_state,
    has_employee_context,
    is_admin_account,
    is_deleted,
    load_account,
)
from services.account.verdict import (
    REASON_EMPLOYEE_DISABLED,
    REASON_EMPLOYEE_STATUS_UNKNOWN,
    REASON_EMPLOYER_INELIGIBLE,
    REASON_IDENTITY_UNAVAILABLE,
    REASON_PERMISSION_DENIED,
    REASON_ROLE_REQUIRED,
    business_tools_verdict,
)

logger = logging.getLogger(__name__)

# Response detail for a business-tool request from an account without the role.
ROLE_REQUIRED_MESSAGE = "You must register as a seller to access this section."
# Employee identity is not employee authorization.
EMPLOYEE_DISABLED_MESSAGE = "Your employee access has been disabled."
EMPLOYEE_STATUS_UNKNOWN_MESSAGE = (
    "Your employee access could not be verified, so this action is not available."
)


# Permission keys an employee sub-account may be granted, mapped to the
# (module, level) pair they select in the normalized permission document.
# Single source: check_user_permission and the seller-scope resolver both read
# it, so an employee's seller authority cannot drift from its own permission map.
EMPLOYEE_PERMISSION_MAP = {
    "create_invoice": ("invoices", "edit"),
    "manage_buyers": ("buyers", "edit"),
    "manage_suppliers": ("suppliers", "edit"),
    # `manage_inventory` and `manage_listings` deliberately select the SAME
    # stored bit. The employee permission document has one edit flag per module,
    # so "can change prices" and "can publish listings" are NOT separable at the
    # data layer; keeping two key names preserves every existing employee
    # document, but they must never be described as independent security
    # boundaries. Only the read/write split below is real.
    "manage_inventory": ("inventory", "edit"),
    "manage_listings": ("inventory", "edit"),
    # Read-only seller-side visibility: a weaker grant than either write key, so
    # an employee who may look at listings cannot thereby edit, price or publish.
    "view_listings": ("inventory", "view"),
    "view_purchase_price": ("inventory", "view"),
    # Dashboard statistics and account facts are reads, not inventory writes.
    "view_reports": ("reports", "view"),
    "view_dashboard": ("dashboard", "view"),
    # Inquiries belong with quotations: accepting an inquiry CREATES a quotation,
    # so read and manage are the view/edit pair of that one module. Nothing here
    # borrows `dashboard.view` any more, which is what previously let a read-only
    # grant accept, reject and report inquiries.
    "view_enquiries": ("quotations", "view"),
    "manage_enquiries": ("quotations", "edit"),
    "manage_employees": ("employees", "edit"),
    "manage_roles": ("employees", "edit"),
}

# Extra module bits that also satisfy a permission key, tried only when the
# primary mapping above is not granted. This exists so that employees whose
# stored permission document grants the pre-split bit keep working after a key
# is re-homed, WITHOUT widening any write path: only read keys appear here, so a
# legacy grant can never authorize a mutation.
LEGACY_PERMISSION_ALIASES = {
    # Before inquiries moved to `quotations`, reading the inquiry list required
    # `dashboard.view`. Employees granted that bit keep read access to inquiries.
    "view_enquiries": (("dashboard", "view"),),
}

# The permission keys an employee may hold, derived from the map above so a new
# key is exposed by /my-permissions without a second list to keep in sync.
ALL_EMPLOYEE_PERMISSIONS = tuple(EMPLOYEE_PERMISSION_MAP)

# users.status values that make an employer seller account ineligible as a
# business owner. Fail closed: an ineligible employer grants no seller scope.
EMPLOYER_BLOCKED_STATUSES = ("suspended", "banned", "deleted", "inactive", "archived")


def employee_permission_granted(user: dict, permission: str) -> bool:
    """Does this employee's own `employeePermissions` grant `permission`?

    Identity/lifecycle is checked by the caller. This only answers the
    permission question, from the employee's explicit grant map - a missing map
    or a permission the map does not list is a denial (an employee is never
    granted a seller operation just because the account is active).

    `LEGACY_PERMISSION_ALIASES` lets a read-only key still be satisfied by the
    module bit that authorized it before the key was re-homed. Only read keys
    have aliases, so this can never widen a write path.
    """
    perms = user.get("employeePermissions")
    if not perms:
        return False
    normalized = normalize_permissions(perms)
    modules = normalized.get("modules", {})

    def _bit(module: str, level: str) -> bool:
        mod_perms = modules.get(module, {})
        if isinstance(mod_perms, dict):
            return mod_perms.get(level, False) is True
        if isinstance(mod_perms, bool):
            return mod_perms
        return False

    mapping = EMPLOYEE_PERMISSION_MAP.get(permission)
    if mapping and _bit(*mapping):
        return True

    for module, level in LEGACY_PERMISSION_ALIASES.get(permission, ()):
        if _bit(module, level):
            return True

    return False


def employee_permission_granted_any(user: dict, permissions: tuple[str, ...]) -> bool:
    """True when the employee holds at least one of `permissions`."""
    return any(employee_permission_granted(user, p) for p in permissions)


def normalize_permissions(perms: dict) -> dict:
    """Convert any permission format to the canonical format:
    {modules: {key: {view: bool, edit: bool}}, panels: {id: {canView, canCreate, canEdit}}}

    Handles:
    1. Old format: {inventory: {view: true, action: true}}
    2. Boolean format: {modules: {inventory: true}}
    3. New format: {modules: {inventory: {view: true, edit: true}}, panels: {...}}
    """
    if not perms:
        return {"modules": {}, "panels": {}}

    if "modules" in perms:
        raw_modules = perms.get("modules", {})
        normalized_modules = {}
        for key, val in raw_modules.items():
            if isinstance(val, dict) and ("view" in val or "edit" in val or "action" in val):
                # `action` is the pre-normalization name for edit and must be
                # honoured in this position too: a document that nests the old
                # keys under `modules` used to lose its edit authority here, so
                # an employee who could write was answered as view-only.
                normalized_modules[key] = {
                    "view": val.get("view", False),
                    "edit": val.get("edit", val.get("action", False)),
                }
            elif isinstance(val, bool):
                normalized_modules[key] = {"view": val, "edit": val}
            else:
                normalized_modules[key] = {"view": False, "edit": False}
        return {"modules": normalized_modules, "panels": perms.get("panels", {})}

    # Old format: { "inventory": {"view": true, "action": true}, ... }
    modules = {}
    for key, val in perms.items():
        if isinstance(val, dict) and ("view" in val or "action" in val):
            modules[key] = {"view": val.get("view", False), "edit": val.get("action", False)}
        elif isinstance(val, bool):
            modules[key] = {"view": val, "edit": val}
    return {"modules": modules, "panels": {}}


def is_platform_admin(user: dict) -> bool:
    """Platform admin, from the admin facts only (isAdmin, or legacy roles: admin)."""
    return is_admin_account(user)


def get_account_type(user: dict) -> str:
    """Account kind: admin | seller | employee | buyer | unknown.

    Derived from role membership; a user without a declared `accountType` and
    without a seller role is never reported as a seller.
    """
    return account_kind(user)


def resolve_seller_id(user: dict) -> str:
    """Business scope for this account.

    Admin -> own object id (unchanged), active employee -> employer company id
    (or linked seller id), seller role -> own object id. Employee identity and
    employee authorization are separate facts: a disabled employee is refused
    here, before any seller-scoped read, and an employee whose status cannot be
    read fails closed rather than falling back to the employer link. Any other
    account has no seller scope and is refused with ROLE_REQUIRED; a record
    whose identity facts are missing is refused as unavailable.
    """
    account = load_account(user)

    if is_platform_admin(account):
        if account.user_id is None:
            raise HTTPException(
                status_code=403,
                detail={"error": REASON_IDENTITY_UNAVAILABLE, "message": "Account identity is incomplete"},
            )
        return str(account.user_id)

    if has_employee_context(account):
        access = employee_access_state(account)
        if access == EMPLOYEE_ACCESS_DISABLED:
            raise HTTPException(
                status_code=403,
                detail={"error": REASON_EMPLOYEE_DISABLED, "message": EMPLOYEE_DISABLED_MESSAGE},
            )
        if access != EMPLOYEE_ACCESS_ACTIVE:
            if not account.company_id and not account.linked_seller_id:
                # No usable linkage at all: keep the pre-P1 explicit rejection
                # (and its exact detail string) rather than reporting a status.
                raise HTTPException(status_code=403, detail="Employee not linked to seller")
            raise HTTPException(
                status_code=403,
                detail={"error": REASON_EMPLOYEE_STATUS_UNKNOWN, "message": EMPLOYEE_STATUS_UNKNOWN_MESSAGE},
            )
        if account.company_id:
            return str(account.company_id)
        if not account.linked_seller_id:
            raise HTTPException(status_code=403, detail="Employee not linked to seller")
        return str(account.linked_seller_id)

    if is_seller_account(account):
        if account.user_id is None:
            raise HTTPException(
                status_code=403,
                detail={"error": REASON_IDENTITY_UNAVAILABLE, "message": "Account identity is incomplete"},
            )
        return str(account.user_id)

    raise HTTPException(
        status_code=403,
        detail={"error": REASON_ROLE_REQUIRED, "message": ROLE_REQUIRED_MESSAGE},
    )


def resolve_account_owner_id(user: dict) -> str:
    """Owner id for account-level facts (subscription, plan limits) only.

    Seller, employee and admin accounts keep their existing business scope; any
    other account owns its own account facts, so it resolves to itself. This
    never grants business-tool access - seller operations call
    resolve_seller_id, which refuses a non-seller account.

    An account with no `_id` has no owner at all: it is refused as incomplete
    rather than returning the literal string "None" (P1b, L1).
    """
    account = load_account(user)
    if is_platform_admin(account) or is_seller_account(account):
        return resolve_seller_id(user)
    if has_employee_context(account) and (
        account.has_role(ROLE_EMPLOYEE) or account.declared_account_type == ROLE_EMPLOYEE
    ):
        # An employee's subscription is the employer's subscription, so the
        # employee *lifecycle* decides whether those facts may be read. Delegate
        # to resolve_seller_id to reuse exactly that policy rather than returning
        # `companyId` directly: active -> employer (or linked seller) id,
        # disabled -> 403 EMPLOYEE_DISABLED, unreadable status or missing
        # linkage -> 403 (fail closed).
        #
        # Before P1c this branch returned the employer id for a *disabled*
        # employee, so get_effective_limits(..., account_owner=True) would hand a
        # non-acting account the employer's plan, feature flags and expiry.
        #
        # The employee role (or a declared employee accountType) is required:
        # `companyId` alone must never select another account's subscription.
        return resolve_seller_id(user)
    if account.user_id is None:
        raise HTTPException(
            status_code=403,
            detail={"error": REASON_IDENTITY_UNAVAILABLE, "message": "Account identity is incomplete"},
        )
    return str(account.user_id)


@dataclass(frozen=True)
class SellerScope:
    """The seller business scope an authorized account acts within.

    `seller_id` is the account that owns seller data (the employer for an
    employee, the account itself otherwise). `actor_id` is always the human who
    made the request, so a write can record `createdBy`/`updatedBy` separately
    from `sellerId`.
    """

    user: dict
    seller_id: str
    actor_id: str
    is_employee: bool


def _is_employee_account(account) -> bool:
    """Strong employee signal: the employee role, or a declared employee type.

    `companyId` alone is deliberately not enough to re-scope a seller's writes
    onto another account; it only becomes employee scope when the account also
    declares the employee role/type. Loose `companyId` is still handled by
    business_tools_verdict (which fails closed).
    """
    return has_employee_context(account) and (
        account.has_role(ROLE_EMPLOYEE) or account.declared_account_type == ROLE_EMPLOYEE
    )


async def _employee_role_permission(db, user: dict, permission: str) -> bool:
    """Employee permission from the assigned `roleId`, for employees without a
    per-employee grant map. A malformed role id is an ordinary denial."""
    role_id = user.get("roleId")
    if not role_id:
        return False
    try:
        role_oid = ObjectId(str(role_id))
    except (InvalidId, TypeError):
        return False
    try:
        role = await db.roles.find_one({"_id": role_oid, "isActive": True})
    except PyMongoError as e:
        logger.error("[SCOPE] role lookup unavailable: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="DATABASE_UNAVAILABLE")
    return bool(role and permission in role.get("permissions", []))


async def resolve_employer_seller_id(db, account) -> str | None:
    """Resolve an employee's employer to a valid seller account id, or None.

    Fail closed: the employer must exist, hold the authoritative `seller` role,
    not be deleted, not be inactive, and not be banned/suspended. A missing or
    ineligible employer never yields a seller scope.
    """
    employer_raw = account.company_id or account.linked_seller_id
    if not employer_raw:
        return None
    try:
        employer_oid = ObjectId(str(employer_raw))
    except (InvalidId, TypeError):
        return None
    try:
        employer = await db.users.find_one({"_id": employer_oid})
    except PyMongoError as e:
        logger.error("[SCOPE] employer lookup unavailable: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="DATABASE_UNAVAILABLE")
    if not employer:
        return None
    snapshot = load_account(employer)
    if is_deleted(snapshot):
        return None
    if not snapshot.has_role("seller"):
        return None
    if employer.get("isActive") is False:
        return None
    if employer.get("isBanned") is True or employer.get("isSuspended") is True:
        return None
    if employer.get("status") in EMPLOYER_BLOCKED_STATUSES:
        return None
    if employer.get("accountStatus") in ("deleted",):
        return None
    return str(employer_oid)


async def resolve_seller_write_scope(db, user: dict, permission: str) -> SellerScope:
    """Resolve the seller scope for a seller-side write/read, enforcing all gates.

    Admission and employee lifecycle come from the single business-tool verdict
    (buyer-only -> 403 ROLE_REQUIRED; disabled -> 403 EMPLOYEE_DISABLED; pending,
    missing or unknown status -> 403 EMPLOYEE_STATUS_UNKNOWN; bare companyId ->
    denied). An *employee* account must then satisfy three independent
    conditions before any seller-scoped write:

      1. employeeStatus is explicitly "active" (already guaranteed above);
      2. it holds the permission this operation requires - an active employee is
         never granted every seller operation;
      3. its employer link resolves to an existing, valid seller account with the
         authoritative seller role (fail closed otherwise).

    The returned scope uses the employer's seller id as `sellerId` and keeps the
    employee id separate as `actor_id` (recorded as createdBy/updatedBy).
    Sellers, admins and any non-employee keep their existing own-id scope.
    """
    require_business_tool_access(user)
    account = load_account(user)

    if is_platform_admin(account):
        if account.user_id is None:
            raise HTTPException(
                status_code=403,
                detail={"error": REASON_IDENTITY_UNAVAILABLE, "message": "Account identity is incomplete"},
            )
        return SellerScope(user=user, seller_id=str(account.user_id), actor_id=str(account.user_id), is_employee=False)

    if _is_employee_account(account):
        if employee_access_state(account) != EMPLOYEE_ACCESS_ACTIVE:
            raise HTTPException(
                status_code=403,
                detail={"error": REASON_EMPLOYEE_STATUS_UNKNOWN, "message": EMPLOYEE_STATUS_UNKNOWN_MESSAGE},
            )
        granted = employee_permission_granted(user, permission)
        if not granted:
            granted = await _employee_role_permission(db, user, permission)
        if not granted:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": REASON_PERMISSION_DENIED,
                    "message": f"Your employee role does not permit this action ({permission}).",
                },
            )
        employer_id = await resolve_employer_seller_id(db, account)
        if not employer_id:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": REASON_EMPLOYER_INELIGIBLE,
                    "message": "Your employer's seller account is not eligible for this action.",
                },
            )
        actor_id = str(account.user_id) if account.user_id is not None else ""
        return SellerScope(user=user, seller_id=employer_id, actor_id=actor_id, is_employee=True)

    if is_seller_account(account):
        if account.user_id is None:
            raise HTTPException(
                status_code=403,
                detail={"error": REASON_IDENTITY_UNAVAILABLE, "message": "Account identity is incomplete"},
            )
        return SellerScope(user=user, seller_id=str(account.user_id), actor_id=str(account.user_id), is_employee=False)

    raise HTTPException(
        status_code=403,
        detail={"error": REASON_ROLE_REQUIRED, "message": ROLE_REQUIRED_MESSAGE},
    )


def require_business_tool_access(user: dict) -> dict:
    """Require a seller business-tool account: seller, active employee, or admin.

    Used by the business-tool routers, whose every endpoint is a seller-side
    operation. A buyer-only account is refused with 403 ROLE_REQUIRED; a record
    whose roles cannot be read is refused as well (fail closed).

    Employee identity is not employee authorization: only an employee whose
    `employeeStatus` is explicitly "active" passes. A disabled employee is
    refused with 403 EMPLOYEE_DISABLED, and a missing or unrecognised status with
    403 EMPLOYEE_STATUS_UNKNOWN, before any seller-scoped data is read.
    """
    verdict = business_tools_verdict(user)
    if verdict.allowed:
        return user
    raise HTTPException(status_code=403, detail=verdict.detail())


async def check_user_permission(db, user: dict, permission: str) -> bool:
    """Does this account hold `permission`?

    L2 contract (documented, deliberately unchanged)
    ------------------------------------------------
    Seller authority here is independent of the account lifecycle state: a seller
    is answered `True` on role membership alone. That is intentional, because
    `authenticate_user` refuses a deleted account before any route body (and so
    before this helper) runs, making deletion a single decision in one place.

    A caller that invokes this helper directly with an already-deleted document
    must therefore enforce the lifecycle itself. Chaining `is_deleted()` into the
    seller branch was considered and rejected: it would create a second, weaker
    place where deletion is decided, and it cannot distinguish "deleted" from
    "unknown" for the legacy records that carry no lifecycle facts at all.
    """
    if is_platform_admin(user):
        return True

    account = load_account(user)

    # Seller authority comes from the seller role, never from a missing
    # accountType and never from the isSeller flag. An employee sub-account that
    # also carries a seller role keeps its employee permission mapping: it was
    # never granted blanket seller permission before P1 either.
    if is_seller_account(account) and account.declared_account_type != ACCOUNT_KIND_EMPLOYEE:
        return True

    emp_perms = user.get("employeePermissions")
    emp_status = user.get("employeeStatus")
    if emp_perms and emp_status == "active":
        return employee_permission_granted(user, permission)

    role_id = user.get("roleId")
    if not role_id:
        return False

    # A malformed role ID is an ordinary denial, not a database outage.
    try:
        role_oid = ObjectId(str(role_id))
    except (InvalidId, TypeError):
        return False

    try:
        role = await db.roles.find_one({"_id": role_oid, "isActive": True})
    except PyMongoError as e:
        logger.error("[PERMISSION] role lookup unavailable: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="DATABASE_UNAVAILABLE")
    except Exception as e:
        logger.error("[PERMISSION] role lookup failed unexpectedly: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Permission check failed")

    if role and permission in role.get("permissions", []):
        return True

    return False


async def require_user_permission(db, user: dict, permission: str):
    has_perm = await check_user_permission(db, user, permission)
    if not has_perm:
        raise HTTPException(status_code=403, detail=f"Permission denied: {permission} required")


async def authenticate_user(db, verify_token_func, authorization: str) -> dict:
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization header")
    token = authorization.replace("Bearer ", "")
    try:
        decoded_token = await verify_token_func(token)
    except HTTPException:
        # Intentional verifier decisions (401 invalid/revoked, 503 AUTH_UNAVAILABLE) pass through unchanged.
        raise
    except Exception as e:
        # Unexpected verifier failure: internal error, never a credential rejection.
        logger.error("[AUTH] token verification failed unexpectedly: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Authentication error")
    if not decoded_token:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    firebase_uid = decoded_token.get("uid")
    if not firebase_uid:
        raise HTTPException(status_code=401, detail="Invalid token payload")
    try:
        user = await db.users.find_one({"firebaseUid": firebase_uid})
    except PyMongoError as e:
        logger.error("[AUTH] user lookup unavailable: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="DATABASE_UNAVAILABLE")
    except Exception as e:
        logger.error("[AUTH] user lookup failed unexpectedly: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Authentication error")
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    account = load_account(user)
    if is_deleted(account):
        raise HTTPException(status_code=403, detail="Account has been deactivated")
    if account.declared_account_type == "employee" and user.get("status") != "active":
        # Unchanged rule: the employee lifecycle gate stays anchored to a declared
        # employee account type, exactly as before this change.
        raise HTTPException(status_code=403, detail="Employee account is inactive")
    # Employee IDENTITY, not the employer link, is what makes this a refusal: a
    # disabled employee is refused whether or not `companyId` is present (P1b).
    # Anchoring on identity rather than `employeeStatus` alone keeps a buyer-only
    # record that happens to carry a stray employeeStatus out of this gate, so a
    # legitimate buyer operation is never blocked by it.
    if account.employee_status == "disabled" and has_employee_context(account):
        raise HTTPException(status_code=403, detail="Employee account is disabled")
    
    # EMPLOYEE ACCESS ENFORCEMENT: Check if boss's maxEmployees allows employee access
    company_id = user.get("companyId") or user.get("companyOwnerId")
    employee_status = user.get("employeeStatus")
    if company_id and employee_status in ("active", "disabled"):
        if not is_platform_admin(user):
            try:
                from config.plan_features import get_effective_limits
                boss_user = {"_id": company_id, "roles": ["seller"], "isSeller": True}
                limits = await get_effective_limits(db, boss_user)
                max_employees = limits.get("maxEmployees", 0)
                if max_employees == 0:
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "error": "EMPLOYEE_ACCESS_BLOCKED",
                            "message": "Your employer's subscription does not include employee access. Please contact your employer to upgrade their plan.",
                        }
                    )
            except HTTPException:
                raise
            except PyMongoError as e:
                logger.error("[EMPLOYEE_GUARD] subscription lookup unavailable: %s", type(e).__name__)
                raise HTTPException(status_code=503, detail="DATABASE_UNAVAILABLE")
            except Exception as e:
                # Eligibility could not be verified: never let authentication continue.
                logger.error("[EMPLOYEE_GUARD] subscription check failed unexpectedly: %s", type(e).__name__)
                raise HTTPException(status_code=500, detail="Employee subscription check failed")
    
    return user
