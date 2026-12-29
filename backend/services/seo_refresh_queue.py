"""
SEO REFRESH QUEUE (durable, MongoDB-backed)
===========================================

Persists SEO refresh work so that it survives restarts, is claimed atomically
by at most one worker at a time, retries with bounded exponential backoff and
recovers abandoned claims.

Collection: ``seo_refresh_jobs``

Lifecycle (status values are the uppercase strings below):

    PENDING ──claim──▶ PROCESSING ──ok──────────▶ COMPLETED
       ▲                   │
       │                   ├─retryable, attempts left──▶ RETRY ──(next_attempt_at)──▶ claim
       │                   └─retryable/fatal, no attempts left──▶ FAILED
       └── lease expired (locked_at older than LEASE) ── recovered to RETRY

Deduplication
-------------
``dedupeKey`` = "<entityType>:<entityId>". A partial unique index covers only
*open* statuses (PENDING, RETRY, PROCESSING). Therefore:
  * at most one open job exists per entity (duplicates are coalesced), and
  * once a job is COMPLETED or FAILED a new change can always enqueue again.
Coalescing never loses the latest change: each enqueue bumps ``sourceVersion``
on the open job. Processing always reloads the source, so the newest data wins.

Stale-write protection
----------------------
A worker that finished a job records the ``sourceVersion`` it *claimed*. It
completes the job only if no newer change arrived meanwhile (``sourceVersion``
unchanged). Otherwise the job is re-armed to PENDING so the newer change is
processed. Callers therefore never mark newer data as fresh.

Consistency
-----------
The queue uses single-document atomic operations only. No multi-document
transactions are required. Failure window: if the source write succeeds but the
enqueue call fails, the change is not queued. The reconciliation service
(``seo_refresh_reconciler``) detects such drift and can re-enqueue it.

This module contains no request handling. It takes a Motor database handle; it
never creates its own client.
"""

from __future__ import annotations

import enum
import itertools
import logging
import math
import os
import socket
import uuid
import weakref
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from bson.decimal128 import Decimal128
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError, OperationFailure

logger = logging.getLogger("seo_refresh_queue")

COLLECTION_NAME = "seo_refresh_jobs"

# Claim generations live in their own collection: a generation must be assigned by the
# CLAIM OPERATION itself, in order, so it can never depend on a worker's wall clock.
COUNTER_COLLECTION = "seo_refresh_counters"
CLAIM_GENERATION_KEY = "seo_claim_generation"

#: Field on a claimed job carrying the generation the claim operation assigned it.
CLAIM_SEQ_FIELD = "claimSeq"

#: Field the worker publishes on the product (see seo_refresh_worker). Duplicated as a
#: plain name on purpose: the queue must be able to seed itself above whatever a product
#: already carries without importing the worker.
PRODUCT_FENCE_FIELD = "seoClaimSeq"
PRODUCTS_COLLECTION = "products"

# PRODUCT-DOCUMENT OWNERSHIP -- the authoritative write ownership of a product.
#
# The queue's PROCESSING transition is NOT a product ownership transfer. It only says
# which worker may work on a JOB. The product has its own owner, and the boundary at
# which ownership passes is the successful ATOMIC ACQUISITION of the product document
# (``acquire_product`` below): one ``find_one_and_update`` that matches an unowned or
# expired product and, in the same statement, stamps this claim's token and its deadline.
#
# Two fields carry it:
#   ``seoOwnerToken``     the claim's ``leaseToken`` -- unique per claim, so a takeover
#                         always writes a DIFFERENT token;
#   ``seoOwnerDeadline``  when that ownership lapses unless renewed.
#
# Every SEO write requires both, plus equality with the generation, in the write's own
# filter. Ownership expiry alone therefore stops a dead process: once the deadline
# passes, its writes match nothing even if its row was never recovered.
PRODUCT_OWNER_TOKEN_FIELD = "seoOwnerToken"
PRODUCT_OWNER_DEADLINE_FIELD = "seoOwnerDeadline"

#: Every field the queue/worker writes on a product to run a claim. None of them is
#: public payload: together they name a live worker claim, when it lapses and which
#: generation it holds. A public response must not carry them (see
#: ``strip_product_internal_fields``), and no consumer reads them -- they exist only so
#: the worker can fence its own writes.
PRODUCT_INTERNAL_FIELDS = (
    PRODUCT_OWNER_TOKEN_FIELD,
    PRODUCT_OWNER_DEADLINE_FIELD,
    PRODUCT_FENCE_FIELD,
)


def strip_product_internal_fields(product):
    """Return ``product`` without the claim bookkeeping fields above.

    Several public routes build their payload from a whole product document rather than
    a projection, so the strip lives here, beside the field names, and is applied at each
    of those returns: a field added to ``PRODUCT_INTERNAL_FIELDS`` later is removed from
    every one of them at once.

    The document is not mutated (the caller keeps its own dict) and a non-dict value is
    returned unchanged, so callers can pass the result straight to serialization.
    """
    if not isinstance(product, dict):
        return product
    return {k: v for k, v in product.items() if k not in PRODUCT_INTERNAL_FIELDS}

#: Bounded retry for an acquisition that loses a race to another claim. An acquisition
#: that keeps losing is reported as a failure of THAT attempt (the job is not lost); the
#: owner field is never changed by anything but a successful acquisition.
ACQUIRE_MAX_ATTEMPTS = 5

#: Expired claims examined per ``recover_abandoned`` pass. Each one is a conditional
#: update plus (only when it wins) one product release, so the pass stays bounded even
#: after a long outage has expired a large backlog. One call still drains the WHOLE
#: backlog, batch after batch; the bound caps memory, it never ends the sweep early.
MAX_RECOVERY_BATCH = 500

class _RecoveryOutcome(str, enum.Enum):
    """What ONE expired candidate turned out to be. INTERNAL -- never returned to a caller.

    ``recover_abandoned`` still returns a plain count. This classification exists only so
    its drain loop can tell the three cases apart and terminate correctly:

      * ``RECOVERED``          recovery won the queue row (and released its product);
      * ``NO_LONGER_EXPIRED``  the claim renewed before arbitration -- it is ALIVE, so it
                               must be skipped without ending the sweep;
      * ``UNDECIDED``          the row could not be decided (a database error, or a row
                               the two transitions could not move). Looking again in the
                               same pass would repeat the same answer, so the sweep STEPS
                               OVER it: the keyset cursor advances strictly past it, so it
                               is never re-examined inside that pass and the expired claims
                               behind it are still recovered. The next pass looks again,
                               with a fresh cutoff and a fresh chance to decide it.
    """

    RECOVERED = "RECOVERED"
    NO_LONGER_EXPIRED = "NO_LONGER_EXPIRED"
    UNDECIDED = "UNDECIDED"


STATUS_PENDING = "PENDING"
STATUS_PROCESSING = "PROCESSING"
STATUS_RETRY = "RETRY"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"

OPEN_STATUSES = (STATUS_PENDING, STATUS_RETRY, STATUS_PROCESSING)

# Returned when a state-changing call matched no row because this claim no longer
# owns the job (lease expired and recovered, or taken over). Never a success.
STATUS_LEASE_LOST = "LEASE_LOST"

# Failure classification (D3, 2026-12-20). The job STATUS already says whether a
# failure is retried (RETRY vs FAILED); ``failureClass`` says WHY, so an operator
# can tell a permanent data defect from a transient infrastructure fault without
# parsing free-text error messages. Informational only: it never drives the retry
# decision, which stays entirely in fail_retryable / fail_permanent.
#
#   permanent  The job can never succeed for this input (product deleted, no name,
#              malformed id). FAILED immediately, never retried.
#   transient  Database/network/unknown fault or a lost race (stale source). RETRY
#              with the documented bounded backoff, FAILED once maxAttempts is hit.
#   quality    Generation ran and the quality gate REJECTED the text. Not an
#              infrastructure failure and not retried: the product keeps its old
#              seoVersion and its recorded seoAttemptedVersion, and becomes eligible
#              again only when its source changes or a newer SEO version ships.
FAILURE_CLASS_PERMANENT = "permanent"
FAILURE_CLASS_TRANSIENT = "transient"
FAILURE_CLASS_QUALITY_GATE = "quality_rejected"
FAILURE_CLASSES = (FAILURE_CLASS_PERMANENT, FAILURE_CLASS_TRANSIENT, FAILURE_CLASS_QUALITY_GATE)

# Why a permanent job cannot succeed, recorded alongside failureClass so the admin
# view can distinguish "the product was deleted" from "the product is unusable".
PERMANENT_REASON_PRODUCT_MISSING = "product_missing"
PERMANENT_REASON_PRODUCT_INVALID = "product_invalid"
PERMANENT_REASON_UNSUPPORTED_ENTITY = "unsupported_entity"
PERMANENT_REASONS = (
    PERMANENT_REASON_PRODUCT_MISSING,
    PERMANENT_REASON_PRODUCT_INVALID,
    PERMANENT_REASON_UNSUPPORTED_ENTITY,
)

# Closure reasons describe why a job ended successfully-but-inert, recorded on the
# completion (``closureReason``), never as ``failureClass``. A soft-deleted source is
# NOT a missing product: the document still exists, so the two must stay distinct for
# the admin view and for anybody auditing why no SEO was written.
CLOSURE_REASON_SOURCE_SOFT_DELETED = "source_soft_deleted"

ENTITY_PRODUCT = "product"

# Retry policy (documented): delay = min(BASE * 2 ** (attempt - 1), CAP)
# attempt is the attempt number that just failed (1-based).
RETRY_BASE_SECONDS = 30
RETRY_CAP_SECONDS = 6 * 60 * 60
DEFAULT_MAX_ATTEMPTS = 5

# A PROCESSING job whose lease is older than this is considered abandoned.
LEASE_SECONDS = 10 * 60

# ---------------------------------------------------------- attempt ceiling
# ``maxAttempts`` is a ceiling stored on each job and read in two different places:
# in Python (release_claim, fail_retryable) and inside the MongoDB claim/recovery
# filters (``$expr``). Both must agree, and both must survive a value that is not a
# usable ceiling.
#
# Why normalize instead of trusting the stored value: the original claim filter
# compared ``attempts`` against ``$ifNull: [$maxAttempts, DEFAULT]``. $ifNull replaces
# only *missing* or *null*, so a stored ``0`` or ``-1`` made the comparison
# ``attempts < 0`` -- never true -- and the job could never be claimed again while
# still reading as PENDING. Nothing else moves such a job, so it is stranded for good.
#
# The rule: a ceiling is a POSITIVE INTEGER. Anything that is not one becomes
# DEFAULT_MAX_ATTEMPTS, never zero, so no job can be permanently unclaimable. A valid
# positive value is always preserved exactly, because an explicit retry budget is the
# caller's decision, not ours.
ATTEMPT_CEILING_FALLBACK = DEFAULT_MAX_ATTEMPTS


def normalize_max_attempts(value: Any, *, default: int = ATTEMPT_CEILING_FALLBACK) -> int:
    """Return a valid positive-int attempt ceiling for ``value``.

    * missing / None      -> ``default``   (no ceiling was asked for)
    * 0, negative         -> ``default``   (zero would mean "never claimable")
    * non-integer text    -> ``default``   (unparseable, not a ceiling)
    * 2.5, "2"            -> ``2``         (truncated, exactly as ``int()`` does)
    * True / False        -> ``default``   (a bool is not an attempt count)
    * positive int >= 1   -> unchanged

    Truncation rather than rounding keeps this identical to the
    ``$convert ... to: int`` in the query filter, so the Python path and the query
    path can never disagree about a fractional or numeric-string value.
    """
    if isinstance(value, bool):
        return default
    if value is None:
        return default
    try:
        if isinstance(value, float):
            # int() truncates toward zero, and $convert does the same.
            value = int(value)
        elif isinstance(value, str):
            value = int(value.strip())
        elif not isinstance(value, int):
            return default
        attempts = int(value)
    except (TypeError, ValueError):
        return default
    return attempts if attempts >= 1 else default


def attempt_ceiling_expr(function: str = "$lt") -> Dict[str, Any]:
    """``$expr`` comparing ``$attempts`` with the job's NORMALIZED ceiling.

    Normalizing inside the query means it also applies to documents that predate this
    rule, or that were written straight into the collection by an operator or a
    migration -- the queue cannot assume every stored job went through ``enqueue``.
    ``$convert`` maps a missing, null or non-numeric ceiling to the default; the
    ``$cond`` lifts anything below 1 up to the default, the one case ``$convert``
    cannot express. ``function`` is ``$lt`` for "still has attempts" (claim) and
    ``$gte`` for "out of attempts" (recovery).
    """
    raw = {"$convert": {
        "input": "$maxAttempts",
        "to": "int",
        "onError": ATTEMPT_CEILING_FALLBACK,
        "onNull": ATTEMPT_CEILING_FALLBACK,
    }}
    ceiling = {"$cond": [{"$gte": [raw, 1]}, raw, ATTEMPT_CEILING_FALLBACK]}
    return {"$expr": {function: ["$attempts", ceiling]}}


# Bounded error text persisted on the job (never stack traces, never secrets).
MAX_ERROR_CHARS = 300


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware_utc(value: datetime) -> datetime:
    """Normalise a stored datetime to aware UTC before comparing it with ``utcnow()``.

    The application's client is created WITHOUT ``tz_aware`` (see ``server.py``), so every
    datetime read back from MongoDB is NAIVE UTC while this module's cutoffs are AWARE.
    Comparing the two raises ``TypeError: can't compare offset-naive and offset-aware
    datetimes`` -- the same mismatch ``sitemap_product_service`` normalises for before its
    own comparisons. Normalising here keeps the change local to the comparison that needs
    it, instead of changing the global client configuration.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _locked_before(locked_at: Any, cutoff: datetime) -> bool:
    """Is this stored ``lockedAt`` strictly before ``cutoff``?

    Raises on a value recovery cannot interpret rather than guessing, because such a row
    cannot be decided: the caller turns the raise into ``_RecoveryOutcome.UNDECIDED`` so one
    unusable row can never end the sweep.
    """
    if not isinstance(locked_at, datetime):
        raise ValueError(
            "lockedAt is not a datetime (%s)" % type(locked_at).__name__
        )
    return _as_aware_utc(locked_at) < cutoff


def retry_delay_seconds(failed_attempt: int) -> int:
    """Exponential backoff with a cap. failed_attempt is 1-based."""
    if failed_attempt < 1:
        failed_attempt = 1
    delay = RETRY_BASE_SECONDS * (2 ** (failed_attempt - 1))
    return int(min(delay, RETRY_CAP_SECONDS))


def sanitize_error(exc: BaseException) -> str:
    """Short, secret-free description of an error for storage."""
    name = type(exc).__name__
    message = str(exc) or ""
    # Strip anything that looks like a connection string or credential.
    for marker in ("mongodb://", "mongodb+srv://", "password", "secret", "token"):
        if marker in message.lower():
            message = "<redacted>"
            break
    text = f"{name}: {message}" if message else name
    return text[:MAX_ERROR_CHARS]


def _is_duplicate_index_failure(error: Exception) -> bool:
    """True when an index build was rejected because duplicate keys already exist.

    MongoDB reports this as DuplicateKeyError (some drivers/versions) or as an
    OperationFailure with code 11000 / E11000 in its message. Both must be classified
    as "data conflict", not "infrastructure failure", because the remedy differs.
    """
    if isinstance(error, DuplicateKeyError):
        return True
    if not isinstance(error, OperationFailure):
        return False
    if getattr(error, "code", None) == 11000:
        return True
    return "E11000" in str(error) or "duplicate key" in str(error).lower()


DEDUPE_INDEX_NAME = "uniq_open_dedupeKey"

# Availability of the queue in THIS process, keyed by "<database>.<collection>".
# A process-global registry, because queue instances are created ad hoc all over the
# codebase (routers, reconciler, worker, scripts) and they must all see one verdict.
STATE_UNKNOWN = "UNKNOWN"
STATE_AVAILABLE = "AVAILABLE"
STATE_DUPLICATES = "duplicates"
STATE_FAILED = "failed"

_availability: Dict[str, Dict[str, Any]] = {}
_availability_locks: Dict[str, Any] = {}


# Process-local, credential-free identity for a MongoDB client object. A plain
# ``db.name`` key is NOT safe: two different deployments can share a database name
# (``midconnect`` on two clusters, or a primary and a replica set), and they would then
# share one availability verdict and one verification lock. Likewise a NEW client would
# inherit a stale AVAILABLE verdict from a previous one. The token below is derived from
# object identity only -- no host, port, URI or credential is ever part of the key.
# id(client) -> (weakref to that client, token). A dict keyed BY the client object
# cannot be used: pymongo's MongoClient defines __eq__/__hash__ by connection settings,
# so two distinct clients compare equal and a plain dict would hand the second client
# the first client's token -- the exact stale-verdict leak this guards against. Keying
# by id() and re-checking ``ref() is client`` makes id reuse impossible to confuse.
_client_tokens: Dict[int, Any] = {}
_client_token_seq = itertools.count(1)


def _client_token(client) -> str:
    """Stable-per-process token for a client OBJECT; a new client gets a new token."""
    if client is None:
        return "client:none"
    key = id(client)
    entry = _client_tokens.get(key)
    if entry is not None and entry[0]() is client:
        return "client:%d" % entry[1]
    token = next(_client_token_seq)
    try:
        ref = weakref.ref(client)
    except TypeError:
        # Not weak-referenceable (an exotic proxy or a test double): keep it alive and
        # rely on the same identity re-check. Never reached by a real Motor client.
        ref = lambda: client  # noqa: E731
    if len(_client_tokens) > 64:
        # Long-lived processes normally hold one client; drop identities whose client
        # is gone so a process that creates clients dynamically cannot grow this table.
        for dead in [k for k, e in _client_tokens.items() if e[0]() is None]:
            del _client_tokens[dead]
    _client_tokens[key] = (ref, token)
    return "client:%d" % token


def _client_of(db):
    """The client object behind a database handle, or None.

    ``db.delegate.client`` first: Motor's ``db.client`` is not identity-stable for
    every handle, while the delegate's pymongo client is one object for the whole
    client, so every handle of the same client resolves to the same identity. For a
    plain pymongo Database, ``delegate`` is the database itself and ``client`` is its
    MongoClient, so the same rule works without a special case.
    """
    delegate = getattr(db, "delegate", None)
    client = getattr(delegate, "client", None)
    if client is not None:
        return client
    return getattr(db, "client", None)


def _queue_key(db) -> str:
    """Registry key for a database handle. Never raises on an exotic/fake handle.

    Scoped by client identity AND database name, so separate deployments with the same
    database name can never share availability state or verification locks.
    """
    name = getattr(db, "name", None)
    if not isinstance(name, str) or not name:
        name = getattr(getattr(db, "database", None), "name", None)
    if not isinstance(name, str) or not name:
        name = "<db:" + type(db).__name__ + ">"
    return _client_token(_client_of(db)) + "|" + name + "." + COLLECTION_NAME


def _lock_for(key: str):
    """One asyncio lock per key, rebound when the running loop changes."""
    import asyncio

    loop = asyncio.get_running_loop()
    entry = _availability_locks.get(key)
    if entry is None or entry[0] is not loop:
        entry = (loop, asyncio.Lock())
        _availability_locks[key] = entry
    return entry[1]


def _unverified() -> Dict[str, Any]:
    return {
        "state": STATE_UNKNOWN,
        "available": True,
        "status": "unknown",
        "indexStatus": "unknown",
        "reason": None,
        "error": None,
        "dedupeIndex": None,
        "conflictCount": 0,
        "conflicts": [],
        "verifiedAt": None,
    }


def queue_availability(db) -> Dict[str, Any]:
    """Current availability of the queue. Read-only; never touches the database.

    ``UNKNOWN`` means "not verified in this process yet" and is permissive, so library
    callers and migration scripts keep working. The application verifies at startup and
    only an explicit ``duplicates`` or ``failed`` verdict closes the queue.
    """
    record = _availability.get(_queue_key(db))
    return dict(record) if record is not None else _unverified()


def is_queue_available(db) -> bool:
    return bool(queue_availability(db)["available"])


def reset_queue_availability(db=None) -> None:
    """Forget verification state (tests, and an operator-triggered re-check)."""
    if db is None:
        _availability.clear()
        return
    _availability.pop(_queue_key(db), None)


def _record_initialization(db, result: Dict[str, Any]) -> Dict[str, Any]:
    """Translate an initialize_indexes() result into the availability verdict."""
    status = result.get("status")
    if status == "created":
        state, reason = STATE_AVAILABLE, None
    elif status == "duplicates":
        state = STATE_DUPLICATES
        reason = (
            "%s dedupeKey group(s) have more than one open job, so the unique partial "
            "index %s could not be built; deduplication is not enforced by the database "
            "until those rows are resolved manually"
            % (result.get("conflictCount", 0), DEDUPE_INDEX_NAME)
        )
    else:
        state = STATE_FAILED
        reason = result.get("error") or "index initialization failed"
    record = {
        "state": state,
        "available": state == STATE_AVAILABLE,
        # Raw initialize_indexes() status, kept under its own name so existing readers
        # of the health payload and the startup log need no change.
        "status": status,
        "indexStatus": status,
        "reason": reason,
        "error": result.get("error"),
        "dedupeIndex": bool(result.get("dedupeIndex")),
        "conflictCount": result.get("conflictCount", 0),
        "conflicts": result.get("conflicts", []),
        "verifiedAt": utcnow().replace(microsecond=0).isoformat(),
    }
    _availability[_queue_key(db)] = record
    logger.info("SEO refresh queue availability -> %s (index status %s)", state, status)
    return dict(record)


async def verify_indexes(db, *, force: bool = False) -> Dict[str, Any]:
    """Verify the queue indexes once per process, then publish the availability verdict.

    Single-flight per database: the startup initializer and the worker both call this,
    so neither can see a half-built index set, and neither can start processing before
    the unique index is confirmed. Never raises.
    """
    key = _queue_key(db)
    current = _availability.get(key)
    if not force and current is not None and current["state"] == STATE_AVAILABLE:
        return dict(current)
    async with _lock_for(key):
        current = _availability.get(key)
        if not force and current is not None and current["state"] == STATE_AVAILABLE:
            return dict(current)
        result = await SEORefreshQueue(db).initialize_indexes()
        return _record_initialization(db, result)


#: Bound on the floor scan. Recovery after a restore must not be able to stall a claim.
SEED_READ_TIMEOUT_MS = 5000

#: Highest generation the counter can hold. It is an int64, so a floor at or above this
#: cannot be exceeded by ``$inc``; such a fence is refused instead of issuing a claim
#: whose publish could only fail later.
MAX_GENERATION = 2**63 - 1


def _is_generation(value: Any) -> bool:
    """True for a usable generation: a positive int, not a bool (which is an int in Python)."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _decimal128_floor_value(value: Decimal128) -> Optional[int]:
    """Floor imposed by a BSON ``Decimal128`` fence, or None when it has no usable order.

    ``Decimal128`` needs its own branch: the floor read selects ``$type: "number"``, which
    INCLUDES Decimal128, so such a value is returned by ``_highest_published_fence``. Without
    this branch it matches none of the int/float/None cases and returns None, refusing every
    claim for good -- a single Decimal128 fence would stop SEO refreshes for the whole queue.

    ``to_decimal()`` is exact: unlike a float, ``Decimal128("9000")`` is exactly 9000, so an
    integral value is returned as itself. The generation issued next is still strictly
    greater, because ``_next_generation`` ``$inc``s above the seeded floor. A fractional
    value rounds UP, because ``$max`` accepts only a strictly greater number.

    Zero and negative values outrank nothing and impose no floor. NaN, infinity, and
    anything that cannot be interpreted are REFUSED rather than treated as zero: reporting
    zero would hand out a generation that the stored value beats forever. A signalling NaN
    needs no case of its own -- ``is_nan()`` is true for it exactly as for a quiet NaN
    (measured: ``Decimal128("sNaN").to_decimal()`` returns ``Decimal('sNaN')`` and does not
    raise). The ``ArithmeticError`` guard below covers a value that does reach the
    arithmetic, which is where a signalling NaN would raise ``InvalidOperation``.
    """
    try:
        number = value.to_decimal()
        if number.is_nan() or number.is_infinite():
            return None
        if number <= 0:
            return 0
        if number == number.to_integral_value():
            floor = int(number)
        else:
            floor = int(math.floor(number)) + 1
    except (ArithmeticError, ValueError, TypeError):
        return None                            # sNaN raises InvalidOperation on conversion
    if floor > MAX_GENERATION:
        return None                            # cannot be exceeded by an int64 $inc
    return floor


def _fence_floor_value(value: Any) -> Optional[int]:
    """The smallest integer generation that can REPLACE a stored fence value, or None.

    Stored fences are ordinary database numbers that may have been written by an older
    build, hand-edited, or mangled by a restore. Publishing uses ``$max``, so a generation
    can only become the newest writer if it is GREATER than whatever is stored; this
    function answers "what is the least number that beats it?".

      * a usable generation is returned unchanged;
      * a POSITIVE FRACTIONAL value is rounded UP: 9000.5 is beaten by 9001, and 9000 is
        not. Reporting zero for it (what a plain "is this an integer" test does) would
        hand out a generation that can never replace the stored fence and leave that
        product's SEO permanently frozen;
      * a BSON ``Decimal128`` is normalized by :func:`_decimal128_floor_value`, because the
        floor read selects ``$type: "number"`` and therefore returns them;
      * zero or negative cannot outrank any positive generation, so they impose no floor;
      * anything with no usable order (NaN, infinity, a non-number) returns None, which
        makes the caller refuse the claim. Guessing a floor there could silently issue a
        generation that the stored value beats forever.
    """
    if isinstance(value, bool):
        return 0 if value is False else 1      # bool is an int subclass; treat as 0/1
    if isinstance(value, int):
        return value if value > 0 else 0
    if isinstance(value, float):
        if not math.isfinite(value):
            return None                        # NaN / +-inf: nothing to compare
        if value <= 0:
            return 0
        return int(math.floor(value)) + 1      # strictly greater than a fractional fence
    if isinstance(value, Decimal128):
        return _decimal128_floor_value(value)
    if value is None:
        return 0
    return None                                # string / dict / other: no numeric order


# ------------------------------------------------------- generation normalization
def normalize_generation_expr(generation: int) -> Dict[str, Any]:
    """Aggregation expression that folds a stored ``seoClaimSeq`` into a valid generation.

    Used by atomic acquisition, so the fence is repaired in the SAME statement that
    takes ownership -- there is no second, unowned round trip in which a taken-over
    claim could still write.

    A stored value is validated rather than trusted. ``$isNumber`` alone is not enough:
    it answers True for ``Decimal128("NaN")``, for infinities, for fractions and for
    values above what an int64 can hold, and ``$max`` would carry any of those forward.
    So a value is kept only when it is numeric, FINITE, POSITIVE, within
    ``MAX_GENERATION`` and INTEGRAL; then it is at least ``generation`` (never lowered).

    Everything else is replaced by ``generation``:

      * string / bool / object / array / missing -> generation (self-healed);
      * NaN / +-inf / -inf / <= 0 / > MAX_GENERATION -> generation (unorderable or
        unrepresentable, so it cannot be an authoritative fence);
      * a positive FINITE FRACTION below the limit -> its CEILING (9000.5 -> 9001).

    The last rule is what keeps "never lower an older claim's valid fence" true. A
    fraction still orders other claims -- 9000.5 blocks every generation up to 9000 --
    so replacing it with a smaller integer would reopen exactly the window it closed.
    Rounding up keeps the ordering and lands on a representable value.

    Measured (gen=42): int 5 -> 42, int 100 -> 100, 2**40 -> 2**40, 9000.0 -> 9000,
    Decimal128 9000 -> 9000, Decimal128 9000.5 -> 9001, Decimal128 0.5 -> 42,
    double 5.5 -> 42, NaN/inf/0/-1/1e300/'9000'/True/[1]/{} /missing -> 42.
    Every branch, including the literal, is emitted as a LONG so the stored type is the
    same int64 the counter hands out.
    """
    def as_long(expr: Any) -> Dict[str, Any]:
        # ``$toLong`` on a plain int literal is not needed, but emitting it uniformly
        # keeps the stored BSON type identical across branches (an int32 literal would
        # otherwise be written for small generations).
        return {"$toLong": expr}

    v = "$$v"
    usable = {"$and": [
        {"$isNumber": v},
        {"$eq": [{"$subtract": [v, v]}, 0]},        # finite: NaN/inf - themselves != 0
        {"$gt": [v, 0]},                            # positive
        {"$lte": [v, MAX_GENERATION]},              # representable as an int64
    ]}
    integral = {"$eq": [{"$ceil": v}, v]}
    return {"$let": {"vars": {"v": f"${PRODUCT_FENCE_FIELD}"}, "in": {"$cond": [
        {"$and": [usable, integral]},
        as_long({"$max": [v, generation]}),
        {"$cond": [
            usable,
            as_long({"$max": [{"$ceil": v}, generation]}),
            as_long(generation),
        ]},
    ]}}}


def product_owner_is_current_condition() -> Dict[str, Any]:
    """``$expr`` condition: the product's ownership deadline has not passed.

    Evaluated on the DATABASE clock (``$$NOW``), so a worker whose own clock drifts
    cannot keep ownership alive past what the database considers expired.
    """
    return {"$expr": {"$gt": [f"${PRODUCT_OWNER_DEADLINE_FIELD}", "$$NOW"]}}


def product_acquire_filter(product_id: Any, token: Optional[str] = None) -> Dict[str, Any]:
    """Filter matching a product this claim may acquire: free, expired, or already mine.

    Free means the owner field is absent, null, or its deadline has already passed. A
    product owned by a LIVE claim is not matched, which is what makes acquisition the
    takeover boundary: the winner of this single-document update is the owner, the loser
    matches nothing and must not write.

    ``token`` makes the operation IDEMPOTENT: a product already carrying THIS claim's
    token is matched as well, so acquiring twice (the caller acquires, then
    ``process_product_job`` acquires again before writing) refreshes the deadline instead
    of failing the second time and refusing a job that legitimately owns the product.
    Re-acquiring cannot extend another claim's ownership, because the token has to match
    this claim's own.
    """
    free_or_expired = [
        {PRODUCT_OWNER_TOKEN_FIELD: {"$exists": False}},
        {PRODUCT_OWNER_TOKEN_FIELD: None},
        {"$expr": {"$lte": [f"${PRODUCT_OWNER_DEADLINE_FIELD}", "$$NOW"]}},
    ]
    clauses = list(free_or_expired)
    if token:
        clauses.append({PRODUCT_OWNER_TOKEN_FIELD: token})
    return {"_id": product_id, "$or": clauses}


def dedupe_key(entity_type: str, entity_id: str) -> str:
    return f"{entity_type}:{entity_id}"


def worker_identity() -> str:
    """Stable-enough identity for one process; used in lock records."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class SEORefreshQueue:
    """Durable queue operations over the ``seo_refresh_jobs`` collection."""

    def __init__(self, db):
        self.db = db
        self.collection = db[COLLECTION_NAME]

    # ------------------------------------------------------------------ indexes
    async def find_open_dedupe_conflicts(self, limit: int = 20) -> list:
        """Open jobs that share a ``dedupeKey``; empty when the invariant holds.

        Read-only forensics for the case where ``uniq_open_dedupeKey`` could not be
        built because duplicates already existed. Nothing is deleted, merged or
        relabelled here: an operator decides what to do with the rows, because
        silently rewriting queue state could drop a real refresh request.
        """
        pipeline = [
            {"$match": {"status": {"$in": list(OPEN_STATUSES)}}},
            {"$group": {
                "_id": "$dedupeKey",
                "count": {"$sum": 1},
                "statuses": {"$addToSet": "$status"},
                "jobIds": {"$push": {"$toString": "$_id"}},
            }},
            {"$match": {"count": {"$gt": 1}}},
            {"$sort": {"count": -1, "_id": 1}},
            {"$limit": max(1, int(limit))},
        ]
        return [doc async for doc in self.collection.aggregate(pipeline)]

    async def ensure_indexes(self) -> None:
        """Idempotently create the queue indexes.

        Raises whatever MongoDB raises. Callers that must not fail (startup) use
        ``initialize_indexes`` instead, which classifies the outcome.
        """
        # The supporting indexes are independent of deduplication, so they are built
        # FIRST. A duplicate-key conflict can only ever block ``uniq_open_dedupeKey``;
        # building it first would leave the collection with no claim or lease index
        # at all, which would make every claim a collection scan on top of the outage.

        # Claim path: next runnable job by status and due time, then priority.
        await self.collection.create_index(
            [("status", ASCENDING), ("nextAttemptAt", ASCENDING), ("priority", DESCENDING)],
            name="claim_status_nextAttemptAt",
        )
        # Lease recovery: PROCESSING jobs by lock time.
        await self.collection.create_index(
            [("status", ASCENDING), ("lockedAt", ASCENDING)],
            name="recover_status_lockedAt",
        )
        # Highest generation still held by an OPEN claim. ``_highest_open_claim_generation``
        # reads exactly this shape (status set, sorted by the generation descending) on
        # every claim, so without the index that read is a collection scan behind a
        # ``max_time_ms`` bound -- which, when it times out, refuses the claim.
        await self.collection.create_index(
            [("status", ASCENDING), (CLAIM_SEQ_FIELD, DESCENDING)],
            name="status_claimSeq",
        )
        # Entity lookups for diagnostics and reconciliation.
        await self.collection.create_index(
            [("entityType", ASCENDING), ("entityId", ASCENDING)],
            name="entity_lookup",
        )
        # Bounded retention and ordering by creation time.
        await self.collection.create_index(
            [("createdAt", ASCENDING)],
            name="createdAt_1",
        )
        # At most one OPEN job per entity. Completed/failed jobs are excluded,
        # so future changes can always be enqueued. Built last: this is the only
        # index whose build can fail because of pre-existing duplicate data.
        await self.collection.create_index(
            [("dedupeKey", ASCENDING)],
            unique=True,
            name=DEDUPE_INDEX_NAME,
            partialFilterExpression={"status": {"$in": list(OPEN_STATUSES)}},
        )
        # Building the unique index above is itself the verification: MongoDB only
        # returns once the index exists over the whole collection.
        _record_initialization(self.db, {
            "status": "created", "dedupeKeyIndex": DEDUPE_INDEX_NAME,
            "dedupeIndex": True, "conflictCount": 0, "conflicts": [], "error": None,
        })

    async def initialize_indexes(self) -> Dict[str, Any]:
        """Create the queue indexes and REPORT an unfixable outcome instead of raising.

        The partial unique index ``uniq_open_dedupeKey`` is the only thing that makes
        deduplication a database guarantee rather than an application convention, so
        its state is reported explicitly. Three outcomes:

        * ``"created"`` -- every index exists (freshly built or already present).
        * ``"duplicates"`` -- MongoDB refused the unique index because duplicate open
          jobs already exist. ``conflictCount``/``conflicts`` describe them. Nothing
          is deleted or modified: the duplicates are pre-existing data and removing
          them silently could drop a real refresh request.
        * ``"failed"`` -- any other error (no connection, no permission, ...).

        Never raises, so a caller can run it on the startup path.
        """
        result: Dict[str, Any] = {
            "status": "created",
            "dedupeIndex": False,
            "duplicateKeyError": False,
            "conflictCount": 0,
            "conflicts": [],
            "error": None,
        }
        try:
            await self.ensure_indexes()
            result["dedupeIndex"] = True
            _record_initialization(self.db, result)
            return result
        except (DuplicateKeyError, OperationFailure) as e:
            # A unique-index build is the one failure that means "the data, not the
            # code, is wrong". Distinguish it from an infrastructure failure so an
            # operator is told to clean up rows rather than to check connectivity.
            if _is_duplicate_index_failure(e):
                result.update({
                    "status": "duplicates",
                    "duplicateKeyError": True,
                    "error": f"{type(e).__name__}: {e}",
                })
            else:
                result.update({"status": "failed", "error": f"{type(e).__name__}: {e}"})
        except Exception as e:
            result.update({"status": "failed", "error": f"{type(e).__name__}: {e}"})

        # Only reachable when the unique index could not be built. Report the rows;
        # never touch them.
        try:
            conflicts = await self.find_open_dedupe_conflicts()
            result["conflicts"] = [
                {
                    "dedupeKey": c["_id"],
                    "count": c["count"],
                    "statuses": sorted(c.get("statuses") or []),
                    "jobIds": c.get("jobIds") or [],
                }
                for c in conflicts
            ]
            result["conflictCount"] = len(result["conflicts"])
        except Exception as e:
            result["conflictsError"] = type(e).__name__
        # Publish the verdict here too, so a direct caller (tests, an operator
        # re-check) gates the queue exactly like the startup path does.
        _record_initialization(self.db, result)
        return result

    # ------------------------------------------------------------- enqueue
    async def enqueue(
        self,
        entity_type: str,
        entity_id: str,
        event_type: str,
        *,
        priority: int = 5,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        source_updated_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Ensure an open refresh job exists for the entity.

        If an open job already exists it is coalesced: its sourceVersion is
        bumped, its event type recorded and it is made runnable now (if it was
        only waiting in RETRY). A PROCESSING job is bumped too, so the worker
        will notice the newer version on completion and re-arm.
        """
        key = dedupe_key(entity_type, entity_id)
        availability = queue_availability(self.db)
        if not availability["available"]:
            # The unique dedupe index is not in place, so a find-then-insert here could
            # create a duplicate open job. Nothing is written and nothing raises: write
            # paths must not fail because SEO bookkeeping is degraded. Callers that
            # loop (the reconciler) treat ``deferred`` as "stop here, retry later".
            logger.warning(
                "SEO refresh enqueue deferred for %s: queue unavailable (%s)",
                key, availability["state"],
            )
            return {
                "deferred": True,
                "status": "unavailable",
                "dedupeKey": key,
                "entityType": entity_type,
                "entityId": entity_id,
                "queueState": availability["state"],
                "reason": availability["reason"] or "queue indexes are not verified",
            }
        now = utcnow()
        source_ts = source_updated_at or now

        # Validate at the CREATION/COALESCE boundary, not only at claim time: a stored
        # ceiling that can never be reached strands the job in PENDING for good, and
        # nothing downstream would notice. Coalescing also REPAIRS a ceiling that is
        # already invalid, so an operator-written document heals on the next event.
        ceiling = normalize_max_attempts(max_attempts)

        update_existing = {
            "$set": {
                "eventType": event_type,
                "updatedAt": now,
                "priority": priority,
                "sourceUpdatedAt": source_ts,
                "maxAttempts": ceiling,
            },
            "$inc": {"sourceVersion": 1},
        }

        # Try to coalesce into an open job first (atomic update).
        existing = await self.collection.find_one_and_update(
            {"dedupeKey": key, "status": {"$in": list(OPEN_STATUSES)}},
            update_existing,
            return_document=ReturnDocument.AFTER,
        )
        if existing is not None:
            # A RETRY job should run now, since the source just changed.
            if existing.get("status") == STATUS_RETRY:
                await self.collection.update_one(
                    {"_id": existing["_id"], "status": STATUS_RETRY},
                    {"$set": {"status": STATUS_PENDING, "nextAttemptAt": now, "updatedAt": now}},
                )
                existing["status"] = STATUS_PENDING
            logger.debug("SEO refresh coalesced for %s", key)
            return existing

        doc = {
            "dedupeKey": key,
            "entityType": entity_type,
            "entityId": entity_id,
            "eventType": event_type,
            "status": STATUS_PENDING,
            "priority": priority,
            "attempts": 0,
            "maxAttempts": ceiling,
            "sourceVersion": 1,
            "sourceUpdatedAt": source_ts,
            "createdAt": now,
            "updatedAt": now,
            "nextAttemptAt": now,
            "lockedAt": None,
            "lockedBy": None,
            "lastError": None,
            "completedAt": None,
            "completedSourceVersion": None,
        }
        try:
            result = await self.collection.insert_one(doc)
            doc["_id"] = result.inserted_id
            return doc
        except DuplicateKeyError:
            # Another writer opened a job between our find and insert: coalesce.
            return await self.enqueue(
                entity_type,
                entity_id,
                event_type,
                priority=priority,
                max_attempts=max_attempts,
                source_updated_at=source_ts,
            )

    # ----------------------------------------------------------- claim
    async def _claim_floor(self) -> Optional[int]:
        """The floor a new generation must exceed, from all three sources; None on error.

        ``published``   fences already written on products;
        ``open``        generations attached to claims that are still open and could still
                        write them (see ``_highest_open_claim_generation``);
        ``recorded``    the counter's own low-water mark, which survives a counter reset.

        All three are required. Using only the published fences leaves the unpublished
        claims of a restore unaccounted for -- and those are exactly the numbers that can
        outrank a freshly issued generation.

        A failure in any source returns None: claiming is refused rather than risk issuing
        a generation that some stored value already beats.

        The two reads below are SEPARATE statements, so this is NOT a snapshot: a change
        that lands between them can be invisible to BOTH (the published-fence read taken
        before a claim publishes its fence, the open-claim read taken after that job
        closes). Measured, not assumed. The miss is tolerated by the WRITE path rather
        than closed here: ``publish_claim_fence`` is ``$max``, so a below-fence generation
        can neither lower a product's fence nor take ownership of it, and every SEO write
        requires equality with that fence. A torn read therefore costs at most one
        refused claim, which heals on the next. Do not assume that one of the two reads
        always sees the generation -- that assumption is false.
        """
        published = await self._highest_published_fence()
        if published is None:
            return None
        open_claims = await self._highest_open_claim_generation()
        if open_claims is None:
            return None
        return max(published, open_claims)

    async def _generation_floor(self) -> Optional[int]:
        """The floor the next issued generation must EXCEED; None means unavailable.

        Called before a job is claimed, so a counter that cannot fence cannot consume a
        claim that would then have to be released again.

        The floor is read from the products AND from the generations carried by open
        claims, not only from the counter: a claim issued now must outrank every fence
        already published and every generation still held by a claim that could publish it.
        The counter is exactly the thing that can be wrong (restored from an older backup
        while products were restored from a newer one, hand-edited, dropped). Trusting a
        stored floor alone leaves a state where the counter looks healthy, issues a number
        below a value already in the system, and that product can never be refreshed again
        -- the publish is ``$max``, so the claim can never become the newest writer and its
        equality-filtered write can never match.

        Cost is two reads on the normal path and no writes. Products are read with a bounded
        ``max_time_ms``; if that read fails, claiming is refused rather than guessed, because
        an unfenceable generation must not be handed out.
        """
        try:
            doc = await self.db[COUNTER_COLLECTION].find_one(
                {"_id": CLAIM_GENERATION_KEY}, {"value": 1, "floor": 1}
            )
        except Exception as exc:
            logger.error(
                "SEO claim generation unreadable (%s): refusing to claim an unfenceable job",
                sanitize_error(exc),
            )
            return None
        doc = doc or {}
        stored_floor = doc.get("floor")
        floor = stored_floor if _is_generation(stored_floor) else 0

        claim_floor = await self._claim_floor()
        if claim_floor is None:
            return None                      # cannot prove what must be outranked
        if claim_floor > floor:
            floor = claim_floor

        value = doc.get("value")
        if _is_generation(value) and value >= floor:
            return floor                     # established: nothing to seed, nothing to write
        # Absent, hand-edited, or below the floor: raise it before a claim is issued, so the
        # claim that follows gets a number strictly above every published fence.
        return await self._seed_generation_floor(floor)

    async def _highest_published_fence(self) -> Optional[int]:
        """Floor imposed by the fences products already carry; None when it cannot be read.

        0 means no product carries a usable fence. ``max_time_ms`` keeps a slow scan from
        stalling a claim; the database index on the fence field makes this a single index
        lookup.

        A stored value is normalized by ``_fence_floor_value`` rather than tested for being
        a clean integer: a positive fractional fence (9000.5) still blocks every generation
        below 9001, so reporting zero for it would issue claims that can never replace it
        and freeze that product's SEO for good.
        """
        # ``$not: {$type: "array"}`` is not optional. ``$type: "number"`` matches an
        # ARRAY ELEMENT, so a stored ``[1]`` is returned by the query above with no
        # usable numeric order (measured), which would make every claim refuse. Self-heal
        # repairs such a value at acquisition, and the acquisition can only run once a
        # claim exists, so excluding it here is what lets the repair reach it.
        try:
            top = await self.db[PRODUCTS_COLLECTION].find_one(
                {
                    PRODUCT_FENCE_FIELD: {
                        "$type": "number",
                        "$not": {"$type": "array"},
                    }
                },
                {PRODUCT_FENCE_FIELD: 1},
                sort=[(PRODUCT_FENCE_FIELD, DESCENDING)],
                max_time_ms=SEED_READ_TIMEOUT_MS,
            )
        except Exception as exc:
            logger.error(
                "SEO claim fence floor could not be read from products (%s): refusing to claim",
                sanitize_error(exc),
            )
            return None
        # A stored value with no numeric type cannot be found by the numeric query above
        # (and ``$max`` cannot overwrite a string, a bool, an object or an array either).
        # TWO separate cases, and conflating them stopped the queue dead:
        #
        #   * the field is genuinely MISSING on a product that has never been refreshed
        #     (``$not`` matches a missing field, which is why ``$exists: True`` is added).
        #     That is the ordinary state of every new product and imposes no floor; it is
        #     stamped when that product is first acquired.
        #   * the field EXISTS with a value that has no usable order. Self-heal at
        #     acquisition repairs that in the same statement that takes ownership, so the
        #     product is reachable and the value will not survive its next acquisition.
        #     It therefore also imposes no floor -- refusing the claim for EVERY product
        #     (what this used to do) is strictly worse than repairing one.
        try:
            non_numeric = await self.db[PRODUCTS_COLLECTION].find_one(
                {
                    PRODUCT_FENCE_FIELD: {
                        "$exists": True,
                        "$not": {"$type": "number"},
                    }
                },
                {PRODUCT_FENCE_FIELD: 1},
                max_time_ms=SEED_READ_TIMEOUT_MS,
            )
        except Exception as exc:
            logger.error(
                "SEO claim fence types could not be read from products (%s): refusing to claim",
                sanitize_error(exc),
            )
            return None
        if non_numeric is not None:
            logger.warning(
                "SEO claim fence on product %s has no numeric order (%r); "
                "acquisition will repair it",
                non_numeric.get("_id"), non_numeric.get(PRODUCT_FENCE_FIELD),
            )
        value = (top or {}).get(PRODUCT_FENCE_FIELD)
        if value is None:
            return 0
        floor = _fence_floor_value(value)
        if floor is None:
            # A value that reached this point is numeric-typed but unorderable: a NaN, an
            # infinity, or out of int64 range. Acquisition replaces it (see
            # ``normalize_generation_expr``), so it cannot be an authoritative fence for
            # every future claim; refusing here would freeze the product instead.
            logger.warning(
                "SEO claim fence %r on product %s has no usable numeric order; "
                "acquisition will repair it",
                value, (top or {}).get("_id"),
            )
            return 0
        return floor

    async def _highest_open_claim_generation(self) -> Optional[int]:
        """Floor imposed by generations attached to claims that are still OPEN; None on error.

        The published product fence is NOT enough on its own. ``publish_claim_fence`` is
        best-effort, so a claim can hold a generation and be running without that number
        having reached any product yet. After a counter restore those unpublished
        generations are the highest numbers in the system, and any generation the counter
        issues next is lower than them, so the stale claim would win every comparison.

        Reading the open jobs closes that: the generation is stamped on the job document
        inside ``claim_next``, before the worker is handed the claim, so any generation
        that could still be used is visible here. Completed and failed jobs are excluded --
        their claims can no longer write -- which is what keeps the floor from ratcheting
        upwards as the queue drains.

        0 means no open claim holds a generation. Read with ``max_time_ms`` and served by the
        ``(status, claimSeq)`` index.
        """
        try:
            top = await self.collection.find_one(
                {
                    "status": {"$in": list(OPEN_STATUSES)},
                    CLAIM_SEQ_FIELD: {"$type": "number"},
                },
                {CLAIM_SEQ_FIELD: 1},
                sort=[(CLAIM_SEQ_FIELD, DESCENDING)],
                max_time_ms=SEED_READ_TIMEOUT_MS,
            )
        except Exception as exc:
            logger.error(
                "SEO claim generation of open claims could not be read (%s): refusing to claim",
                sanitize_error(exc),
            )
            return None
        value = (top or {}).get(CLAIM_SEQ_FIELD)
        if value is None:
            return 0
        floor = _fence_floor_value(value)
        if floor is None:
            logger.error(
                "Open SEO claim %s carries no usable generation (%r): refusing to claim",
                (top or {}).get("_id"), value,
            )
            return None
        return floor

    async def _seed_generation_floor(self, recorded_floor: int = 0) -> Optional[int]:
        """Establish the counter at or above every published product fence.

        Returns the floor the counter now satisfies (0 when nothing is published yet), or
        None when it could not be established -- the caller then claims nothing.

        When this is needed: the counter is missing, reset or below a fence already published
        on a product -- a restore, a migration, a dropped collection, a hand edit. Counting
        from 1 again would hand out generations that can never exceed a published fence, and
        because the publish uses ``$max`` those claims could never become the newest writer:
        the product's SEO would silently stop updating. This is the recovery path for exactly
        that state, and ``_claim_floor`` is the single source of the floor (published fences plus
        generations still held by open claims, so an unpublished active claim is counted).

        Why the counter cannot move backwards. Every write in this module is one of:
          * ``{"$max": {"value": required}}`` upsert -- raises a numeric value, never
            lowers it, and is idempotent, so two workers seeding concurrently settle on the
            same floor instead of fighting.
          * ``{"$inc": {"value": 1}}`` in ``_next_generation`` -- strictly increases.
          * a type repair (below), filtered on ``value`` NOT being a number, so it can never
            overwrite a concurrent numeric write; it only replaces a value that has no
            numeric order to lose.
        No operation assigns a lower numeric value, so the sequence of values handed out is
        monotonically increasing and no generation is ever issued twice.

        Concurrency and partial failure: if another worker increments the counter between
        this read and this seed, the seed is a ``$max``, so the other worker's (higher)
        value survives untouched and both workers proceed correctly. If the process dies
        mid-seed the counter is simply absent or lower than the floor, and the next claim
        repeats the seed -- it is idempotent. A failure here returns None and refuses the
        claim, which is the safe direction: no unfenceable write is ever made.
        """
        required = recorded_floor
        claim_floor = await self._claim_floor()
        if claim_floor is None:
            return None                      # cannot prove what the counter must outrank
        if claim_floor > required:
            required = claim_floor

        if required <= 0:
            return 0                         # nothing published: the first $inc starts at 1
        try:
            # Absent document → created at ``required``. Numeric document → raised to it.
            await self.db[COUNTER_COLLECTION].find_one_and_update(
                {"_id": CLAIM_GENERATION_KEY},
                {"$max": {"value": required}},
                upsert=True,
            )
            # A document whose ``value`` is not a number at all (hand-edited, corrupted)
            # has no numeric order, so ``$max`` would keep the junk. Repair it explicitly,
            # filtered on it still not being a number.
            await self.db[COUNTER_COLLECTION].update_one(
                {"_id": CLAIM_GENERATION_KEY, "value": {"$not": {"$type": "number"}}},
                {"$set": {"value": required}},
            )
            # ``floor`` records the low-water mark so a later reset can be detected. It is
            # only ever raised: the filter matches absent or lower values only.
            await self.db[COUNTER_COLLECTION].update_one(
                {"_id": CLAIM_GENERATION_KEY, "floor": {"$not": {"$gte": required}}},
                {"$set": {"floor": required}},
            )
            current = await self.db[COUNTER_COLLECTION].find_one(
                {"_id": CLAIM_GENERATION_KEY}, {"value": 1}
            )
        except Exception as exc:
            logger.error(
                "SEO claim generation could not be seeded (%s): refusing to claim",
                sanitize_error(exc),
            )
            return None
        seeded_value = (current or {}).get("value")
        if not _is_generation(seeded_value) or seeded_value < required:
            logger.error(
                "SEO claim generation document is malformed after seeding (value=%r)",
                seeded_value,
            )
            return None
        logger.info(
            "SEO claim generation established at the published fence %s", seeded_value,
        )
        return required

    async def _next_generation(self, floor: int) -> Optional[int]:
        """Advance and return a generation STRICTLY ABOVE ``floor``.

        ``$inc`` on one document is atomic on a standalone MongoDB, so no two callers ever
        receive the same number and no caller receives one lower than a number already
        handed out. ``upsert`` creates the document on first use, so no migration is needed.

        The result is verified against ``floor`` and repaired at most once. The repair is
        needed only when the counter was reset or corrupted between ``_generation_floor``
        and this increment: the increment then lands on a number that a published fence
        already outranks, and handing it to a worker would produce a claim that can never
        write. Seeding raises the counter to the floor and the second increment therefore
        exceeds it. Bounded on purpose -- an unbounded retry would spin against a counter
        that is permanently unable to advance.
        """
        for attempt in range(2):
            try:
                doc = await self.db[COUNTER_COLLECTION].find_one_and_update(
                    {"_id": CLAIM_GENERATION_KEY},
                    {"$inc": {"value": 1}},
                    upsert=True,
                    return_document=ReturnDocument.AFTER,
                )
            except Exception as exc:
                logger.error(
                    "SEO claim generation unavailable (%s): refusing to claim an unfenceable job",
                    sanitize_error(exc),
                )
                return None
            value = (doc or {}).get("value")
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                logger.error(
                    "SEO claim generation document is malformed (value=%r): refusing to claim",
                    value,
                )
                if attempt:
                    return None
                if await self._seed_generation_floor(floor) is None:
                    return None
                continue
            if value > floor:
                return value
            logger.warning(
                "SEO claim generation %s did not exceed the fence %s; re-establishing",
                value, floor,
            )
            if await self._seed_generation_floor(floor) is None:
                return None
        logger.error(
            "SEO claim generation could not be raised above the fence %s: refusing to claim",
            floor,
        )
        return None

    async def _assign_claim_generation(
        self, job: Dict[str, Any], floor: int
    ) -> Optional[Dict[str, Any]]:
        """Bind a fresh generation to a claim that has already WON its job.

        Order matters: the job is claimed first, the generation is taken second, and the
        stamp is written third under the same owner filter every other transition uses.

        What this guarantees, and why, is worth stating exactly:

          * Only ONE job per product can be open at a time (the partial unique index
            ``uniq_open_dedupeKey``), so two claims of the same product are serialised by
            the job document itself.
          * A claim's generation is taken inside ``claim_next``, before the claim is handed
            to a worker -- and so before it can be released, completed or recovered.
          * Therefore, for any two successive claims of one product, the later claim runs
            its ``$inc`` after the earlier one, and receives a strictly larger number.

        Consequences: the product's published fence always stays below the next claim's
        generation (a later claim is never refused), and a superseded claim can never hold
        a number above the claim that replaced it.

        Returning None means the claim was lost between winning the job and binding the
        generation: nothing is processed, which is correct -- that claim is dead.
        """
        generation = await self._next_generation(floor)
        if generation is None:
            await self.release_claim(job)
            return None
        try:
            result = await self.collection.update_one(
                self._owner_filter(job),
                {"$set": {CLAIM_SEQ_FIELD: generation, "updatedAt": utcnow()}},
            )
        except Exception as exc:
            logger.error(
                "SEO refresh job %s: claim generation could not be bound (%s); releasing",
                job.get("_id"), sanitize_error(exc),
            )
            await self.release_claim(job)
            return None
        if result.matched_count != 1:
            # Ownership moved on (lease recovered, or another worker reclaimed the job)
            # between the claim and this stamp. Do not hand back a claim we cannot fence.
            logger.warning(
                "SEO refresh job %s: claim lost before its generation was bound; discarded",
                job.get("_id"),
            )
            return None
        job[CLAIM_SEQ_FIELD] = generation
        return job

    async def claim_next(self, worker_id: str) -> Optional[Dict[str, Any]]:
        """
        Atomically claim the next runnable job.

        Runnable = (PENDING or RETRY) and nextAttemptAt <= now. Uses
        find_one_and_update so two workers can never claim the same document.

        Returns None while the queue is unavailable, so no job is claimed (and no
        record is written) until the unique dedupe index is verified.

        A job at or past ``maxAttempts`` is never claimable. ``recover_abandoned``
        already FAILs an exhausted abandoned job, but a job whose claim was released
        (worker shutdown, cancellation) returns to PENDING without going through
        recovery, so the limit must also be enforced here -- otherwise a job that
        repeatedly kills its worker is re-claimed forever and never FAILs.
        """
        if not is_queue_available(self.db):
            return None
        # A generation is taken at claim time, so make sure the counter is usable BEFORE a
        # job is claimed: a job claimed with an unusable counter would have to be released
        # again, and the claim would have been spent for nothing.
        floor = await self._generation_floor()
        if floor is None:
            return None
        now = utcnow()
        job = await self.collection.find_one_and_update(
            {
                "status": {"$in": [STATUS_PENDING, STATUS_RETRY]},
                "nextAttemptAt": {"$lte": now},
                # Enforce the attempt ceiling at claim time. The ceiling is normalized
                # INSIDE the query (see ``attempt_ceiling_expr``), so a stored
                # 0 / negative / null / unparseable value can no longer make the job
                # unclaimable forever while it still reads as PENDING.
                **attempt_ceiling_expr("$lt"),
            },
            {
                "$set": {
                    "status": STATUS_PROCESSING,
                    "lockedAt": now,
                    "lockedBy": worker_id,
                    # Fresh token per claim: fences every later transition of THIS
                    # claim, even when the same process reclaims the job.
                    "leaseToken": uuid.uuid4().hex,
                    "updatedAt": now,
                },
                "$inc": {"attempts": 1},
            },
            sort=[("priority", DESCENDING), ("nextAttemptAt", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )
        if job is None:
            return None
        # The generation is assigned only now, AFTER this claim won the job. Taking it
        # before the query would order reservations instead of claims: a worker could
        # reserve 5, stall, and claim the product's next job later while carrying its
        # stale 5 -- below the fence a later claim had already published, which no
        # ``$max`` could lower, so a legitimate claim would be refused for good.
        return await self._assign_claim_generation(job, floor)

    def _owner_filter(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """Filter that matches only the exact claim that produced ``job``.

        Both the per-claim token and the worker id must match. The token alone is
        the fence; lockedBy is kept as an additional required condition.
        """
        return {
            "_id": job["_id"],
            "status": STATUS_PROCESSING,
            "lockedBy": job.get("lockedBy"),
            "leaseToken": job.get("leaseToken"),
        }

    async def owns_claim(self, job: Dict[str, Any]) -> bool:
        """True only while THIS claim still owns the job (same fence as completion)."""
        if not job.get("leaseToken"):
            return False
        doc = await self.collection.find_one(self._owner_filter(job), {"_id": 1})
        return doc is not None

    # ------------------------------------------------ product-document ownership
    #
    # Everything above fences the JOB. This block fences the PRODUCT, and it is the
    # PRODUCT ownership -- not the queue's PROCESSING transition -- that decides who may
    # write SEO. The takeover boundary is a successful call to ``acquire_product``: one
    # ``find_one_and_update`` that succeeds for exactly one claim and matches nothing for
    # every other. A claim that merely moved a job to PROCESSING has taken over a job,
    # not a product, and must not be described as owning the product until its
    # acquisition returns True.

    @staticmethod
    def _product_id_for(job: Dict[str, Any]) -> Optional[Any]:
        """ObjectId of the job's product, or None when the job does not address one."""
        from bson import ObjectId

        if job.get("entityType") != ENTITY_PRODUCT:
            return None
        try:
            return ObjectId(str(job.get("entityId")))
        except Exception:
            return None

    async def acquire_product(
        self, job: Dict[str, Any], *, lease_seconds: int = LEASE_SECONDS
    ) -> bool:
        """Atomically TAKE ownership of the job's product. True only for the winner.

        This is the takeover boundary. One ``find_one_and_update`` matches the product
        only while it is free -- owner absent, null, or its deadline already passed -- and
        in that same statement writes:

          * ``seoOwnerToken``    = this claim's ``leaseToken``;
          * ``seoOwnerDeadline`` = database now + the lease;
          * ``seoClaimSeq``      = this generation, or the existing value if that is
                                   higher (see ``normalize_generation_expr``).

        Because the filter and the write are one document update, there is no instant in
        which a claim has been given the product but the previous owner is still able to
        match its write filter: once this returns True, the token is different, so every
        write of the earlier owner requires a token that is no longer on the document.

        Losing the race returns False. ``ACQUIRE_MAX_ATTEMPTS`` retries cover a product
        whose previous owner's deadline lapsed between this claim's two statements; an
        acquisition that still loses is reported, never forced -- the caller must not
        write. The owner field is only ever changed by a successful acquisition, so a
        late acquisition by an OLDER claim cannot lower a newer fence (``$max`` above) and
        cannot outlive that newer claim's deadline (it cannot match a live owner at all).
        """
        pid = self._product_id_for(job)
        token = job.get("leaseToken")
        generation = job.get(CLAIM_SEQ_FIELD)
        if pid is None or not token or not _is_generation(generation):
            return False
        for attempt in itertools.count(1):
            now = utcnow()
            try:
                doc = await self.db[PRODUCTS_COLLECTION].find_one_and_update(
                    product_acquire_filter(pid, token),
                    [
                        {"$set": {
                            PRODUCT_OWNER_TOKEN_FIELD: token,
                            PRODUCT_OWNER_DEADLINE_FIELD: {
                                "$add": ["$$NOW", lease_seconds * 1000]
                            },
                            PRODUCT_FENCE_FIELD: normalize_generation_expr(generation),
                        }},
                    ],
                    return_document=ReturnDocument.AFTER,
                    projection={"_id": 1, PRODUCT_OWNER_TOKEN_FIELD: 1,
                                PRODUCT_FENCE_FIELD: 1, PRODUCT_OWNER_DEADLINE_FIELD: 1},
                )
            except Exception as exc:
                logger.error(
                    "SEO refresh job %s: product ownership could not be acquired (%s)",
                    job.get("_id"), sanitize_error(exc),
                )
                return False
            if doc is not None and doc.get(PRODUCT_OWNER_TOKEN_FIELD) == token:
                return True
            if attempt >= ACQUIRE_MAX_ATTEMPTS:
                break
        logger.warning(
            "SEO refresh job %s: product %s is owned by another live claim (%r); "
            "not taking it over",
            job.get("_id"), job.get("entityId"),
            (doc or {}).get(PRODUCT_OWNER_TOKEN_FIELD),
        )
        return False

    async def renew_product(
        self, job: Dict[str, Any], *, lease_seconds: int = LEASE_SECONDS
    ) -> bool:
        """Extend THIS claim's product ownership. False once it is no longer the owner.

        Conditional on the exact token AND generation, so an owner that was replaced
        cannot renew the replacement's ownership: both conditions come from the job this
        claim was issued, and neither can be changed by this call.

        ``$$NOW`` is only available to an AGGREGATION-PIPELINE update, so the deadline is
        computed in a pipeline. Written as a plain ``$set`` it would be stored as the
        literal document ``{"$add": ["$$NOW", 600000]}``: the field would stop being a date,
        every later renewal would match nothing (the liveness condition compares a Date),
        and the claim would fail closed one interval into its run while its write filter
        could no longer match either. The pipeline keeps the deadline a real Date, on the
        database clock, exactly like ``acquire_product``.
        """
        pid = self._product_id_for(job)
        token = job.get("leaseToken")
        generation = job.get(CLAIM_SEQ_FIELD)
        if pid is None or not token or not _is_generation(generation):
            return False
        try:
            result = await self.db[PRODUCTS_COLLECTION].update_one(
                {
                    "_id": pid,
                    PRODUCT_OWNER_TOKEN_FIELD: token,
                    PRODUCT_FENCE_FIELD: generation,
                    # An ownership that already lapsed must not be resurrected by a
                    # renewal that arrives late: it may have been taken over already.
                    **product_owner_is_current_condition(),
                },
                [
                    {"$set": {
                        PRODUCT_OWNER_DEADLINE_FIELD: {
                            "$add": ["$$NOW", lease_seconds * 1000]
                        },
                    }},
                ],
            )
        except Exception as exc:
            logger.error(
                "SEO refresh job %s: product ownership could not be renewed (%s)",
                job.get("_id"), sanitize_error(exc),
            )
            return False
        return result.modified_count == 1

    async def release_product(self, job: Dict[str, Any]) -> bool:
        """Give up THIS claim's product ownership so a successor can take it at once.

        Fenced on the OWNER TOKEN -- the identity of the claim, which is freshly generated
        per claim by ``claim_next`` -- and deliberately NOT on the generation. Renewal keeps
        both conditions (it must prove it is the newest writer before extending); release is
        the opposite kind of operation: it ends ownership and grants nothing, so matching
        identity is the correct and sufficient guard. A claim that has been superseded
        carries a token the product no longer holds, so it cannot clear its successor's
        ownership; nothing else is needed.

        Requiring the generation here would in fact LEAK ownership. A claim issued below an
        already-published fence (the restored-counter straddle: generation 4 beside a stored
        9000) never acquires the product at all, so it also never stamps its generation --
        but ``recover_abandoned`` clears its ``leaseToken`` from the job, and ownership taken
        by anything else on that product would then become unreleasable by this claim. The
        release is a no-op when nothing matched, and the deadline remains the backstop.
        """
        pid = self._product_id_for(job)
        token = job.get("leaseToken")
        generation = job.get(CLAIM_SEQ_FIELD)
        if pid is None or not token or not _is_generation(generation):
            return False
        try:
            result = await self.db[PRODUCTS_COLLECTION].update_one(
                {
                    "_id": pid,
                    PRODUCT_OWNER_TOKEN_FIELD: token,
                },
                {"$set": {
                    PRODUCT_OWNER_TOKEN_FIELD: None,
                    PRODUCT_OWNER_DEADLINE_FIELD: None,
                }},
            )
        except Exception as exc:
            logger.warning(
                "SEO refresh job %s: product ownership could not be released (%s); "
                "its deadline will release it",
                job.get("_id"), sanitize_error(exc),
            )
            return False
        return result.modified_count == 1

    async def _disown_product(self, job: Dict[str, Any]) -> bool:
        """Give the product back at the END of this claim's work on it.

        Every transition that finishes with a product -- completion, a retry, a terminal
        failure, a release, a recovery -- must hand the product back. Without this the
        product stays reserved for a whole ``LEASE_SECONDS`` after the claim is done, and
        the NEXT claim for that product (which is a legitimate successor, not a
        competitor) cannot acquire it: it would be refused, release itself, burn an
        attempt and return PENDING until the stale deadline lapsed. Releasing keeps the
        takeover boundary exact -- ownership exists only while a claim is working.

        The release is fenced on THIS claim's token and generation (see
        ``release_product``), so it can never clear a successor's ownership. A claim with
        a malformed generation releases nothing and falls back to the deadline, which is
        the safe direction: the product is never handed over on a guess.

        Callers release BEFORE they write the job transition. That ordering has no window:
        while the job still carries PROCESSING the successor cannot claim it, so no claim
        can be mid-acquisition against a product that is being released.
        """
        if job.get("entityType") != ENTITY_PRODUCT:
            return False
        return await self.release_product(job)

    async def claim_is_current(self, job: Dict[str, Any]) -> Optional[bool]:
        """READ-ONLY: is this claim still the job's newest claim? None when unprovable.

        Weaker than ``owns_claim`` in exactly one respect, and that difference is the
        point: the generation is compared too, so a claim that was superseded and
        RE-OCCUPIED by an identical ``leaseToken`` (a job document written or restored by
        something other than ``claim_next``) is still reported as stale. The job row, not
        this process's memory, is the authority.

        This is the gate the worker uses before it publishes a fence, because publishing
        is the one write that can ADVANCE the product's newest generation. ``$max``
        resolves a competing publish by size, so a superseded claim holding a higher
        number than the claim that replaced it would otherwise win -- the restore case:
        a claim issued 9000 keeps 9000 on its job row while the counter is restored to 3
        and the replacement claim is issued 4.

        None is returned when the answer cannot be established (an unreadable job row, a
        claim with no token or no generation). The caller must then NOT publish: a
        product write that could be the newest one must never rest on a guess. A read
        error and a "no" are deliberately different, so a database fault is logged as
        one rather than silently disabling the fence.
        """
        if not job.get("leaseToken") or not _is_generation(job.get(CLAIM_SEQ_FIELD)):
            return None
        try:
            doc = await self.collection.find_one(
                self._owner_filter(job), {"_id": 1, CLAIM_SEQ_FIELD: 1}
            )
        except Exception as exc:
            logger.error(
                "SEO refresh job %s: claim ownership could not be verified (%s)",
                job.get("_id"), sanitize_error(exc),
            )
            return None
        if doc is None:
            return False                     # the claim is gone or another one holds it
        return doc.get(CLAIM_SEQ_FIELD) == job[CLAIM_SEQ_FIELD]

    async def renew_lease(self, job: Dict[str, Any]) -> bool:
        """Extend the lease of THIS claim. False if the claim no longer owns the job."""
        if not job.get("leaseToken"):
            return False
        result = await self.collection.update_one(
            self._owner_filter(job),
            {"$set": {"lockedAt": utcnow(), "updatedAt": utcnow()}},
        )
        return result.modified_count == 1

    async def release_claim(self, job: Dict[str, Any]) -> bool:
        """Return THIS claim to PENDING without recording an outcome.

        Used when a claim is abandoned mid-flight for a reason that is not the job's
        fault -- worker shutdown or cancellation. Without it the job stays PROCESSING
        until its 10 minute lease expires, so an orderly deploy could delay a refresh
        by up to LEASE_SECONDS.

        Fenced by the same owner filter as every other transition, so a stale claim
        (its lease already recovered and re-claimed elsewhere) can never overwrite the
        newer owner's state. The attempt is NOT refunded: a job that repeatedly kills
        its worker still stops at maxAttempts instead of looping forever.

        PENDING is chosen over RETRY deliberately: this is not a failure, so it must
        not consume the retry budget's backoff or be classified as transient. The
        partial unique index includes PENDING, so deduplication is unaffected.
        """
        if not job.get("leaseToken"):
            return False
        if not is_queue_available(self.db):
            return False
        now = utcnow()

        attempt = int(job.get("attempts", 1))
        # Normalize: an invalid stored ceiling must not make this comparison decide
        # "attempts remain" for a job that can never be claimed again.
        max_attempts = normalize_max_attempts(job.get("maxAttempts"))
        # A release puts the job back in a claimable state, and claim_next refuses a
        # job at its ceiling. Without this an exhausted job would sit PENDING forever:
        # never claimable, never FAILED, with nothing left to move it.
        if attempt >= max_attempts:
            logger.warning(
                "SEO refresh job %s: released with no attempts left (%s/%s); marking failed",
                job["_id"], attempt, max_attempts,
            )
            await self._fail_terminal(
                job,
                "Released: worker stopped before the job finished and no attempts remain",
                now,
                failure_class=FAILURE_CLASS_TRANSIENT,
                extra={"retryExhausted": True},
            )
            return True
        # The claim is being abandoned, so its product ownership must not outlive it.
        await self._disown_product(job)
        result = await self.collection.update_one(
            self._owner_filter(job),
            {"$set": {
                "status": STATUS_PENDING,
                "lockedAt": None,
                "lockedBy": None,
                "leaseToken": None,
                "lastError": "Released: worker stopped before the job finished",
                "nextAttemptAt": now,
                "updatedAt": now,
            }},
        )
        if result.modified_count != 1:
            logger.warning(
                "SEO refresh job %s: claim release rejected, another owner holds it", job["_id"]
            )
            return False
        logger.info("SEO refresh job %s: claim released on shutdown", job["_id"])
        return True

    def _expired_claim_filters(
        self, job: Dict[str, Any], cutoff: datetime
    ) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """The two conditional transitions for one expired claim, exhausted first.

        Each filter pins the SAME job id, the PROCESSING status, ``lockedAt < cutoff`` and
        the lease token recovery read. The attempt ceiling is applied in the query (as
        ``recover_abandoned`` always did), so a job at ``maxAttempts`` becomes FAILED and
        one below it RETRY -- exactly the previous semantics, now arbitrated per row.

        The two ceilings are disjoint, so at most one of the transitions can win.
        """
        now = utcnow()
        base = {
            "_id": job["_id"],
            "status": STATUS_PROCESSING,
            "lockedAt": {"$lt": cutoff},
            "leaseToken": job.get("leaseToken"),
        }
        common = {
            "lockedAt": None,
            "lockedBy": None,
            "leaseToken": None,
            "updatedAt": now,
        }
        exhausted = (
            {**base, **attempt_ceiling_expr("$gte")},
            {"$set": {
                **common,
                "status": STATUS_FAILED,
                "lastError": "LeaseExpired: attempts exhausted",
            }},
        )
        retry = (
            {**base, **attempt_ceiling_expr("$lt")},
            {"$set": {
                **common,
                "status": STATUS_RETRY,
                "lastError": "LeaseExpired: worker did not finish",
                "nextAttemptAt": now,
            }},
        )
        return [exhausted, retry]

    async def _recover_one_expired_claim(
        self, job: Dict[str, Any], cutoff: datetime
    ) -> _RecoveryOutcome:
        """Recover ONE expired claim: win its queue row, then give its product back.

        THE RACE. Recovery used to release product ownership first and move the queue rows
        afterwards. Between reading a stale row and releasing its product, the live worker
        could renew its queue lease -- ``renew_lease`` only rewrites ``lockedAt`` -- and
        recovery would then strip ownership from a worker that was demonstrably alive.

        THE FIX. The queue row is arbitrated FIRST, by a conditional update that requires
        the same job id, PROCESSING, ``lockedAt < cutoff`` and the lease token recovery
        read. A renewal and this transition compete for the same row:

          * renewal first -> ``lockedAt`` is no longer before the cutoff, the transition
            matches nothing, and the claim's product ownership is left exactly as it is;
          * transition first -> the row is no longer PROCESSING and no longer carries that
            token, so a renewal arriving afterwards matches nothing and fails. That worker
            finds out from its own renewal and stops (fail closed).

        So a successful renewal always prevents the release, which is the property the
        pre-pass could not provide.

        Only after the transition WON is the product released. The token used is the one
        carried by the CANDIDATE SNAPSHOT, and that is sound rather than stale: the winning
        conditional update REQUIRED the stored ``leaseToken`` to equal this exact value, so
        at the instant recovery won, the stored token provably still was the losing
        claim's. ``release_product`` is then fenced on that same token, so a product
        already handed to a successor carries a different token and is left untouched.
        (Nothing re-reads the token from the recovered row, and nothing needs to: clearing
        the row's ``leaseToken`` cannot change the product's owner token, and a release
        fenced on the snapshot token is a no-op unless that token is still the product's.)

        A failing release does NOT revert the transition. The claim has already been given
        up, so putting its row back would let a flaky product write resurrect a claim that
        recovery has decided is dead; its deadline remains the fallback that frees the
        product.

        Returns an internal :class:`_RecoveryOutcome`, never a bool. The drain loop must
        tell "this row is a LIVE claim again" (skip it, keep sweeping) apart from "this row
        could not be decided" (step over it, keep sweeping, and do not look at it again in
        this pass). Neither outcome may end the sweep: a row recovery cannot decide is not
        evidence about the rows behind it, and ending there starves them.
        """
        for filter_, update in self._expired_claim_filters(job, cutoff):
            try:
                result = await self.collection.update_one(filter_, update)
            except Exception as exc:
                # Undecided for this row: leave it for the next pass rather than guessing.
                logger.info(
                    "SEO refresh job %s: recovery transition failed (%s)",
                    job["_id"], sanitize_error(exc),
                )
                return _RecoveryOutcome.UNDECIDED
            if result.modified_count != 1:
                continue
            # Won the row. Release the product of the claim that actually lost it.
            await self._release_recovered_product(job)
            return _RecoveryOutcome.RECOVERED
        # Neither ceiling matched. Either the claim renewed (it is alive again and must not
        # hold up the expired rows behind it) or its stored ceiling could not be
        # normalized (a row that cannot move, so retrying it in this pass would spin).
        # Only a read can tell those apart:
        try:
            stored = await self.collection.find_one(
                {"_id": job["_id"]}, {"status": 1, "lockedAt": 1}
            )
            no_longer_expired = (
                stored is None
                or stored.get("status") != STATUS_PROCESSING
                or not _locked_before(stored.get("lockedAt"), cutoff)
            )
        except Exception as exc:
            # CLASSIFYING A CANDIDATE MUST NOT END THE SWEEP. This block is outside both
            # transition ``try`` guards, so anything raised here used to propagate out of
            # the drain loop and abandon every expired claim behind this row. A row that
            # cannot be classified -- a read that raised, or a ``lockedAt`` recovery cannot
            # interpret -- is UNDECIDED: counted, logged, stepped over, retried next pass.
            logger.info(
                "SEO refresh job %s: recovery could not classify the row after both "
                "transitions declined it (%s)", job["_id"], sanitize_error(exc),
            )
            return _RecoveryOutcome.UNDECIDED
        if no_longer_expired:
            # The claim renewed, was taken over or was recovered while recovery looked at
            # it: no longer an expired PROCESSING row, so it is skipped -- not retried here.
            return _RecoveryOutcome.NO_LONGER_EXPIRED
        # Still PROCESSING and still before the cutoff, yet no ceiling matched: the row is
        # one recovery cannot move (a concurrent writer keeps landing between the two
        # transitions, or the stored ceiling is unusable -- see ``attempt_ceiling_expr``).
        # Looking again now would repeat this answer, so report it and let the caller step
        # over it. It must not end the sweep: the expired claims behind it are recoverable.
        logger.info(
            "SEO refresh job %s: expired lease could not be decided (unusable attempt "
            "ceiling); leaving it to the next pass", job["_id"],
        )
        return _RecoveryOutcome.UNDECIDED

    async def _release_recovered_product(self, job: Dict[str, Any]) -> bool:
        """Give back the product of a claim whose queue row recovery just took.

        The token is the one carried by the candidate, and that is sound rather than stale:
        the transition that elected this job to be released REQUIRED the stored
        ``leaseToken`` to equal this exact value, so the token is proven to be the losing
        claim's. ``release_product`` is fenced on it as well, so a product already handed to
        a successor carries a different token and is left untouched.

        A release failure is logged and reported, never raised: the queue row has already
        been given up, and the product's deadline remains the fallback that frees it.
        """
        if job.get("entityType") != ENTITY_PRODUCT or not job.get("leaseToken"):
            return False
        try:
            return await self.release_product(job)
        except Exception as exc:
            # Never revert the transition: see ``_recover_one_expired_claim``.
            logger.warning(
                "SEO refresh job %s: product ownership could not be released after recovery "
                "(%s); its deadline will release it",
                job["_id"], sanitize_error(exc),
            )
            return False

    async def recover_abandoned(self, lease_seconds: int = LEASE_SECONDS) -> int:
        """Release leases abandoned by dead workers. Skipped while unavailable.

        Releasing a lease rewrites ``status``, which is exactly the field the unique
        partial index is defined over. While the index is unverified, the queue leaves
        every record untouched; abandoned jobs simply stay leased until verification.
        """
        if not is_queue_available(self.db):
            return 0
        # Return PROCESSING jobs whose lease expired to RETRY so they can run again. The
        # attempt that was abandoned already counted, so an abandoned job still stops at
        # maxAttempts; jobs out of attempts become FAILED.
        #
        # ORDER MATTERS. A recovered claim is dead: it lost its job lease and will never
        # legitimately write again, so its product ownership must go at the same moment --
        # otherwise the product stays reserved for the rest of that claim's lease and every
        # successor is refused, each refusal burning one of the job's attempts. But the
        # product may only be released for a claim that is PROVEN to have lost its job, so
        # the queue row is won first and the product released second. Releasing first let a
        # worker that renewed its lease in between lose ownership while still alive.
        now = utcnow()
        cutoff = now - timedelta(seconds=lease_seconds)

        # One row at a time, and the QUEUE ROW is arbitrated before any product is touched.
        # Each candidate is re-checked against its own conditional update, so a claim that
        # renewed in the meantime is left alone (see ``_recover_one_expired_claim``).
        # Recovery is a sweep, not a transaction: a row that cannot be decided now is
        # retried on the next pass, exactly like a row that is still leased.
        projection = {
            "_id": 1,
            "entityType": 1,
            "entityId": 1,
            "leaseToken": 1,
            "attempts": 1,
            "maxAttempts": 1,
            # ``release_product`` needs the claim's generation to identify the ownership
            # it may clear; without it the release is refused and the product would only
            # be freed by its deadline.
            CLAIM_SEQ_FIELD: 1,
            # The keyset cursor is ordered on (lockedAt, _id), so each batch must carry
            # lockedAt to be able to build the next page's filter.
            "lockedAt": 1,
        }
        # One call still drains the whole backlog, as one ``update_many`` used to. It is
        # read in bounded batches so a long outage cannot pull every expired row into
        # memory at once, and each batch after the first is fetched with a KEYSET CURSOR
        # over (lockedAt, _id) -- never an offset, which would shift underneath the very
        # updates this loop is performing.
        #
        # WHY NOT "stop when a batch recovers nothing": a claim that renews between the
        # batch snapshot and its conditional update is no longer eligible, but it says
        # nothing about the rows BEYOND the batch. Stopping there left recoverable claims
        # unrecovered for as long as a live worker's heartbeats landed inside each pass.
        # The cursor instead advances past every row it examined, so the sweep reaches the
        # rest of the backlog regardless of which rows won.
        #
        # TERMINATION, in one fixed ``cutoff`` for the whole sweep:
        #   * short batch            -> the backlog is exhausted;
        #   * unusable boundary key  -> the cursor cannot advance, so end the pass;
        #   * otherwise the cursor advances strictly past the last row of the batch, and
        #     the strictly-greater cursor means no row is ever read twice.
        # A recovered row is no longer PROCESSING-and-expired and a renewed one is no
        # longer before the cutoff, so neither comes back as the cursor moves forward.
        #
        # AN UNDECIDED ROW MUST NOT END THE SWEEP. Ending on it made one row that can never
        # be decided -- a permanently unmovable row, or a transient error on the earliest
        # claim -- starve EVERY expired claim behind it, for as long as it stayed first in
        # (lockedAt, _id) order. That is the same starvation the "stop when a batch recovers
        # nothing" rule caused, one level down. So an undecided candidate is STEPPED OVER:
        # counted, logged, and left for the next pass. This cannot loop, because the cursor
        # moves strictly past it -- it is not revisited in this pass -- and it cannot starve
        # anything, because the sweep still reaches the end of the backlog.
        recovered = 0
        undecided = 0
        cursor: Optional[Tuple[datetime, Any]] = None
        while True:
            query: Dict[str, Any] = {
                "status": STATUS_PROCESSING,
                "lockedAt": {"$lt": cutoff},
            }
            if cursor is not None:
                last_locked_at, last_id = cursor
                # Composite keyset: strictly after the previous batch's last row in
                # (lockedAt, _id) order. The second clause is what makes EQUAL timestamps
                # safe -- comparing lockedAt alone would skip every job sharing the
                # boundary timestamp, and comparing _id alone would ignore the ordering.
                query["$or"] = [
                    {"lockedAt": {"$gt": last_locked_at, "$lt": cutoff}},
                    {"lockedAt": last_locked_at, "_id": {"$gt": last_id}},
                ]
            candidates = await self.collection.find(
                query,
                projection,
                sort=[("lockedAt", ASCENDING), ("_id", ASCENDING)],
            ).to_list(MAX_RECOVERY_BATCH)
            if not candidates:
                break
            for job in candidates:
                outcome = await self._recover_one_expired_claim(job, cutoff)
                if outcome is _RecoveryOutcome.RECOVERED:
                    recovered += 1
                elif outcome is _RecoveryOutcome.UNDECIDED:
                    # Counted and stepped over, never retried in this pass: the cursor
                    # below advances strictly past this row, so re-reading it would need a
                    # new sweep. Ending the pass here instead would starve every expired
                    # claim behind it, which is the defect this loop exists to avoid.
                    undecided += 1
                # NO_LONGER_EXPIRED: renewed after the snapshot -- alive, so skipped.
                # Neither outcome blocks the rows behind it.
            if len(candidates) < MAX_RECOVERY_BATCH:
                break
            last = candidates[-1]
            last_locked_at = last.get("lockedAt")
            if not isinstance(last_locked_at, datetime) or last.get("_id") is None:
                # Without a usable sort key the cursor cannot advance; ending the pass is
                # the only safe option -- the next tick starts from the beginning again.
                logger.warning(
                    "SEO refresh recovery: batch boundary is not a comparable "
                    "(lockedAt, _id) pair; ending this pass",
                )
                break
            cursor = (last_locked_at, last["_id"])
        if recovered:
            logger.warning("Recovered %s abandoned SEO refresh job(s)", recovered)
        if undecided:
            logger.warning(
                "%s expired SEO refresh job(s) could not be decided in this pass; "
                "stepped over and left for the next pass", undecided,
            )
        return recovered

    # ------------------------------------------------------- outcomes
    async def complete(
        self,
        job: Dict[str, Any],
        *,
        extra: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Mark a claimed job COMPLETED, unless newer source changes arrived.

        Returns True if completed. If the source version moved on since the claim,
        the job is re-armed to PENDING and False is returned.

        ``extra`` is merged into the SAME conditional update, so a classified
        outcome (``outcome``, ``failureClass=quality_rejected``) can never be
        written onto a job this claim does not own, and can never appear without
        the completion it describes. It never affects the retry policy.
        """
        now = utcnow()
        claimed_version = job.get("sourceVersion", 1)

        # This claim is finished with the product whether the job completes or is re-armed,
        # so the product is handed back before the job row moves. The job is still
        # PROCESSING here, so no successor can be acquiring the product while it is
        # released -- the hand-over has no window.
        await self._disown_product(job)

        # Fresh only if no newer change arrived since this worker claimed it.
        done = await self.collection.find_one_and_update(
            {
                **self._owner_filter(job),
                "sourceVersion": claimed_version,
            },
            {
                "$set": {
                    "status": STATUS_COMPLETED,
                    "completedAt": now,
                    "completedSourceVersion": claimed_version,
                    "lockedAt": None,
                    "lockedBy": None,
                    "leaseToken": None,
                    "lastError": None,
                    "updatedAt": now,
                    **(extra or {}),
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if done is not None:
            return True

        # Newer change arrived during processing (or lock was lost). Re-arm.
        rearmed = await self.collection.update_one(
            self._owner_filter(job),
            {
                "$set": {
                    "status": STATUS_PENDING,
                    "lockedAt": None,
                    "lockedBy": None,
                    "leaseToken": None,
                    "nextAttemptAt": now,
                    "attempts": 0,
                    "updatedAt": now,
                }
            },
        )
        if rearmed.modified_count:
            logger.info("SEO refresh job %s re-armed: newer source version", job["_id"])
        else:
            logger.warning("SEO refresh job %s: completion rejected, claim no longer owns job", job["_id"])
        return False

    async def fail_retryable(self, job: Dict[str, Any], exc: BaseException) -> str:
        """Record a retryable failure. Returns the resulting status."""
        now = utcnow()
        attempt = int(job.get("attempts", 1))
        # Same normalized ceiling as claim_next and recover_abandoned, so a retry can
        # never be scheduled past a ceiling the claim filter would refuse to honour.
        max_attempts = normalize_max_attempts(job.get("maxAttempts"))
        error = sanitize_error(exc)

        if attempt >= max_attempts:
            logger.warning(
                "SEO refresh job %s: transient failure exhausted %s/%s attempts (%s)",
                job["_id"], attempt, max_attempts, error,
            )
            return await self._fail_terminal(
                job, error, now,
                failure_class=FAILURE_CLASS_TRANSIENT,
                extra={"retryExhausted": True},
            )

        # A retry means this claim will not write the product again; release it so the
        # retry can acquire it instead of waiting out the lease duration.
        await self._disown_product(job)

        next_at = now + timedelta(seconds=retry_delay_seconds(attempt))
        result = await self.collection.update_one(
            self._owner_filter(job),
            {
                "$set": {
                    "status": STATUS_RETRY,
                    "lockedAt": None,
                    "lockedBy": None,
                    "leaseToken": None,
                    "lastError": error,
                    "failureClass": FAILURE_CLASS_TRANSIENT,
                    "retryExhausted": False,
                    "nextAttemptAt": next_at,
                    "updatedAt": now,
                }
            },
        )
        if result.modified_count != 1:
            logger.warning("SEO refresh job %s: retry rejected, claim no longer owns job", job["_id"])
            return STATUS_LEASE_LOST
        logger.warning(
            "SEO refresh job %s: transient failure, retry %s/%s scheduled for %s (%s)",
            job["_id"], attempt + 1, max_attempts, next_at.isoformat(), error,
        )
        return STATUS_RETRY

    async def fail_permanent(
        self,
        job: Dict[str, Any],
        exc: BaseException,
        *,
        reason: Optional[str] = None,
    ) -> str:
        """Record a non-retryable failure (e.g. source entity deleted).

        ``reason`` is a short machine-readable cause (``PERMANENT_REASON_*``) so the
        admin view and the logs can separate "product missing" from "product
        unusable" without reading the error text. It never changes the retry policy:
        a permanent failure is FAILED immediately and is never retried.
        """
        if reason is not None and reason not in PERMANENT_REASONS:
            raise ValueError(
                "unsupported permanent failure reason %r; expected one of %s or None"
                % (reason, ", ".join(PERMANENT_REASONS))
            )
        now = utcnow()
        extra: Dict[str, Any] = {}
        if reason is not None:
            extra["failureReason"] = reason
        logger.error(
            "SEO refresh job %s (%s %s): permanent failure [%s]: %s",
            job["_id"], job.get("entityType"), job.get("entityId"),
            reason or "unclassified", sanitize_error(exc),
        )
        return await self._fail_terminal(
            job, sanitize_error(exc), now,
            failure_class=FAILURE_CLASS_PERMANENT,
            extra=extra,
        )

    async def _fail_terminal(
        self,
        job: Dict[str, Any],
        error: str,
        now: datetime,
        *,
        failure_class: str,
        extra: Optional[Dict[str, Any]] = None,
    ) -> str:
        if failure_class not in FAILURE_CLASSES:
            raise ValueError(
                "unsupported failure class %r; expected one of %s"
                % (failure_class, ", ".join(FAILURE_CLASSES))
            )
        # Terminal: this claim will never write this product again.
        await self._disown_product(job)
        result = await self.collection.update_one(
            self._owner_filter(job),
            {
                "$set": {
                    "status": STATUS_FAILED,
                    "lockedAt": None,
                    "lockedBy": None,
                    "leaseToken": None,
                    "lastError": error,
                    "failureClass": failure_class,
                    "failedAt": now,
                    "nextAttemptAt": None,
                    "updatedAt": now,
                    **(extra or {}),
                }
            },
        )
        if result.modified_count != 1:
            logger.warning("SEO refresh job %s: failure rejected, claim no longer owns job", job["_id"])
            return STATUS_LEASE_LOST
        logger.error(
            "SEO refresh job %s terminally failed [%s]: %s", job["_id"], failure_class, error
        )
        return STATUS_FAILED

    # -------------------------------------------------------- diagnostics
    async def status_counts(self) -> Dict[str, int]:
        counts = {s: 0 for s in (STATUS_PENDING, STATUS_PROCESSING, STATUS_RETRY, STATUS_COMPLETED, STATUS_FAILED)}
        pipeline = [{"$group": {"_id": "$status", "n": {"$sum": 1}}}]
        async for row in self.collection.aggregate(pipeline):
            if row["_id"] in counts:
                counts[row["_id"]] = int(row["n"])
        return counts

    async def oldest_pending_at(self) -> Optional[datetime]:
        doc = await self.collection.find_one(
            {"status": {"$in": [STATUS_PENDING, STATUS_RETRY]}},
            sort=[("createdAt", ASCENDING)],
            projection={"createdAt": 1},
        )
        return doc["createdAt"] if doc else None

    async def purge_completed(self, older_than_days: int = 7, limit: int = 1000) -> int:
        """Bounded retention: delete old COMPLETED jobs. Keeps queue growth bounded."""
        cutoff = utcnow() - timedelta(days=older_than_days)
        ids = [
            d["_id"]
            async for d in self.collection.find(
                {"status": STATUS_COMPLETED, "completedAt": {"$lt": cutoff}},
                projection={"_id": 1},
            ).limit(limit)
        ]
        if not ids:
            return 0
        result = await self.collection.delete_many({"_id": {"$in": ids}})
        return int(result.deleted_count)


async def enqueue_for_product(db, product_id, event_type: str) -> None:
    """
    Queue a product SEO refresh for a product ID the caller already holds.

    Use this when the listing may already be gone (for example after a hard
    delete), so no listing lookup is needed. A None product ID is a no-op.
    Never raises; failures are logged and reconciliation recovers the drift.
    """
    if product_id is None:
        return
    try:
        await SEORefreshQueue(db).enqueue(ENTITY_PRODUCT, str(product_id), event_type)
    except Exception as exc:
        logger.error(
            "SEO refresh enqueue failed for product %s (%s): %s",
            product_id, event_type, type(exc).__name__,
        )


async def enqueue_for_listing(db, listing_oid, event_type: str) -> None:
    """
    Queue a product SEO refresh for the product behind a seller listing.

    Shared by write paths that update ``sellerListings`` directly. It reads the
    listing's productId and never raises, so a queue failure cannot fail the
    marketplace write. Failures are logged; reconciliation recovers the drift.
    """
    try:
        listing = await db.sellerListings.find_one({"_id": listing_oid}, projection={"productId": 1})
        if not listing or listing.get("productId") is None:
            return
        await SEORefreshQueue(db).enqueue(ENTITY_PRODUCT, str(listing["productId"]), event_type)
    except Exception as exc:
        logger.error(
            "SEO refresh enqueue failed for listing %s (%s): %s",
            listing_oid, event_type, type(exc).__name__,
        )


MAX_PRODUCTS_PER_SELLER_EVENT = 5000


async def enqueue_for_seller(db, seller_oid, event_type: str) -> int:
    """
    Queue a product SEO refresh for every product this seller lists.

    Used by seller-wide events (suspension, activation, GST verification and
    rejection). Bounded by MAX_PRODUCTS_PER_SELLER_EVENT; if a seller lists more
    than that, the overflow is logged and reconciliation recovers it. Never
    raises. Returns the number of products enqueued (0 on failure).
    """
    try:
        product_ids = await db.sellerListings.distinct(
            "productId", {"sellerId": seller_oid, "productId": {"$ne": None}}
        )
        if len(product_ids) > MAX_PRODUCTS_PER_SELLER_EVENT:
            logger.error(
                "SEO seller-event overflow for seller %s (%s): %d products, cap %d; reconciliation required",
                seller_oid, event_type, len(product_ids), MAX_PRODUCTS_PER_SELLER_EVENT,
            )
            product_ids = product_ids[:MAX_PRODUCTS_PER_SELLER_EVENT]
        queue = SEORefreshQueue(db)
        queued = 0
        for product_id in product_ids:
            outcome = await queue.enqueue(ENTITY_PRODUCT, str(product_id), event_type)
            if isinstance(outcome, dict) and outcome.get("deferred"):
                # Queue unavailable: report what was actually queued, not what was asked.
                logger.warning(
                    "SEO seller-event fan-out for seller %s: queue unavailable after %d of %d products",
                    seller_oid, queued, len(product_ids),
                )
                break
            queued += 1
        return queued
    except Exception as exc:
        logger.error(
            "SEO seller-event enqueue failed for seller %s (%s): %s",
            seller_oid, event_type, type(exc).__name__,
        )
        return 0
