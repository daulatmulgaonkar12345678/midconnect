"""The takeover-to-publication window of the SEO claim fence (disposable MongoDB only).

The schedule under test -- the exact interleaving reported against the worker:

  1. worker A owns a job with generation N;
  2. A passes ``claim_is_current()`` inside ``publish_claim_fence()``;
  3. A's lease expires and worker B recovers and claims the SAME job with N+1;
  4. B has bound generation N+1 to the job but has NOT yet published it to the product;
  5. A publishes generation N and attempts its SEO write before B publishes N+1.

What the implementation actually does, established here rather than assumed:

  * The product write is fenced by EQUALITY with the product's ``seoClaimSeq``
    (``seo_refresh_worker._write_filter``). That value is only ADVANCED by
    ``publish_claim_fence`` -- which B runs when it starts processing, not when it
    claims. So between B's claim and B's publish the product still names A, and A's
    equality filter still matches.
  * Nothing else re-checks ownership in that gap: ``owns_lease`` (``_fence()``) is the
    last check before the write and is itself a read that can be stale by the time the
    write executes.

  => A DOES modify the product after B has taken the job over. This is the same
     check-then-write window the module docstring of ``seo_refresh_worker`` calls
     sub-millisecond, and it is bounded by A's own gap, not by B's speed: B's publish is
     what would close it, and B has not published yet.

These tests are deterministic: the takeover is driven from inside the code path under
test, so the schedule is fixed rather than hoped for. They are NOT a live multi-process
race -- no test here claims that.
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

MANUAL_TITLE = "Centrifugal Pump: Industrial Buying Guide for Plant Engineers"
MANUAL_DESCRIPTION = (
    "Choose the right centrifugal pump for your plant: flow rate, head, seal type and "
    "motor sizing explained by our pump specialists."
)
MANUAL_CONTENT = " ".join(
    ["Centrifugal pump selection for industrial plants."] * 60
    + ["FAQ: how do I size a centrifugal pump for my plant?"] * 5
)

SEO_FIELDS = (
    "seoTitle", "seoDescription", "seoContent", "seoVersion",
    "seoAttemptedVersion", "seoValidatedAt", "seoFreshAt",
    "seoSourceUpdatedAt", "seoCategoryVersion", "seoContentVersion",
)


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


async def _ready(db, *, manual=False):
    """One claimable product job whose SEO was never generated."""
    cat = await db.categories.insert_one({"name": "Pumps", "seoVersion": 8})
    pid = ObjectId()
    doc = {
        "_id": pid, "name": "centrifugal pump", "slug": "centrifugal-pump",
        "categoryId": cat.inserted_id, "isActive": True, "isDeleted": False,
        "deletedAt": None, "updatedAt": T, "seoFreshAt": None,
    }
    if manual:
        doc.update({
            "seoManuallyEdited": True,
            "seoTitle": MANUAL_TITLE,
            "seoDescription": MANUAL_DESCRIPTION,
            "seoContent": MANUAL_CONTENT,
        })
    await db.products.insert_one(doc)
    queue = q.SEORefreshQueue(db)
    await queue.enqueue(q.ENTITY_PRODUCT, str(pid), "product_updated")
    return pid, queue


async def _take_over(db, queue, worker_id="worker-B"):
    """Expire A's lease, recover the job, and let B claim it -- a real takeover.

    Returns B's claimed job. B's generation is bound to the job here; B has published
    NOTHING on the product, which is step 4 of the reported schedule.
    """
    past = datetime.now(timezone.utc) - timedelta(seconds=q.LEASE_SECONDS + 60)
    await db[q.COLLECTION_NAME].update_many(
        {"status": q.STATUS_PROCESSING}, {"$set": {"lockedAt": past}}
    )
    assert await queue.recover_abandoned() == 1
    taken = await queue.claim_next(worker_id)
    assert taken is not None, "the takeover worker must be able to claim the job"
    return taken


class _TakeoverInLastCheck:
    """Let the last ownership check answer True, THEN take the job over.

    This is the reported interleaving made deterministic and placed exactly where it
    still matters. The prior checks are not the boundary: a takeover that lands before
    ``publish_claim_fence``'s ``claim_is_current``, or before the ``_fence()`` check
    that runs immediately before each write, is already refused.

    The window that is left is the one between the LAST check answering and the write
    executing -- ``_fence()`` is a read, and the write is a separate statement. So the
    takeover is driven from inside ``owns_lease``, after it has returned "yes":

      step 2  A's last check passes;
      step 3  A's lease expires and B recovers and claims the same job (gen N+1);
      step 4  B has bound N+1 to the job but published nothing on the product;
      step 5  A's equality-filtered write executes -- against a product that still
              names A.

    ``publish_b`` optionally publishes B's fence inside that same gap, which is the
    boundary case where the window closes again.
    """

    def __init__(self, db, queue, job, *, publish_b):
        self.db = db
        self.queue = queue
        self.job = job
        self.publish_b = publish_b
        self.b_job = None

    async def __call__(self) -> bool:
        """Stand-in for the worker's ``owns_lease`` callable."""
        still_ours = await self.queue.owns_claim(self.job)
        if still_ours and self.b_job is None:
            self.b_job = await _take_over(self.db, self.queue)
            if self.publish_b:
                # B reaches its own publish BEFORE A's write lands.
                await w.publish_claim_fence(
                    self.db, self.b_job, queue=q.SEORefreshQueue(self.db),
                )
        return still_ours


# --------------------------------------------------------------------------- window
def test_a_superseded_claim_writes_nothing_before_the_takeover_publishes():
    """INVERTED (2026-12-25). The reported schedule, now refused.

    Steps 1-5 of the reported interleaving, unchanged:

      1. A owns the job with generation N;
      2. A's last ownership check answers True;
      3. A's lease expires; B recovers the job and is issued N+1;
      4. B has bound N+1 to the job but published NOTHING on the product;
      5. A's SEO write executes.

    What changed: product ownership. Formerly a generation was the whole fence, so at
    step 5 the product still carried A's number and A's equality-filtered write matched.
    Ownership is now a TOKEN on the product, taken atomically by B at step 3-4
    (``acquire_product``) -- so at step 5 the product carries B's token, A's write filter
    requires A's token, and it matches nothing. A is refused, and nothing is persisted.

    This test used to assert the opposite (``A's SEO text landed after the takeover``).
    It was written to fail loudly when the window closed; this is that inversion.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        a_job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, a_job)          # steps 1-2: A owns and published

        hook = _TakeoverInLastCheck(db, queue, a_job, publish_b=False)
        raised = None
        try:
            # The real worker always passes owns_lease; it is the last check before
            # the write, and it still cannot see a takeover landing after it answers.
            await w.process_product_job(db, a_job, owns_lease=hook)
        except Exception as exc:                         # noqa: BLE001 - classified below
            raised = exc

        product = await db.products.find_one({"_id": pid})
        return a_job, hook.b_job, raised, product

    a_job, b_job, raised, product = _run(_with_db(scenario))

    a_gen = a_job[q.CLAIM_SEQ_FIELD]
    b_gen = b_job[q.CLAIM_SEQ_FIELD]

    # The takeover really happened, with a strictly higher generation, and B published
    # NOTHING: the product's generation still names A. The protection at step 5 is
    # therefore ownership (the token), not the number.
    assert b_gen > a_gen, "the takeover must receive a higher generation"
    assert b_job["leaseToken"] != a_job["leaseToken"], "B is a different claim"
    assert product[w.CLAIM_SEQ_FIELD] == a_gen, (
        "B has NOT published a generation, so the number on the product is still A's"
    )
    # A's ownership was given back when its claim was recovered, and B has not acquired
    # yet -- so the product names NOBODY. A is refused because it can no longer acquire a
    # product for a job it has lost: the refusal happens at the takeover boundary itself,
    # one step earlier than the write fence. Either way the product is never left naming a
    # claim that may not write it.
    assert product.get(q.PRODUCT_OWNER_TOKEN_FIELD) is None, (
        "a recovered claim's product ownership must be released, and B has not acquired"
    )

    # The former defect, now the guarantee: A wrote nothing at all.
    assert raised is not None, "a superseded claim must be refused, not silently skipped"
    assert isinstance(raised, w.LeaseLostError), type(raised).__name__
    for field in SEO_FIELDS:
        assert product.get(field) is None, (
            f"{field} must not be written after the takeover: A no longer owns the product"
        )


def test_the_window_closes_as_soon_as_the_takeover_publishes():
    """The same race, with B reaching its own publish before A's write.

    B's ``$max`` publish raises the product's generation, so A's equality filter no
    longer matches and A is refused. This is the boundary of the window: the fence
    protects the product from B's publish onward, not from B's claim onward.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        a_job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, a_job)

        hook = _TakeoverInLastCheck(db, queue, a_job, publish_b=True)
        raised = None
        try:
            await w.process_product_job(db, a_job, owns_lease=hook)
        except Exception as exc:                         # noqa: BLE001
            raised = exc

        product = await db.products.find_one({"_id": pid})
        return a_job, hook.b_job, raised, product

    a_job, b_job, raised, product = _run(_with_db(scenario))

    assert b_job[q.CLAIM_SEQ_FIELD] > a_job[q.CLAIM_SEQ_FIELD]
    assert product[w.CLAIM_SEQ_FIELD] == b_job[q.CLAIM_SEQ_FIELD], (
        "B's published generation must be the one the product carries"
    )
    assert product.get("seoTitle") is None, "A must not write once B's fence is published"
    assert product.get("seoFreshAt") is None
    assert raised is not None, "A must be refused, not silently skipped"
    assert isinstance(raised, w.LeaseLostError), type(raised).__name__


def test_the_race_never_lowers_the_fence_or_freezes_the_product():
    """Whatever the window does, the product's fence is monotonic and stays usable.

    After the race: the fence was not lowered, B can still publish its own generation
    and persist real SEO, and a later claim receives an even higher generation.
    """
    async def scenario(db):
        pid, queue = await _ready(db)
        a_job = await queue.claim_next("worker-A")
        fence_a = await w.publish_claim_fence(db, a_job)

        hook = _TakeoverInLastCheck(db, queue, a_job, publish_b=False)
        try:
            await w.process_product_job(db, a_job, owns_lease=hook)
        except Exception:                                # noqa: BLE001
            pass

        after_race = await db.products.find_one({"_id": pid})
        b_job = hook.b_job

        # Give B something to regenerate. A's late write left the SEO looking fresh,
        # so without a source change B would correctly find nothing to do -- that is
        # not a freeze, it is a no-op. Changing the source is what proves the product
        # is still refreshable after the race.
        await db.products.update_one(
            {"_id": pid}, {"$set": {"name": "rotary lobe pump", "updatedAt": T}}
        )

        # B now proceeds normally: publish, then its own write.
        fence_b = await w.publish_claim_fence(db, b_job)
        summary = await w.process_product_job(db, b_job)
        after_b = await db.products.find_one({"_id": pid})

        # A later claim must be able to go even higher.
        await db[q.COLLECTION_NAME].update_many(
            {"_id": b_job["_id"]}, {"$set": {"status": q.STATUS_COMPLETED}}
        )
        await queue.enqueue(q.ENTITY_PRODUCT, str(pid), "product_updated")
        c_job = await queue.claim_next("worker-C")

        return fence_a, fence_b, after_race, summary, after_b, c_job

    fence_a, fence_b, after_race, summary, after_b, c_job = _run(_with_db(scenario))

    assert after_race[w.CLAIM_SEQ_FIELD] >= fence_a, "the fence must never be lowered"
    assert fence_b > fence_a, "B's publish must advance the fence"
    assert after_b[w.CLAIM_SEQ_FIELD] == fence_b
    assert summary["regenerated"] is True, "B must still be able to persist SEO"
    assert after_b.get("seoTitle"), "B's SEO text must be stored"
    assert after_b.get("seoTitle") != after_race.get("seoTitle"), (
        "B must overwrite the text the superseded claim left behind"
    )
    assert c_job is not None, "the product must still be claimable afterwards"
    assert c_job[q.CLAIM_SEQ_FIELD] > fence_b, "a later claim must outrank B"


def test_manual_seo_protection_still_holds_inside_the_window():
    """The race must not become a way to overwrite seller-written SEO.

    Manual protection (``seoManuallyEdited``) and the source guard are separate from
    the fence and still apply: a manually edited product keeps its text even when the
    superseded claim is allowed to write.
    """
    async def scenario(db):
        pid, queue = await _ready(db, manual=True)
        a_job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, a_job)

        try:
            await w.process_product_job(
                db, a_job, owns_lease=_TakeoverInLastCheck(db, queue, a_job, publish_b=False)
            )
        except Exception:                                # noqa: BLE001
            pass

        return await db.products.find_one({"_id": pid})

    product = _run(_with_db(scenario))
    assert product.get("seoTitle") == MANUAL_TITLE, "manual SEO must never be overwritten"
    assert product.get("seoDescription") == MANUAL_DESCRIPTION
    assert product.get("seoContent") == MANUAL_CONTENT
    assert product.get("seoManuallyEdited") is True


def test_a_source_change_still_blocks_a_stale_write_inside_the_window():
    """The source guard is independent of the fence and must keep working."""
    async def scenario(db):
        pid, queue = await _ready(db)
        a_job = await queue.claim_next("worker-A")
        await w.publish_claim_fence(db, a_job)

        # The product's source changes mid-run: the SEO A generated is stale. The
        # change is applied from inside the last ownership check, so it lands in the
        # same window as the takeover.
        async def owns_lease() -> bool:
            still = await queue.owns_claim(a_job)
            if still:
                await db.products.update_one(
                    {"_id": pid}, {"$set": {"name": "rotary lobe pump"}}
                )
            return still
        raised = None
        try:
            await w.process_product_job(db, a_job, owns_lease=owns_lease)
        except Exception as exc:                         # noqa: BLE001
            raised = exc

        product = await db.products.find_one({"_id": pid})
        return raised, product

    raised, product = _run(_with_db(scenario))
    assert product.get("seoTitle") is None, "stale SEO must not be written"
    assert isinstance(raised, w.StaleSourceError), type(raised).__name__
