"""
GSTIN update service — the single entry point for a seller changing their GSTIN.

A seller may *submit* a GSTIN. A seller may never set its verification state:
``gst.verified`` / ``gst.status`` / ``verifiedAt`` / ``verifiedBy`` are written
only by the admin governance workflow (``routers/admin_governance_router`` and
``PATCH /admin/users/{id}/verify-gst``). Both seller-facing profile endpoints
route GSTIN changes through ``update_seller_gstin`` so they cannot drift apart.

Canonical document shape (SSOT — see ``test_gst_verification_contract``)::

    gst: {
        number: str,
        status: "pending" | "verified" | "rejected",
        verified: bool,
        verifiedAt / verifiedBy          # admin approval
        rejectedAt / rejectedBy / rejectionReason   # admin rejection
        invoiceGstEnabled: bool          # business preference, NOT verification
    }

The invoice GST preference is deliberately a *separate* field: it drives tax
calculation on invoices and quotations only and can never mark a seller
verified. Legacy documents stored that preference in ``gst.status`` as
``"enabled"``/``"disabled"``; ``invoice_gst_enabled`` still honours those while
new writes go to ``gst.invoiceGstEnabled``.

This module never touches ``publication_eligibility``: public visibility still
requires ``gst.verified is True``, so a GSTIN change naturally removes the
seller's listings from qualifying without any listing being republished.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from bson import ObjectId

# Same 15-character pattern the registration/become-seller validators already
# apply, so a GSTIN accepted here is accepted everywhere (and vice versa).
GSTIN_PATTERN = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$")

# GST state codes (01-38 states/UTs, 97 "other territory", 99 centre jurisdiction).
GSTIN_STATE_CODES = frozenset(
    {f"{code:02d}" for code in range(1, 39)} | {"97", "99"}
)

# Values that mean "invoice tax preference", not a verification outcome.
INVOICE_PREFERENCE_VALUES = ("enabled", "disabled")

# Verification-domain outcomes a seller is never allowed to write.
VERIFICATION_STATUS_VALUES = ("pending", "verified", "rejected")


class GstinError(ValueError):
    """Base class for GSTIN update failures."""

    status_code = 422
    code = "GSTIN_INVALID"


class GstinInvalid(GstinError):
    """Format or state-code validation failed."""

    status_code = 422
    code = "GSTIN_INVALID"


class GstinAlreadyRegistered(GstinError):
    """Another account already owns this GSTIN."""

    status_code = 409
    code = "GSTIN_ALREADY_REGISTERED"


class GstinNotPermitted(GstinError):
    """The caller tried to write a verification-domain value."""

    status_code = 422
    code = "GSTIN_VERIFICATION_NOT_SELLER_CONTROLLED"


def normalize_gstin(value: Any) -> str:
    """Normalize a submitted GSTIN for comparison and storage.

    ``strip().upper()`` only: casing and surrounding whitespace must never look
    like a GSTIN change, because a "change" revokes verification.
    """
    if value is None:
        return ""
    return str(value).strip().upper()


def validate_gstin(value: str) -> Tuple[bool, Optional[str]]:
    """Return ``(is_valid, error_message)`` for an already-normalized GSTIN."""
    if not value:
        return False, "GSTIN is required"
    if len(value) != 15:
        return False, "GSTIN must be exactly 15 characters"
    if not GSTIN_PATTERN.match(value):
        return False, "Invalid GSTIN format"
    if value[:2] not in GSTIN_STATE_CODES:
        return False, f"Invalid GSTIN state code '{value[:2]}'"
    return True, None


def current_gstin(user: Dict[str, Any]) -> str:
    """The stored canonical GSTIN, normalized. Legacy root value if no canonical one."""
    gst = (user or {}).get("gst") or {}
    number = gst.get("number")
    if not number:
        number = (user or {}).get("gstNumber")
    return normalize_gstin(number)


def gst_is_verified(user: Dict[str, Any]) -> bool:
    """Exact-Boolean read of the canonical verification flag."""
    return ((user or {}).get("gst") or {}).get("verified") is True


def invoice_gst_enabled(user: Dict[str, Any]) -> bool:
    """Invoice/quote tax preference, independent of verification.

    New writes land in ``gst.invoiceGstEnabled``. Legacy documents that used
    ``gst.status == "disabled"`` as the switch are still honoured, so no
    seller's invoice output changes on migration.
    """
    gst = (user or {}).get("gst") or {}
    explicit = gst.get("invoiceGstEnabled")
    if isinstance(explicit, bool):
        return explicit
    return gst.get("status") != "disabled"


def parse_invoice_preference(value: Any) -> Optional[bool]:
    """Map a seller-supplied ``gstStatus`` to the invoice preference.

    Returns ``None`` when the value is not an invoice preference at all, which
    lets the caller reject it. Accepts ``enabled``/``disabled`` (the existing
    settings toggle) and also real booleans.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    token = str(value).strip().lower()
    if token == "enabled":
        return True
    if token == "disabled":
        return False
    return None


async def _gstin_owned_by_another(db, gstin: str, user_id: ObjectId) -> bool:
    """True when a different account already registered this GSTIN.

    Checks the canonical ``gst.number`` and the legacy root ``gstNumber`` so a
    duplicate cannot slip through via a document the migration has not reached.
    """
    existing = await db.users.find_one(
        {
            "_id": {"$ne": user_id},
            "$or": [
                {"gst.number": gstin},
                {"gstNumber": gstin},
            ],
        },
        {"_id": 1},
    )
    return existing is not None


async def update_seller_gstin(
    db,
    user_id: ObjectId,
    submitted_gstin: Any,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Apply a seller-submitted GSTIN change under the canonical rules.

    * unchanged after normalization -> the document is not touched at all, so
      existing verification and its metadata survive a casing/space edit;
    * changed -> validated, checked for duplicate ownership (409), then stored
      with ``verified: False`` and pending state, clearing prior verification
      metadata. The seller cannot carry old verification across;
    * invalid -> raises ``GstinInvalid`` before any write.

    Returns a small result dict describing what happened. Never raises for an
    unchanged value.
    """
    now = now or datetime.now(timezone.utc)
    # Both profile endpoints pass the document's own _id, but accept a string so a
    # caller can never silently target nothing (or look like a duplicate of
    # itself) because of an id-type mismatch.
    if isinstance(user_id, str):
        try:
            user_id = ObjectId(user_id)
        except Exception:
            raise GstinInvalid("Account not found")

    normalized = normalize_gstin(submitted_gstin)
    if not normalized:
        raise GstinInvalid("GSTIN is required")

    user = await db.users.find_one({"_id": user_id}, {"gst": 1, "gstNumber": 1})
    if user is None:
        raise GstinInvalid("Account not found")

    previous = current_gstin(user)
    if previous and previous == normalized:
        # Same GSTIN: preserve verification status and metadata untouched.
        return {
            "changed": False,
            "gstin": normalized,
            "verified": gst_is_verified(user),
            "resetVerification": False,
        }

    ok, error = validate_gstin(normalized)
    if not ok:
        raise GstinInvalid(error or "Invalid GSTIN")

    if await _gstin_owned_by_another(db, normalized, user_id):
        raise GstinAlreadyRegistered("This GSTIN is already registered to another account")

    # A new GSTIN always starts unverified. Clearing the admin metadata keeps
    # the queue and the seller's badge honest at the same moment.
    await db.users.update_one(
        {"_id": user_id},
        {
            "$set": {
                "gst.number": normalized,
                "gst.status": "pending",
                "gst.verified": False,
                "gst.updatedAt": now,
                "updatedAt": now,
            },
            "$unset": {
                "gst.verifiedAt": "",
                "gst.verifiedBy": "",
                "gst.rejectedAt": "",
                "gst.rejectedBy": "",
                "gst.rejectionReason": "",
                "gst.isVerified": "",
            },
        },
    )
    return {
        "changed": True,
        "gstin": normalized,
        "verified": False,
        "resetVerification": True,
    }


async def set_invoice_gst_preference(db, user_id: ObjectId, enabled: bool, *, now: Optional[datetime] = None) -> None:
    """Store the invoice GST preference without touching verification fields."""
    now = now or datetime.now(timezone.utc)
    await db.users.update_one(
        {"_id": user_id},
        {"$set": {"gst.invoiceGstEnabled": bool(enabled), "updatedAt": now}},
    )


__all__ = [
    "GSTIN_PATTERN",
    "GSTIN_STATE_CODES",
    "GstinError",
    "GstinInvalid",
    "GstinAlreadyRegistered",
    "GstinNotPermitted",
    "normalize_gstin",
    "validate_gstin",
    "current_gstin",
    "gst_is_verified",
    "invoice_gst_enabled",
    "parse_invoice_preference",
    "update_seller_gstin",
    "set_invoice_gst_preference",
]
