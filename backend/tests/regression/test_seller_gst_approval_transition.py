"""
Seller lifecycle — GST approval must set the authoritative sellerStatus.

Uses the production ``approve_gst`` closure against the in-memory stand-in
(no database, no network). Asserts the transition is conditional:

- A pending seller with GST approved becomes sellerStatus "approved".
- A suspended, banned, rejected or missing-status seller is NOT promoted.
- GST fields are written exactly as before, including for re-approval.
- Legacy top-level ``status`` is never used as the publication signal.
"""
import asyncio
import os
import sys

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests", "regression"))

from test_gst_verification_contract import (  # noqa: E402
    FakeDb, _Admin, _build, _route, _seller, gov,  # noqa: F401  (gov is a pytest fixture)
)


def _approve(gov_mod, seller):
    db = FakeDb([seller])
    handler = _route(_build(gov_mod, db), "approve_gst")
    res = asyncio.run(handler(str(seller["_id"]), type("R", (), {"client": None})(),
                              current_user={"_id": _Admin._id}))
    return res, db.users.docs[0]


def test_pending_seller_is_promoted_to_approved_on_gst_approval(gov):
    seller = _seller(status="pending")
    seller["sellerStatus"] = "pending"
    res, stored = _approve(gov, seller)
    assert res["success"] is True
    assert stored["sellerStatus"] == "approved"
    assert stored["gst"]["verified"] is True


@pytest.mark.parametrize("current", ["suspended", "banned", "rejected"])
def test_non_pending_seller_is_not_promoted(gov, current):
    seller = _seller(status="pending")
    seller["sellerStatus"] = current
    _, stored = _approve(gov, seller)
    # GST is still recorded, but the seller is not reinstated or approved.
    assert stored["gst"]["verified"] is True
    assert stored["sellerStatus"] == current


def test_missing_seller_status_is_not_promoted(gov):
    seller = _seller(status="pending")
    seller.pop("sellerStatus", None)
    _, stored = _approve(gov, seller)
    assert stored["gst"]["verified"] is True
    assert "sellerStatus" not in stored, "missing sellerStatus must stay missing"


def test_legacy_top_level_status_is_not_publication_signal(gov):
    # A legacy status of "active" must never be treated as sellerStatus "active".
    seller = _seller(status="active")
    seller["sellerStatus"] = "suspended"
    _, stored = _approve(gov, seller)
    assert stored["sellerStatus"] == "suspended"


def test_gst_approval_never_sets_active(gov):
    # "active" is not an approval value; GST approval only ever writes "approved".
    seller = _seller(status="pending")
    seller["sellerStatus"] = "pending"
    _, stored = _approve(gov, seller)
    assert stored["sellerStatus"] != "active"


def test_reapproval_of_already_approved_seller_keeps_gst_and_status(gov):
    seller = _seller(status="active")
    seller["sellerStatus"] = "approved"
    res, stored = _approve(gov, seller)
    assert res["success"] is True
    assert stored["gst"]["verified"] is True
    assert stored["sellerStatus"] == "approved"
