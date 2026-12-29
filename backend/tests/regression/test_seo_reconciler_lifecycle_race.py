"""SEO reconciler scheduler lifecycle races (no collection writes).

The scheduler is a background task started 8 seconds after boot and stopped during
application shutdown. These tests pin the interleavings that used to be unsafe:

* shutdown arriving while ``start()`` is still initialising the scheduler -- the
  scheduler must never be stopped half-way through its own ``start()``;
* cancellation delivered while ``start()`` is awaiting -- the partially initialised
  scheduler is torn down and the module reference is cleared;
* ``start()`` raising -- same cleanup, reference cleared, no exception escapes;
* repeated shutdown -- idempotent, no error, still nothing running;
* concurrent startup calls -- exactly one scheduler, ever;
* nothing active after shutdown -- and no scheduler can be created afterwards.

The real ``SEOReconcilerScheduler`` class is replaced with a recording stub so no
tick runs and no database is touched; the startup/shutdown functions under test are
the production ones from ``server``.
"""
import asyncio
import os
import sys

import pytest

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


@pytest.fixture(scope="module")
def srv():
    """Import the application module bound to the disposable database only."""
    from phase1_db_guard import validate_test_target

    validate_test_target(URL, DB_NAME)
    os.environ["MONGO_URL"] = URL
    os.environ["DB_NAME"] = DB_NAME
    import server  # noqa: E402

    # Another test module may already have imported `server` and run its shutdown
    # event, which sets `server.db = None`. The scheduler's start path refuses to run
    # without a database, so a leaked `None` would make these tests fail for a reason
    # that has nothing to do with the lifecycle code under test. Re-bind a disposable
    # client here, exactly as the other DB regression modules do.
    if server.db is None:
        from motor.motor_asyncio import AsyncIOMotorClient

        server._test_client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        server.db = server._test_client[DB_NAME]

    yield server

    client = getattr(server, "_test_client", None)
    if client is not None:
        client.close()
        server._test_client = None


@pytest.fixture
def lifecycle(srv, monkeypatch):
    """A clean lifecycle per test, with a controllable scheduler stub.

    The stub class is installed immediately, so every test exercises it without
    having to opt in. ``behaviour(how)`` selects what ``start()`` does:

      ``"return"`` (default)  start() returns at once
      ``"block"``             start() waits until ``release_start`` is set
      ``"raise"``             start() raises RuntimeError
      ``"cancel"``            start() awaits forever, i.e. waits to be cancelled

    Each instance records ``stop_calls`` and ``stopped_during_start`` -- the latter
    counts stops that landed while that instance's own ``start()`` was still on the
    stack, which is the exact condition the race fix must prevent.
    """
    from services import seo_refresh_reconciler as rec

    monkeypatch.setenv("SEO_RECONCILER_ENABLED", "true")
    srv._seo_reconciler_scheduler = None
    srv._seo_reconciler_start_task = None
    srv._seo_reconciler_lifecycle_lock = None
    srv._seo_reconciler_shutdown = None

    assert srv.db is not None, "the disposable database client must be initialised"

    created = []
    mode = {"behaviour": "return"}

    class RecordingScheduler:
        def __init__(self, db, *, interval, batch_size, **kw):
            self.interval = interval
            self.batch_size = batch_size
            self.starting = False      # True while start() is on the stack
            self.started = False
            self.stopped = False
            self.start_calls = 0
            self.stop_calls = 0
            self.stopped_during_start = 0
            self.start_entered = asyncio.Event()
            self.release_start = asyncio.Event()
            created.append(self)

        async def start(self):
            self.start_calls += 1
            self.starting = True
            self.start_entered.set()
            try:
                behaviour = mode["behaviour"]
                if behaviour == "block":
                    await self.release_start.wait()
                elif behaviour == "raise":
                    raise RuntimeError("scheduler init exploded")
                elif behaviour == "cancel":
                    await asyncio.Event().wait()   # never completes
            finally:
                self.starting = False
            self.started = True

        async def stop(self, timeout=10.0):
            self.stop_calls += 1
            if self.starting:
                self.stopped_during_start += 1
            self.stopped = True

    monkeypatch.setattr(rec, "SEOReconcilerScheduler", RecordingScheduler)

    def behaviour(how):
        mode["behaviour"] = how

    # One callable handle, carrying the instances built so far.
    behaviour.created = created
    yield behaviour

    srv._seo_reconciler_scheduler = None
    srv._seo_reconciler_start_task = None
    srv._seo_reconciler_lifecycle_lock = None
    srv._seo_reconciler_shutdown = None


def _run(coro):
    return asyncio.run(coro)


async def _until(predicate, timeout=5.0, what="condition"):
    """Await ``predicate()`` truthy, bounded. Fails loudly instead of hanging."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(0)


# ------------------------------------------------------- shutdown vs startup
def test_shutdown_never_stops_a_scheduler_mid_start(srv, lifecycle):
    """Shutdown arriving during start() must wait for init, not stop it half-way."""
    lifecycle("block")
    created = lifecycle.created

    async def scenario():
        start = asyncio.create_task(srv.start_seo_reconciler_scheduler(0))
        await _until(lambda: bool(created), what="scheduler construction")
        sched = created[0]
        await sched.start_entered.wait()
        assert sched.starting is True, "precondition: start() is on the stack"

        stop = asyncio.create_task(srv.stop_seo_reconciler_scheduler())
        # Give shutdown every chance to act while start() is still blocked.
        for _ in range(20):
            await asyncio.sleep(0)
        still_starting = sched.starting
        stopped_early = sched.stopped_during_start

        sched.release_start.set()
        await asyncio.gather(start, stop, return_exceptions=True)
        return sched, still_starting, stopped_early

    sched, still_starting, stopped_early = _run(scenario())
    assert still_starting is True, "shutdown must not pre-empt the lock"
    assert stopped_early == 0, "start() must not be interrupted by a stop()"
    assert sched.stopped is True, "the scheduler is still stopped once init finished"
    assert srv._seo_reconciler_scheduler is None
    assert srv._seo_reconciler_shutdown.is_set()


def test_no_scheduler_starts_after_shutdown_begins(srv, lifecycle):
    """A start task that wakes up after shutdown must create nothing."""
    created = lifecycle.created

    async def scenario():
        await srv.stop_seo_reconciler_scheduler()   # shutdown first
        await srv.start_seo_reconciler_scheduler(0)
        return srv._seo_reconciler_scheduler

    _run(scenario())
    assert created == [], "no scheduler may be constructed after shutdown"
    assert srv._seo_reconciler_scheduler is None


# ----------------------------------------------------- cancellation of start()
def test_cancellation_while_start_is_awaiting_cleans_up(srv, lifecycle):
    """Cancelling the tracked task during start() tears down the partial scheduler."""
    lifecycle("cancel")
    created = lifecycle.created

    async def scenario():
        task = asyncio.create_task(srv.start_seo_reconciler_scheduler(0))
        srv._seo_reconciler_start_task = task
        await _until(lambda: bool(created), what="scheduler construction")
        await created[0].start_entered.wait()

        await srv.stop_seo_reconciler_scheduler()
        return task.done(), created[0]

    done, sched = _run(scenario())
    assert done is True, "the cancelled start task must finish before shutdown returns"
    assert sched.stopped is True, "the partially initialised scheduler must be stopped"
    assert sched.started is False, "start() never completed, so it never went live"
    assert srv._seo_reconciler_scheduler is None, "the module reference must be cleared"
    assert srv._seo_reconciler_start_task is None


def test_direct_cancellation_of_start_task_clears_reference(srv, lifecycle):
    """Cancelling the task directly (not via shutdown) is also cleaned up."""
    lifecycle("cancel")
    created = lifecycle.created

    async def scenario():
        task = asyncio.create_task(srv.start_seo_reconciler_scheduler(0))
        await _until(lambda: bool(created), what="scheduler construction")
        await created[0].start_entered.wait()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return created[0]

    sched = _run(scenario())
    assert sched.stopped is True, "a directly cancelled start is still cleaned up"
    assert srv._seo_reconciler_scheduler is None


# ------------------------------------------------------------ failed start()
def test_failed_start_is_cleaned_up(srv, lifecycle, caplog):
    """start() raising must stop the partial scheduler and clear the reference."""
    import logging

    lifecycle("raise")
    created = lifecycle.created

    async def scenario():
        with caplog.at_level(logging.ERROR, logger="server"):
            await srv.start_seo_reconciler_scheduler(0)
        return srv._seo_reconciler_scheduler

    _run(scenario())
    assert len(created) == 1
    assert created[0].stopped is True, "a failed start must still be torn down"
    assert created[0].started is False
    assert srv._seo_reconciler_scheduler is None, "no broken scheduler stays addressable"
    assert any("NOT started" in r.getMessage() for r in caplog.records)


def test_failed_start_leaves_the_scheduler_restartable(srv, lifecycle):
    """After a failed start the lifecycle still permits one clean start."""
    lifecycle("raise")
    created = lifecycle.created

    async def scenario():
        await srv.start_seo_reconciler_scheduler(0)   # fails
        lifecycle("return")                           # next attempt succeeds
        await srv.start_seo_reconciler_scheduler(0)
        return srv._seo_reconciler_scheduler

    sched = _run(scenario())
    assert sched is not None and sched.started is True
    assert len(created) == 2


# ------------------------------------------------------------ repeated shutdown
def test_repeated_shutdown_is_idempotent(srv, lifecycle):
    created = lifecycle.created

    async def scenario():
        await srv.start_seo_reconciler_scheduler(0)
        sched = srv._seo_reconciler_scheduler
        await srv.stop_seo_reconciler_scheduler()
        await srv.stop_seo_reconciler_scheduler()
        await srv.stop_seo_reconciler_scheduler()
        return sched

    sched = _run(scenario())
    assert sched.stop_calls == 1, "the scheduler must be stopped exactly once"
    assert srv._seo_reconciler_scheduler is None
    assert len(created) == 1


def test_shutdown_before_any_start_is_safe(srv, lifecycle):
    created = lifecycle.created

    async def scenario():
        await srv.stop_seo_reconciler_scheduler()
        await srv.stop_seo_reconciler_scheduler()

    _run(scenario())
    assert created == []
    assert srv._seo_reconciler_scheduler is None


# ---------------------------------------------------------- concurrent starts
def test_concurrent_start_calls_create_one_scheduler(srv, lifecycle):
    created = lifecycle.created

    async def scenario():
        await asyncio.gather(*[srv.start_seo_reconciler_scheduler(0) for _ in range(8)])
        return srv._seo_reconciler_scheduler

    sched = _run(scenario())
    assert len(created) == 1, "one scheduler instance per lifecycle"
    assert sched is created[0]
    assert sched.start_calls == 1, "the single scheduler is started exactly once"


def test_concurrent_start_and_shutdown_leaves_nothing_running(srv, lifecycle):
    """A start and a shutdown racing each other must still end with nothing live."""
    lifecycle("block")
    created = lifecycle.created

    async def scenario():
        start = asyncio.create_task(srv.start_seo_reconciler_scheduler(0))
        await _until(lambda: bool(created), what="scheduler construction")
        sched = created[0]
        await sched.start_entered.wait()

        stop = asyncio.create_task(srv.stop_seo_reconciler_scheduler())
        for _ in range(10):
            await asyncio.sleep(0)
        sched.release_start.set()
        await asyncio.gather(start, stop, return_exceptions=True)
        return sched

    sched = _run(scenario())
    assert sched.stopped is True
    assert srv._seo_reconciler_scheduler is None
    assert srv._seo_reconciler_start_task is None


# ------------------------------------------- teardown abandonment (server.py)
def test_cancelled_startup_stops_the_scheduler_and_clears_the_reference(
    srv, lifecycle, caplog
):
    """A cancelled start() must leave no scheduler installed.

    This pins the guarantee that is actually demonstrable: after shutdown returns,
    the partially initialised scheduler has been stopped and the module reference is
    clear. An earlier version of this test also asserted that the teardown task was
    *tracked*; that mechanism was removed because no defect requiring it could be
    reproduced, so the assertion went with it rather than the other way round.
    """
    import logging

    lifecycle("cancel")
    created = lifecycle.created

    async def scenario():
        task = asyncio.create_task(srv.start_seo_reconciler_scheduler(0))
        srv._seo_reconciler_start_task = task
        await _until(lambda: bool(created), what="scheduler construction")
        sched = created[0]
        await sched.start_entered.wait()

        with caplog.at_level(logging.WARNING, logger="server"):
            await srv.stop_seo_reconciler_scheduler()
        return sched

    sched = _run(scenario())
    assert sched.stopped is True, "the partially initialised scheduler must be stopped"
    assert srv._seo_reconciler_scheduler is None
    assert srv._seo_reconciler_start_task is None


# ------------------------------------------------ nothing active after shutdown
def test_nothing_remains_active_after_shutdown(srv, lifecycle):
    created = lifecycle.created

    async def scenario():
        task = asyncio.create_task(srv.start_seo_reconciler_scheduler(0))
        srv._seo_reconciler_start_task = task
        await task
        await srv.stop_seo_reconciler_scheduler()
        # A late start attempt must be a no-op.
        await srv.start_seo_reconciler_scheduler(0)
        return len(created)

    count = _run(scenario())
    assert count == 1, "no scheduler may be created after shutdown"
    assert srv._seo_reconciler_scheduler is None
    assert srv._seo_reconciler_start_task is None
    assert srv._seo_reconciler_shutdown.is_set()


def test_shutdown_state_is_not_reset_by_a_late_start(srv, lifecycle):
    """The shutdown flag stays set even if the scheduler is disabled afterwards."""
    created = lifecycle.created

    async def scenario():
        await srv.stop_seo_reconciler_scheduler()
        srv._seo_reconciler_start_task = asyncio.create_task(
            srv.start_seo_reconciler_scheduler(0)
        )
        await srv._seo_reconciler_start_task
        return srv._seo_reconciler_shutdown.is_set()

    assert _run(scenario()) is True
    assert created == []
