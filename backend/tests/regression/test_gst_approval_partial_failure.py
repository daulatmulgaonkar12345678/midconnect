"""
GST approval partial failure — failure-injection regression (no database, no network).

approve_gst performs two writes: (1) GST verified, (2) sellerStatus pending -> approved.
If write 2 fails, the seller is GST-verified but still pending. These tests inject
that failure into the production route and prove that:

- the failure is surfaced (not swallowed as success) when the promotion raises;
- a retry (re-running approve or promote_pending_seller) completes the promotion;
- a retry never activates a suspended, banned, rejected or missing-status seller;
- a seller whose gst.verified is not True is never promoted.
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
    FakeDb, _Admin, _build, _route, _seller, _NoopAudit, gov,  # noqa: F401  (gov is a fixture)
)


class _FailingOnce:
    """Wraps FakeUsers and fails the first sellerStatus promotion write only."""

    def __init__(self, users):
        self._users = users
        self.fail_next_promotion = True

    async def update_one(self, query, update):
        if "sellerStatus" in query and self.fail_next_promotion:
            self.fail_next_promotion = False
            raise RuntimeError("injected: promotion write failed")
        return await self._users.update_one(query, update)

    def __getattr__(self, name):
        return getattr(self._users, name)


def _db_with(seller):
    db = FakeDb([seller])
    db.users = _FailingOnce(db.users)
    return db


def _request():
    return type("R", (), {"client": None})()


def _approve(gov_mod, db, seller_id):
    handler = _route(_build(gov_mod, db), "approve_gst")
    return asyncio.run(handler(str(seller_id), _request(), current_user={"_id": _Admin._id}))


def test_promotion_failure_is_surfaced_not_reported_as_success(gov):
    seller = _seller(status="pending")
    seller["sellerStatus"] = "pending"
    db = _db_with(seller)
    with pytest.raises(RuntimeError, match="injected"):
        _approve(gov, db, seller["_id"])
    # Write 1 landed: GST is verified, status still pending (the partial state).
    stored = db.users.docs[0]
    assert stored["gst"]["verified"] is True
    assert stored["sellerStatus"] == "pending"


def test_retry_after_partial_failure_completes_promotion(gov):
    seller = _seller(status="pending")
    seller["sellerStatus"] = "pending"
    db = _db_with(seller)
    with pytest.raises(RuntimeError):
        _approve(gov, db, seller["_id"])
    # Retry: the same approval, now with the injected failure cleared.
    res = _approve(gov, db, seller["_id"])
    assert res["success"] is True
    assert db.users.docs[0]["sellerStatus"] == "approved"
    assert db.users.docs[0]["gst"]["verified"] is True


@pytest.mark.parametrize("blocked", ["suspended", "banned", "rejected"])
def test_retry_never_activates_blocked_seller(gov, blocked):
    seller = _seller(status="pending")
    seller["sellerStatus"] = blocked
    db = _db_with(seller)
    # Retry path: GST write succeeds, promotion finds nothing to promote.
    db.users.fail_next_promotion = False
    _approve(gov, db, seller["_id"])
    stored = db.users.docs[0]
    assert stored["sellerStatus"] == blocked
    assert stored["gst"]["verified"] is True


def test_retry_never_activates_missing_status_seller(gov):
    seller = _seller(status="pending")
    seller.pop("sellerStatus", None)
    db = _db_with(seller)
    db.users.fail_next_promotion = False
    _approve(gov, db, seller["_id"])
    assert "sellerStatus" not in db.users.docs[0]


def test_promotion_requires_gst_verified_true(gov):
    # Direct helper check: a pending seller whose GST is not verified is never promoted.
    import routers.admin_governance_router as gov_mod

    seller = _seller(status="pending", verified=False)
    seller["sellerStatus"] = "pending"
    db = FakeDb([seller])
    promoted = asyncio.run(gov_mod.promote_pending_seller(db, seller["_id"], None))
    assert promoted == 0
    assert db.users.docs[0]["sellerStatus"] == "pending"
