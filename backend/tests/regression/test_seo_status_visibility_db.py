"""
SEO status visibility (Phase 2) — DB-backed regression tests.

Disposable MongoDB only: PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME, guarded by
validate_test_target. Skips when unset.

Each scenario seeds a real product, listing, seller and (optionally) queue job,
calls the REAL route through TestClient, and checks the response against the
persisted documents. The seller route and the admin route share one projection.
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))
from phase1_db_guard import validate_test_target  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


def _load_app(mongo_url, db_name):
    os.environ["MONGO_URL"] = mongo_url
    os.environ["DB_NAME"] = db_name
    os.environ.setdefault("ENVIRONMENT", "test")
    for name in [m for m in sys.modules if m == "server" or m.startswith("server.")]:
        del sys.modules[name]
    import server  # noqa: WPS433
    return server


@pytest.fixture(scope="module")
def app_module():
    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    saved = {k: os.environ.get(k) for k in ("MONGO_URL", "DB_NAME", "ENVIRONMENT")}
    try:
        yield _load_app(URL, iso_name)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        from pymongo import MongoClient
        client = MongoClient(URL, serverSelectionTimeoutMS=5000)
        try:
            client.drop_database(iso_name)
        finally:
            client.close()


@pytest.fixture(scope="module")
def client(app_module):
    with TestClient(app_module.app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture(scope="module")
def mongo(app_module):
    return app_module.db


def run(client, coro):
    """Run a Motor coroutine on the app's loop (the client is bound to it)."""
    return client.portal.call(lambda: coro)


# --------------------------------------------------------------- seeding

class Fixture:
    """One seller, one category, one product and one listing, all persisted."""

    def __init__(self, mongo, app_module):
        self.mongo = mongo
        self.app = app_module
        self.tag = "p2-" + uuid.uuid4().hex[:8]
        self.seller_id = ObjectId()
        self.other_seller_id = ObjectId()
        self.category_id = ObjectId()
        self.product_id = ObjectId()
        self.listing_id = ObjectId()
        self.other_listing_id = ObjectId()
        self.fresh_at = datetime.now(timezone.utc)

    async def _seed(self, *, validation, gst_verified=True, seller_status="approved",
                    category_version=1, product_overrides=None, job=None, source_fp=None):
        db = self.mongo
        await db.categories.insert_one({"_id": self.category_id, "tag": self.tag,
                                        "name": "P2 Category", "seoVersion": 1})
        product = {"_id": self.product_id, "tag": self.tag, "name": "P2 Widget",
                   "slug": f"{self.tag}-widget", "isActive": True,
                   "categoryId": self.category_id,
                   "seoValidationStatus": validation,
                   "seoValidationErrors": ["title too short"] if validation == "REJECTED" else [],
                   "seoFreshAt": self.fresh_at if validation is not None else None,
                   "seoCategoryVersion": category_version,
                   "seoSourceFingerprint": source_fp}
        product.update(product_overrides or {})
        await db.products.insert_one(product)
        await db.users.insert_many([
            {"_id": self.seller_id, "tag": self.tag, "roles": ["seller"],
             "accountStatus": "active", "isActive": True, "sellerStatus": seller_status,
             "gst": {"verified": gst_verified, "number": "27AAAAA0000A1Z5"}, "canLogin": True, "deletedAt": None, "profileComplete": True, "isEmailVerified": True, "status": "active"},
            {"_id": self.other_seller_id, "tag": self.tag, "roles": ["seller"],
             "accountStatus": "active", "isActive": True, "sellerStatus": "approved",
             "gst": {"verified": True, "number": "27AAAAA0000A1Z5"}, "canLogin": True, "deletedAt": None, "profileComplete": True, "isEmailVerified": True, "status": "active"},
        ])
        await db.sellerListings.insert_many([
            {"_id": self.listing_id, "tag": self.tag, "sellerId": self.seller_id,
             "productId": self.product_id, "categoryId": self.category_id,
             "status": "active", "isActive": True},
            {"_id": self.other_listing_id, "tag": self.tag, "sellerId": self.other_seller_id,
             "productId": self.product_id, "categoryId": self.category_id,
             "status": "active", "isActive": True},
        ])
        if job is not None:
            now = datetime.now(timezone.utc)
            await db.seo_refresh_jobs.insert_one({
                "dedupeKey": f"product:{self.product_id}", "entityType": "product",
                "entityId": str(self.product_id), "status": job["status"],
                "attempts": job.get("attempts", 1), "maxAttempts": 5,
                "lastError": job.get("lastError"), "sourceVersion": 1,
                "createdAt": now, "updatedAt": now, "nextAttemptAt": now,
                "completedAt": job.get("completedAt"),
            })

    async def _cleanup(self):
        db = self.mongo
        await db.categories.delete_many({"tag": self.tag})
        await db.products.delete_many({"tag": self.tag})
        await db.users.delete_many({"tag": self.tag})
        await db.sellerListings.delete_many({"tag": self.tag})
        await db.seo_refresh_jobs.delete_many({"dedupeKey": f"product:{self.product_id}"})


@pytest.fixture
def seeded(mongo, app_module, client):
    """Yields a factory; cleans up everything it seeded afterwards."""
    made = []

    def make(**kwargs):
        fx = Fixture(mongo, app_module)
        run(client, fx._seed(**kwargs))
        made.append(fx)
        return fx

    yield make
    for fx in made:
        run(client, fx._cleanup())


# ----------------------------------------------- auth + call helpers

def _as_user(client, app_module, user_id):
    """Override the seller/admin auth dependencies to act as a given stored user."""
    user_doc = run(client, app_module.db.users.find_one({"_id": user_id}))
    return user_doc


def _fastapi(app_module):
    """Unwrap the ASGI middleware stack to the FastAPI instance that owns routes."""
    from fastapi import FastAPI
    inner = app_module.app
    for _ in range(10):
        if isinstance(inner, FastAPI):
            return inner
        inner = getattr(inner, "app", None) or getattr(inner, "other_asgi_app", None)
    raise RuntimeError("FastAPI instance not found behind server.app")


def _seller_get(client, app_module, fx, listing_id, as_seller_id):
    """GET the seller SEO status route as the given seller (dependencies overridden).

    The route depends on ``require_seller_account``; ``require_verified_seller`` is
    overridden too so the real Firebase path is never reached in this environment.
    """
    seller = _as_user(client, app_module, as_seller_id)
    overrides = {}

    async def _override():
        return seller

    for name in ("require_seller_account", "require_verified_seller"):
        dep = getattr(app_module, name, None)
        if dep is not None:
            overrides[dep] = _override
    app_module_fastapi = _fastapi(app_module)
    app_module_fastapi.dependency_overrides.update(overrides)
    try:
        return client.get(f"/api/seller/listings/{listing_id}/seo-status")
    finally:
        for dep in overrides:
            app_module_fastapi.dependency_overrides.pop(dep, None)


def _admin_get(client, app_module, product_id):
    dep = app_module.require_admin

    async def _override():
        return {"_id": ObjectId(), "isAdmin": True, "roles": ["admin"]}

    _fastapi(app_module).dependency_overrides[dep] = _override
    try:
        return client.get(f"/api/admin/seo/products/{product_id}/status")
    finally:
        _fastapi(app_module).dependency_overrides.pop(dep, None)


def _persisted_seo(client, app_module, product_id):
    return run(client, app_module.db.products.find_one({"_id": product_id}))


# ----------------------------------------------------------------- tests

def test_1_new_product_without_seo_status_is_pending_not_approved(client, app_module, seeded):
    fx = seeded(validation=None)
    r = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id)
    assert r.status_code == 200, r.text
    body = r.json()
    stored = _persisted_seo(client, app_module, fx.product_id)
    assert stored.get("seoValidationStatus") is None
    assert body["seoState"] == "PENDING"
    assert body["seoState"] != "APPROVED"
    # The SEO state is reported, never enforced: a pending product is still eligible.
    assert body["publication"]["eligible"] is True


def test_2_pending_seo_with_open_job_reports_pending(client, app_module, seeded):
    fx = seeded(validation=None, job={"status": "PENDING"})
    body = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id).json()
    assert body["seoState"] == "PENDING"
    assert body["publication"]["eligible"] is True
    assert not any(b["area"] == "SEO" for b in body["publication"]["blockers"]), (
        "SEO state must not appear as a publication blocker"
    )


def test_3_product_being_processed_reports_processing(client, app_module, seeded):
    fx = seeded(validation="APPROVED", job={"status": "PROCESSING"})
    body = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id).json()
    assert body["seoState"] == "PROCESSING"


def test_4_approved_seo_matches_persisted_status(client, app_module, seeded):
    fx = seeded(validation="APPROVED")
    body = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id).json()
    assert body["seoState"] == "APPROVED"
    assert body["seoValidationStatus"] == _persisted_seo(client, app_module, fx.product_id)["seoValidationStatus"]
    # Approval alone is not publication: the listing and seller pass, so eligible.
    assert body["publication"]["eligible"] is True


def test_5_rejected_seo_exposes_safe_validation_errors(client, app_module, seeded):
    fx = seeded(validation="REJECTED")
    body = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id).json()
    stored = _persisted_seo(client, app_module, fx.product_id)
    assert body["seoState"] == "REJECTED"
    assert body["seoValidationErrors"] == stored["seoValidationErrors"]
    # Reported, not enforced.
    assert body["publication"]["eligible"] is True


def test_6_failed_generation_reports_failed_with_a_seller_safe_message(
        client, app_module, seeded):
    """Reviewed: the seller must be told a failure happened WITHOUT the raw error.

    This test previously asserted ``lastFailureMessage == "ValueError: bad input"``,
    which pinned the leak the review asked to close: the raw text is
    ``"<ExceptionType>: <message>"``, names an internal component, and is not
    something a seller can act on. The seller now gets plain language and the admin
    view keeps the exact text (see test_14).
    """
    fx = seeded(validation="PENDING",
                job={"status": "FAILED", "attempts": 5, "lastError": "ValueError: bad input"})
    body = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id).json()
    assert body["seoState"] == "FAILED"
    assert body["needsRegeneration"] is True
    assert body["lastFailureMessage"], "a failure must always be explained"
    assert "ValueError" not in body["lastFailureMessage"]
    assert "bad input" not in body["lastFailureMessage"]
    # Seller view must not leak attempt counts or lease owners.
    assert "attempts" not in body and "lockedBy" not in body


def test_7_stale_seo_after_product_update_reports_stale(client, app_module, seeded):
    fx = seeded(validation="APPROVED", source_fp="0" * 64)
    body = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id).json()
    # The stored fingerprint no longer matches the current source, so SEO is stale.
    assert body["seoState"] == "STALE"
    assert body["needsRegeneration"] is True


def test_8_unverified_gst_blocks_publication_despite_approved_seo(client, app_module, seeded):
    fx = seeded(validation="APPROVED", gst_verified=False)
    body = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id).json()
    assert body["seoValidationStatus"] == "APPROVED"
    assert body["publication"]["eligible"] is False
    assert any(b["area"] == "GST" for b in body["publication"]["blockers"])


def test_9_category_version_mismatch_does_not_block_publication(client, app_module, seeded):
    """The category SEO version is reported, not enforced: the listing stays eligible."""
    fx = seeded(validation="APPROVED", category_version=0)  # stamped 0, category is 1
    body = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id).json()
    assert body["publication"]["eligible"] is True
    assert not any(b["area"] == "CATEGORY" for b in body["publication"]["blockers"])


def test_10_unauthorized_seller_cannot_read_another_sellers_status(client, app_module, seeded):
    fx = seeded(validation="APPROVED")
    # Seller B asks for seller A's listing: same 404 as a missing listing.
    r = _seller_get(client, app_module, fx, fx.listing_id, fx.other_seller_id)
    assert r.status_code == 404
    assert "seoState" not in r.text


def test_11_admin_sees_product_level_operational_detail(client, app_module, seeded):
    fx = seeded(validation="REJECTED", job={"status": "RETRY", "attempts": 2,
                                           "lastError": "TimeoutError: slow"})
    r = _admin_get(client, app_module, fx.product_id)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["seoState"] == "REJECTED"
    assert body["queue"]["status"] == "RETRY"
    assert body["queue"]["attempts"] == 2
    assert body["queue"]["lastError"] == "TimeoutError: slow"
    assert body["seoValidationErrors"] == ["title too short"]
    assert body["categoryVersion"]["stamped"] == 1
    assert body["categoryVersion"]["current"] == 1
    assert body["categoryVersion"]["mismatch"] is False


def test_13_quality_rejected_completed_job_is_reported_to_the_seller(client, app_module, seeded):
    """A COMPLETED job with failureClass=quality_rejected still explains itself.

    This is the gap the review named: the job status is COMPLETED, so the projection
    reports REJECTED and the old FAILED-only guard returned no failure class at all.
    The route must now report the class and a seller-safe message, and must not leak
    the job's attempts, lease owner or raw error text.
    """
    fx = seeded(
        validation="REJECTED",
        job={"status": "COMPLETED", "attempts": 1,
             "lastError": None, "completedAt": datetime.now(timezone.utc)},
        product_overrides=None,
    )
    run(client, app_module.db.seo_refresh_jobs.update_one(
        {"dedupeKey": f"product:{fx.product_id}"},
        {"$set": {"failureClass": "quality_rejected", "outcome": "QUALITY_REJECTED"}},
    ))

    body = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id).json()

    assert body["seoState"] == "REJECTED"
    assert body["lastFailureClass"] == "quality_rejected"
    assert body["lastFailureMessage"], "a rejection must carry an explanation"
    assert "attempts" not in body and "lockedBy" not in body
    # Reported, not enforced.
    assert body["publication"]["eligible"] is True


def test_14_seller_failure_message_is_not_the_raw_error_text(client, app_module, seeded):
    """The seller gets plain language; the admin keeps the raw error."""
    fx = seeded(validation="PENDING",
                job={"status": "FAILED", "attempts": 5,
                     "lastError": "LeaseLostError: claim lost its lease"})
    run(client, app_module.db.seo_refresh_jobs.update_one(
        {"dedupeKey": f"product:{fx.product_id}"},
        {"$set": {"failureClass": "transient"}},
    ))

    seller = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id).json()
    admin = _admin_get(client, app_module, fx.product_id).json()

    assert seller["seoState"] == "FAILED"
    assert seller["lastFailureClass"] == "transient"
    assert "LeaseLostError" not in seller["lastFailureMessage"]
    assert "LeaseLostError" not in repr(seller)
    assert admin["queue"]["failureClass"] == "transient"
    assert "LeaseLostError" in admin["queue"]["lastError"], (
        "the raw error must still be available to an administrator"
    )


def test_15_verified_seller_visibility_does_not_depend_on_seo_state(client, app_module, seeded):
    """SEO failure never hides a verified seller's product (independence)."""
    from services import publication_eligibility as policy

    observed = []
    for validation, job in (
        ("APPROVED", None),
        ("REJECTED", {"status": "COMPLETED", "attempts": 1}),
        ("PENDING", {"status": "FAILED", "attempts": 5,
                     "lastError": "ValueError: bad input"}),
        (None, None),
    ):
        fx = seeded(validation=validation, job=job)
        body = _seller_get(client, app_module, fx, fx.listing_id, fx.seller_id).json()
        observed.append((validation, body["seoState"], body["publication"]["eligible"]))

    for validation, state, eligible in observed:
        assert eligible is True, (
            "SEO state %s (%s) must not hide a verified seller's product"
            % (validation, state)
        )
    # The single policy still decides, and SEO is not one of its gates.
    assert policy.SEO_APPROVED  # the gate exists for content, not for visibility


def test_12_queue_job_missing_is_reported_not_invented(client, app_module, seeded):
    fx = seeded(validation="APPROVED")  # no job seeded
    r = _admin_get(client, app_module, fx.product_id)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["queue"] is None
    assert body["queueJobMissing"] is True
    # Approved content with no queue job is still APPROVED on the stored truth.
    assert body["seoState"] == "APPROVED"
