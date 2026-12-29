"""Legacy / non-numeric ``seoClaimSeq`` repair, measured against real MongoDB.

Two claims are checked here, and neither is taken from a code comment:

  1. ``$max`` with a NUMERIC candidate does NOT replace a stored STRING. Measured on
     MongoDB 7.0: BSON type order puts String above every Number, so the string is the
     "greater" value and ``$max`` leaves it alone -- not because it is unparseable, but
     because the comparison is by TYPE first. A numeric-looking string ('9000') is
     skipped too.

  2. The repair in ``publish_claim_fence`` is a SEPARATE update filtered on
     ``{seoClaimSeq: {$not: {$type: "number"}}}``. Because ``$not`` also matches an
     ABSENT field, a product with no fence at all matches this filter -- not only
     legacy strings.

Consequence of (2), which the comments do not state: the repair has NO ownership check
of its own. It runs after ``$max`` for the claim that passed ``claim_is_current``, but
it is a second round trip, so a takeover landing between the two statements lets a
superseded claim set the product's fence to its own generation. That is recorded by a
characterisation test below; it is NOT a reason to weaken any other guard.

Nothing here touches seller visibility or publication eligibility: ``seoClaimSeq`` is
an SEO worker field and is not read by the publication policy.
"""

import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from phase1_db_guard import validate_test_target  # noqa: E402
from services import seo_refresh_queue as q  # noqa: E402
from services import seo_refresh_worker as w  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

if URL and DB_NAME:
    validate_test_target(URL, DB_NAME)

T = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
F = w.CLAIM_SEQ_FIELD


def _run(coro):
    return asyncio.run(coro)


async def _with_db(fn):
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso)
    client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000, tz_aware=True)
    db = client[iso]
    try:
        await q.verify_indexes(db, force=True)
        return await fn(db)
    finally:
        q.reset_queue_availability(db)
        try:
            await client.drop_database(iso)
        finally:
            client.close()


async def _ready(db):
    cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
    pid = ObjectId()
    await db.products.insert_one({
        "_id": pid, "name": "centrifugal pump", "slug": "centrifugal-pump",
        "categoryId": cat.inserted_id, "isActive": True, "isDeleted": False,
        "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
    })
    queue = q.SEORefreshQueue(db)
    await queue.enqueue(q.ENTITY_PRODUCT, str(pid), "product_updated")
    return pid, queue


# =====================================================================
# 1. What ``$max`` actually does with a numeric candidate
# =====================================================================
@pytest.mark.parametrize(
    "stored, label",
    [
        ("not-a-generation", "legacy junk string"),
        ("9000", "numeric-LOOKING string"),
        ("", "empty string"),
        (" 42 ", "padded numeric string"),
        (True, "boolean"),
        ([1, 2], "array"),
        ({"v": 1}, "embedded document"),
    ],
)
def test_a_dollar_max_never_replaces_a_non_numeric_stored_fence(stored, label):
    """Measured, not assumed: $max compares by BSON type first, so String beats Number."""
    async def scenario(db):
        pid = ObjectId()
        await db.products.insert_one({"_id": pid, F: stored})
        await db.products.update_one({"_id": pid}, {"$max": {F: 7}})
        return (await db.products.find_one({"_id": pid})).get(F)

    got = _run(_with_db(scenario))
    assert got == stored, (
        f"{label}: $max unexpectedly changed a non-numeric value to {got!r}; "
        "the premise of the repair path would be wrong"
    )


def test_a_dollar_max_does_raise_a_missing_field_and_a_lower_number():
    """The other half of the measured behaviour, so the test above is not vacuous."""
    async def scenario(db):
        missing = ObjectId()
        lower = ObjectId()
        higher = ObjectId()
        await db.products.insert_one({"_id": missing})
        await db.products.insert_one({"_id": lower, F: 5})
        await db.products.insert_one({"_id": higher, F: 99})
        for _id in (missing, lower, higher):
            await db.products.update_one({"_id": _id}, {"$max": {F: 7}})
        docs = {d["_id"]: d.get(F) async for d in db.products.find({})}
        return docs[missing], docs[lower], docs[higher]

    missing, lower, higher = _run(_with_db(scenario))
    assert missing == 7, "$max must set an absent field"
    assert lower == 7, "$max must raise a lower number"
    assert higher == 99, "$max must never lower a higher number"


# =====================================================================
# 2. The repair path itself
# =====================================================================
@pytest.mark.parametrize(
    "stored, label",
    [
        ("not-a-generation", "legacy junk string"),
        ("9000", "numeric-looking string"),
        ("", "empty string"),
        (True, "boolean"),
    ],
)
def test_a_legacy_string_fence_is_repaired_and_the_product_stays_refreshable(stored, label):
    """A stored string would block the equality fence forever; the publish repairs it.

    Without the repair the product could never be written again: ``$max`` skips the
    string, so the product keeps a value no issued generation can equal.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one({"_id": pid}, {"$set": {F: stored}})
        await db[q.COUNTER_COLLECTION].drop()

        floor = await queue._highest_published_fence()
        job = await queue.claim_next("worker-A")
        published = await w.publish_claim_fence(db, job)
        after_publish = await db.products.find_one({"_id": pid})
        summary = await w.process_product_job(db, job)
        product = await db.products.find_one({"_id": pid})
        return floor, job, published, after_publish, summary, product

    floor, job, published, after_publish, summary, product = _run(_with_db(scenario))
    generation = job[q.CLAIM_SEQ_FIELD]

    assert floor == 0, f"{label}: a non-numeric value imposes no numeric floor"
    assert published == generation, "the publish reports its own generation"
    assert after_publish[F] == generation, (
        f"{label}: the non-numeric fence must be replaced by the live generation"
    )
    assert isinstance(after_publish[F], int), "the repaired value must be a real number"
    assert summary["regenerated"] is True, "the product must be refreshable afterwards"
    assert product.get("seoTitle"), "SEO must actually be stored"
    # The repaired fence now matches this claim, which is what let the write through.
    assert product[F] == generation


def test_the_repair_never_replaces_a_concurrent_numeric_publish():
    """The repair is filtered on "still not a number", so a numeric value is left alone.

    Simulates the interleaving the comment claims is safe: while the claim is between
    its ``$max`` and its repair, another writer publishes a HIGHER numeric generation.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one({"_id": pid}, {"$set": {F: "legacy-string"}})
        job = await queue.claim_next("worker-A")
        claim_gen = job[q.CLAIM_SEQ_FIELD]

        # A's $max is skipped by the string. A concurrent claim then completes its own
        # publish: its repair replaces the string with a HIGHER generation.
        await db.products.update_one({"_id": pid}, {"$max": {F: claim_gen}})
        assert (await db.products.find_one({"_id": pid}))[F] == "legacy-string", (
            "$max must not touch the string -- the premise of this test"
        )
        concurrent = claim_gen + 500
        await db.products.update_one({"_id": pid}, {"$set": {F: concurrent}})

        # Now A's repair executes.
        result = await db.products.update_one(
            {"_id": pid, F: {"$not": {"$type": "number"}}},
            {"$set": {F: claim_gen}},
        )
        product = await db.products.find_one({"_id": pid})
        return claim_gen, concurrent, result.matched_count, product[F]

    claim_gen, concurrent, matched, stored = _run(_with_db(scenario))
    assert matched == 0, "the repair must not match once the value is numeric"
    assert stored == concurrent, "a concurrent numeric publish must survive unchanged"


def test_the_repair_filter_also_matches_a_missing_fence():
    """MEASURED BEHAVIOUR of ``$not``/``$type``: an ABSENT field matches "not a number".

    So the repair statement is not limited to legacy strings; a product with no fence
    at all matches it. This is recorded because the code comments describe the repair
    as legacy-string handling only.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        job = await queue.claim_next("worker-A")
        claim_gen = job[q.CLAIM_SEQ_FIELD]

        # Reproduce the repair statement's filter on a product that has no fence.
        before = await db.products.find_one({"_id": pid})
        assert F not in before, "the seed must have no fence"

        matched = await db.products.count_documents(
            {"_id": pid, F: {"$not": {"$type": "number"}}}
        )
        # And a plain $max already set it, which is why the repair normally matches 0.
        await db.products.update_one({"_id": pid}, {"$max": {F: claim_gen}})
        after_max = await db.products.count_documents(
            {"_id": pid, F: {"$not": {"$type": "number"}}}
        )
        return matched, after_max, claim_gen

    matched, after_max, claim_gen = _run(_with_db(scenario))
    assert matched == 1, (
        "an absent fence matches {$not: {$type: 'number'}} -- measured, not assumed"
    )
    assert after_max == 0, "once $max has written the number, the repair no longer matches"


def test_a_legacy_string_fence_does_not_freeze_the_queue():
    """The floor read tolerates a string fence, so it cannot block every claim."""
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one({"_id": pid}, {"$set": {F: "legacy-string"}})
        floor_published = await queue._highest_published_fence()
        # A claim must still be issued: the string must not be read as a huge floor.
        job = await queue.claim_next("worker-A")
        return floor_published, job

    floor_published, job = _run(_with_db(scenario))
    assert floor_published == 0
    assert job is not None, "a legacy string fence must not stop claiming"
    assert _is_positive_int(job[q.CLAIM_SEQ_FIELD])


def _is_positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


@pytest.mark.parametrize(
    "stored, label",
    [
        ("9000", "numeric-looking string"),
        ("0", "zero string"),
        ("-5", "negative string"),
        ("1e400", "overflowing numeric string"),
    ],
)
def test_a_numeric_looking_string_never_raises_the_floor(stored, label):
    """A string has no numeric order for the floor read; it must not be misread as one."""
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one({"_id": pid}, {"$set": {F: stored}})
        return await queue._highest_published_fence()

    floor = _run(_with_db(scenario))
    assert floor == 0, f"{label}: a string fence must impose no floor, got {floor!r}"


# =====================================================================
# 3. The acquisition boundary cannot be outrun by a superseded claim
# =====================================================================
def test_a_takeover_during_acquisition_cannot_install_the_superseded_generation():
    """INVERTED (2026-12-25): the two-statement repair gap is closed by ownership.

    What this used to characterise: ``publish_claim_fence`` checked ownership and then
    performed TWO product updates (a ``$max`` and a separate repair of a non-numeric
    value). Ownership was not re-checked between them and the repair carried no ownership
    condition, so a takeover landing in that gap let the SUPERSEDED claim install its own,
    lower generation on the product.

    What happens now: publishing a generation is no longer a separate act. A claim takes
    ownership in ONE ``find_one_and_update`` that writes the token, the deadline AND the
    generation together, so there is no second statement to land in a gap -- and the
    generation is only ever written by the claim whose token the update also installs.
    The takeover below therefore cannot be outrun by the older claim: once B owns the
    product, A's publish is a no-op and the product is left naming B.

    ``publish_claim_fence`` is now a retired delegating entry point: it calls
    ``acquire_product_ownership`` and reports the generation from that, so there is no
    longer any code path that writes a bare generation. The takeover below is driven from
    inside the ownership check, which is the last instant before the single atomic product
    write -- the exact boundary the old two-statement design left open.

    The real worker entry points are used unmodified; only the instant of the takeover
    is controlled.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        await db.products.update_one({"_id": pid}, {"$set": {F: "legacy-string"}})
        job = await queue.claim_next("worker-A")
        a_gen = job[q.CLAIM_SEQ_FIELD]

        state = {}

        async def _take_over_inline():
            past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
            await db[q.COLLECTION_NAME].update_many(
                {"status": q.STATUS_PROCESSING}, {"$set": {"lockedAt": past}}
            )
            await db.products.update_many(
                {}, {"$set": {q.PRODUCT_OWNER_DEADLINE_FIELD: past}}
            )
            assert await queue.recover_abandoned() == 1
            state["b_job"] = await queue.claim_next("worker-B")
            assert state["b_job"] is not None

        # A's ACQUISITION is the one product write now. The takeover is driven from inside
        # it, which is the exact instant the old design left a gap: A's statement had
        # landed, B owned the job, and the repair used to be a SECOND unprotected write.
        # A takeover driven from inside the OWNERSHIP CHECK: ``claim_is_current`` answers
        # "yes" for A, and the takeover lands immediately after -- the last instant before
        # A's single atomic product write. (This is the exact boundary the old design left
        # open; the assertion below is that it is now refused.)
        q_proxy = q.SEORefreshQueue(db)

        async def claim_is_current_then_take_over(job_):
            answer = await q.SEORefreshQueue.claim_is_current(q_proxy, job_)
            if answer and not state.get("taken"):
                state["taken"] = True
                await _take_over_inline()
            return answer

        q_proxy.claim_is_current = claim_is_current_then_take_over
        a_acquired = await w.acquire_product_ownership(db, job, queue=q_proxy)
        after_a = await db.products.find_one({"_id": pid})

        # A now tries to generate and persist, as a worker does after acquiring.
        a_raised = None
        try:
            await w.process_product_job(db, job)
        except w.LeaseLostError as exc:
            a_raised = exc
        after_a_run = await db.products.find_one({"_id": pid})

        # B proceeds normally and acquires the product itself.
        b_job = state["b_job"]
        b_acquired = await w.acquire_product_ownership(db, b_job, queue=q.SEORefreshQueue(db))
        after_b = await db.products.find_one({"_id": pid})

        return (a_gen, b_job[q.CLAIM_SEQ_FIELD], a_acquired,
                after_a, a_raised, after_a_run, b_acquired, after_b, b_job)

    (a_gen, b_gen, a_acquired,
     after_a, a_raised, after_a_run, b_acquired, after_b, b_job) = _run(_with_db(scenario))

    assert a_acquired is False, (
        "A must NOT report ownership: the job was taken over while its product write was "
        "in flight, and acquisition now verifies the job again afterwards"
    )
    assert b_gen > a_gen, "the takeover must hold a strictly higher generation"

    # The legacy string really was repaired by A's single atomic write, which also
    # installed A's generation -- and then gave the product straight back when the job
    # turned out to be gone. So the product carries A's generation but names NOBODY as its
    # owner, and A can no longer write it.
    assert isinstance(after_a[F], int), f"the legacy string must be repaired, got {after_a[F]!r}"
    assert after_a[F] == a_gen, after_a[F]
    assert after_a.get(q.PRODUCT_OWNER_TOKEN_FIELD) is None, (
        "a claim that lost the job during acquisition must release the product"
    )

    # After the takeover A is refused and installs nothing -- the old inversion is gone.
    assert a_raised is not None, "the superseded claim must be refused"
    assert isinstance(a_raised, w.LeaseLostError)
    assert after_a_run[F] == a_gen, (
        "the superseded claim must not move the fence after the takeover"
    )
    for field in ("seoTitle", "seoDescription", "seoContent", "seoFreshAt"):
        assert after_a_run.get(field) is None, f"{field} must not be written by A"

    # B's acquisition wins and the product names B, at B's own generation.
    assert b_acquired is True, "the takeover worker must acquire the product"
    assert after_b.get(q.PRODUCT_OWNER_TOKEN_FIELD) == b_job["leaseToken"]
    assert after_b[F] == b_gen, f"the fence must be B's generation, got {after_b[F]!r}"
    assert after_b[F] > a_gen, "the stored fence is never the superseded claim's value"
