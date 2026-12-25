"""
Seller lifecycle governance (disposable MongoDB only).

Exercises the real SellerGovernanceService methods (suspend / unsuspend / ban / warn)
against the disposable test database and checks the stored sellerStatus,
sellerStatusBeforeSuspension and legacy status, plus the central publication policy.
Audit and SEO-enqueue calls are replaced with recorders; everything else is real.
Does not import server.py.
"""
import asyncio
import os
import sys
import uuid
from unittest import mock

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402
from services import publication_eligibility as pe  # noqa: E402
from services import seller_governance_service as gov  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

# ``gst.number`` is public condition 3. Without it no seller in this file is publicly
# eligible, which silently turned test 9 below into "nobody is admitted".
GST_OK = {"verified": True, "number": "27AAAAA0000A1Z5", "status": "verified"}


def _run(coro):
    return asyncio.run(coro)


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient
    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
    try:
        return await fn(client[iso_name])
    finally:
        try:
            await client.drop_database(iso_name)
        finally:
            client.close()


# The account lifecycle half of the nine public conditions. Without it no seller in this
# file is publicly eligible, so test 9 below measured "nobody is admitted" rather than the
# question it asks. Governance tests 1-8 only read stored governance fields, so they are
# unaffected by the addition.
PUBLIC_ACCOUNT = {"status": "active", "accountStatus": "active", "isActive": True, "deletedAt": None}


def _seller(**fields):
    base = {"_id": ObjectId(), "roles": ["seller"], "isSeller": True, "gst": dict(GST_OK),
            **PUBLIC_ACCOUNT}
    base.update(fields)
    return base


async def _seed(db, doc):
    await db.users.insert_one(doc)
    return doc["_id"]


async def _read(db, sid):
    return await db.users.find_one({"_id": sid})


def _service(db):
    """Real service; audit and SEO enqueue are recorded, not executed."""
    svc = gov.SellerGovernanceService(db)
    return svc


class _Recorders:
    def __init__(self):
        self.audit = []
        self.enqueued = []


def _patch_side_effects(rec):
    async def fake_log(self, **kwargs):
        rec.audit.append(kwargs)

    async def fake_enqueue(db, seller_oid, event_type):
        rec.enqueued.append(event_type)
        return 0

    return (
        mock.patch("services.admin_audit_service.AdminAuditService.log", fake_log),
        mock.patch("services.seo_refresh_queue.enqueue_for_seller", fake_enqueue),
    )


def _run_governance(seed_doc, action):
    """Seed a seller, run one governance action against the real service, return
    (result, stored_after, recorders)."""
    rec = _Recorders()
    p_log, p_enq = _patch_side_effects(rec)

    async def go(db):
        sid = await _seed(db, dict(seed_doc))
        svc = _service(db)
        admin = ObjectId()
        with p_log, p_enq:
            result = await action(svc, sid, admin, db)
        return result, await _read(db, sid)

    result, after = _run(_with_db(go))
    return result, after, rec


async def _suspend(svc, sid, admin, db):
    return await svc.suspend_seller(sid, admin, reason="test")


async def _unsuspend(svc, sid, admin, db):
    return await svc.unsuspend_seller(sid, admin, notes="test")


async def _ban(svc, sid, admin, db):
    return await svc.ban_seller(sid, admin, reason="test")


# 1. Suspend an approved seller: both status fields become suspended.
def test_suspend_approved_sets_both_status_fields():
    _, after, rec = _run_governance(_seller(sellerStatus="approved", status="active"), _suspend)
    assert after["sellerStatus"] == "suspended"
    assert after["status"] == "suspended"
    assert after["sellerStatusBeforeSuspension"] == "approved"
    assert rec.audit, "suspension must be audited"


# 2. Unsuspend restores approved exactly.
def test_unsuspend_restores_approved_exactly():
    seed = _seller(sellerStatus="suspended", status="suspended", sellerStatusBeforeSuspension="approved")
    _, after, _ = _run_governance(seed, _unsuspend)
    assert after["sellerStatus"] == "approved"
    assert after["status"] == "active"
    assert "sellerStatusBeforeSuspension" not in after


# 3. Suspend a pending seller and unsuspend restores pending, not active.
def test_pending_seller_suspend_then_unsuspend_restores_pending():
    async def go(db):
        sid = await _seed(db, _seller(sellerStatus="pending", status="active"))
        svc = _service(db)
        admin = ObjectId()
        rec = _Recorders()
        p_log, p_enq = _patch_side_effects(rec)
        with p_log, p_enq:
            await svc.suspend_seller(sid, admin, reason="t")
            mid = await _read(db, sid)
            await svc.unsuspend_seller(sid, admin, notes="t")
        return mid, await _read(db, sid)

    mid, after = _run(_with_db(go))
    assert mid["sellerStatus"] == "suspended"
    assert mid["sellerStatusBeforeSuspension"] == "pending"
    assert after["sellerStatus"] == "pending", "must restore pending, not active"


# 4. Suspend a seller with missing sellerStatus; unsuspend leaves it missing.
def test_missing_sellerstatus_stays_missing_after_round_trip():
    async def go(db):
        sid = await _seed(db, _seller(status="active"))
        svc = _service(db)
        admin = ObjectId()
        rec = _Recorders()
        p_log, p_enq = _patch_side_effects(rec)
        with p_log, p_enq:
            await svc.suspend_seller(sid, admin, reason="t")
            mid = await _read(db, sid)
            await svc.unsuspend_seller(sid, admin, notes="t")
        return mid, await _read(db, sid)

    mid, after = _run(_with_db(go))
    assert mid["sellerStatus"] == "suspended"
    assert "sellerStatusBeforeSuspension" not in mid, "no prior status invented"
    assert "sellerStatus" not in after, "missing sellerStatus must stay missing, not active/approved"
    assert after["status"] == "active"


# 5. Repeated suspension does not overwrite the original saved status.
def test_repeated_suspend_keeps_original_saved_status():
    async def go(db):
        sid = await _seed(db, _seller(sellerStatus="approved", status="active"))
        svc = _service(db)
        admin = ObjectId()
        rec = _Recorders()
        p_log, p_enq = _patch_side_effects(rec)
        with p_log, p_enq:
            await svc.suspend_seller(sid, admin, reason="first")
            await svc.suspend_seller(sid, admin, reason="second")
        return await _read(db, sid)

    after = _run(_with_db(go))
    assert after["sellerStatus"] == "suspended"
    assert after["sellerStatusBeforeSuspension"] == "approved", "saved prior status was overwritten"


# 6. Ban writes both status fields and the seller becomes ineligible.
def test_ban_writes_both_fields_and_seller_is_ineligible():
    _, after, rec = _run_governance(_seller(sellerStatus="approved", status="active"), _ban)
    assert after["sellerStatus"] == "banned"
    assert after["status"] == "banned"
    assert pe.seller_is_publishable(after) is False
    assert rec.enqueued == ["seller_banned"]


def test_repeated_ban_changes_nothing():
    async def go(db):
        sid = await _seed(db, _seller(sellerStatus="banned", status="banned"))
        svc = _service(db)
        admin = ObjectId()
        rec = _Recorders()
        p_log, p_enq = _patch_side_effects(rec)
        with p_log, p_enq:
            result = await svc.ban_seller(sid, admin, reason="again")
        return result, rec

    result, rec = _run(_with_db(go))
    assert result["success"] is False
    assert rec.audit == [] and rec.enqueued == [], "a repeated ban must not audit or enqueue"


# 7. New seller creation initializes pending: verified via the become-seller
#    update document (static check on the route literal, see test below).


# 9. Public consumers: the city eligibility pipeline applies the nine PUBLIC conditions and
#    ignores sellerStatus approval (run against the disposable DB, real results).
def test_city_pipeline_admits_sellers_regardless_of_sellerstatus_approval():
    from services.city_eligibility_service import fetch_eligible_pairs

    async def go(db):
        cat = ObjectId()
        await db.categories.insert_one({"_id": cat, "name": "c", "seoVersion": 1})
        pid = ObjectId()
        await db.products.insert_one({
            "_id": pid, "name": "p", "slug": "p-" + uuid.uuid4().hex[:6], "isActive": True,
            # ``product.slug`` is what the city pipeline groups by; without it the product
            # yields no (slug, city) pair and the test below asserts about nothing.
            "seoValidationStatus": "APPROVED", "categoryId": cat, "seoCategoryVersion": 1,
        })
        missing = _seller(status="active", profile={"city": "Pune"})
        approved = _seller(sellerStatus="approved", profile={"city": "Pune"})
        await db.users.insert_many([missing, approved])
        for sid in (missing["_id"], approved["_id"]):
            await db.sellerListings.insert_one({
                "_id": ObjectId(), "productId": pid, "sellerId": sid,
                "status": "active", "isActive": True,
                "pricingTiers": [{"pricePerUnit": 10}],
            })
        return await fetch_eligible_pairs(db, ["pune"], 100)

    pairs = _run(_with_db(go))
    # BOTH count. This asserted the opposite - "only the approved seller counts" - which
    # contradicted the public policy: sellerStatus approval is authorization to publish and
    # is not one of the nine visibility conditions, so a seller with no sellerStatus at all
    # that meets the nine conditions is publicly eligible. The exclusion this test was
    # written for is still covered by the conditions that DO gate: see
    # test_release_visibility_seo_independence_db.test_half_verified_gst_is_not_publicly_eligible.
    assert len(pairs) == 1
    assert pairs[0]["listings"] == 2, "both sellers' listings are publicly visible"
    assert pairs[0]["suppliersEligible"] is True, "two distinct publicly eligible sellers"
    assert pairs[0]["cityEligible"] is True


# 10. Warn does not grant publication eligibility.
def test_warn_does_not_grant_publication_eligibility():
    async def go(db):
        sid = await _seed(db, _seller(sellerStatus="pending", status="active"))
        svc = _service(db)
        admin = ObjectId()
        rec = _Recorders()
        p_log, p_enq = _patch_side_effects(rec)
        with p_log, p_enq:
            await svc.warn_seller(sid, admin, reason="warned")
        return await _read(db, sid)

    after = _run(_with_db(go))
    assert after["sellerStatus"] == "pending", "warn must not change sellerStatus"
    assert pe.seller_is_publishable(after) is False


# 11. Python and Mongo aggregation eligibility agree.
#
# The Python predicate to compare against is the PUBLIC one: ``publishable_seller_match``
# emits the nine public conditions and says nothing about ``sellerStatus``. Comparing it
# with ``seller_is_publishable`` (authorization) was a false parity claim - it holds only
# while sellerStatus happens to be approved, and the whole point of the lifecycle states
# below is that it is not. Authorization's extra condition is covered by the second test.
@pytest.mark.parametrize("state", ["approved", "active", "pending", "suspended", "banned", None])
def test_python_and_mongo_agree_for_lifecycle_states(state):
    fields = {} if state is None else {"sellerStatus": state}
    doc = _seller(**fields)
    py = pe.seller_is_publicly_visible(dict(doc))

    async def go(db):
        await db.users.insert_one(dict(doc))
        rows = await db.users.aggregate([
            {"$match": {"_id": doc["_id"]}},
            {"$project": {"_id": 0, "seller": "$$ROOT"}},
            {"$match": pe.publishable_seller_match("seller")},
        ]).to_list(None)
        return len(rows) == 1

    assert py is _run(_with_db(go)), state


@pytest.mark.parametrize("state", ["approved", "active", "pending", "suspended", "banned", None])
def test_sellerstatus_approval_is_the_only_authorization_gap(state):
    """Authorization refuses exactly what approval refuses, and visibility never does."""
    fields = {} if state is None else {"sellerStatus": state}
    doc = _seller(**fields)
    public = pe.seller_is_publicly_visible(dict(doc))
    authorized = pe.seller_is_publishable(dict(doc))
    assert public is True, f"{state}: the nine public conditions all hold"
    assert authorized is (pe.seller_status_state(dict(doc)) == "ok"), state


# 8. Seller creation initializes pending (exact literal in the become-seller route).
def test_become_seller_route_initializes_pending():
    src = open(os.path.join(_BACKEND, "server.py"), encoding="utf-8").read()
    assert '"isSeller": True,\n        "sellerStatus": "pending",' in src
    # The fail-open defaults are gone from every publication/listing gate.
    assert 'get("sellerStatus", "active")' not in src
    seller_products = open(os.path.join(_BACKEND, "seller_products.py"), encoding="utf-8").read()
    assert 'get("sellerStatus", "active")' not in seller_products
