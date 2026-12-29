"""SEO reconciler configuration and lifecycle hardening (no collection writes).

Pins the operator-facing contract of the scheduler switches and the start/stop
lifecycle that keeps exactly one scheduler alive per application lifecycle:

* ``SEO_RECONCILER_ENABLED`` is ON unless explicitly disabled, and an unrecognised
  value warns and stays ON (a typo must never silently stop version migration).
* ``SEO_RECONCILER_INTERVAL_SECONDS`` must be > 0, default 300.
* ``SEO_RECONCILER_BATCH_SIZE`` must be 1..200, default 200.
* An invalid value is reported and the scheduler is NOT started.
* The delayed startup task is tracked, a second start is a no-op, and shutdown
  cancels the task and stops the scheduler so nothing is left running.

``server`` is imported with the disposable-DB environment so its module-level Motor
client never points at production. The scheduler class is replaced by a recording
stub, so no tick runs and nothing is written.
"""
import asyncio
import logging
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
    # server.py builds its Motor client at import time from MONGO_URL/DB_NAME.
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
def fake_scheduler(srv, monkeypatch):
    """Replace the real scheduler class with a recorder; no loop, no database."""
    from services import seo_refresh_reconciler as rec

    started = []

    class RecordingScheduler:
        def __init__(self, db, *, interval, batch_size, **kw):
            self.db = db
            self.interval = interval
            self.batch_size = batch_size
            self.started = False
            self.stopped = False
            started.append(self)

        async def start(self):
            self.started = True

        async def stop(self, timeout=10.0):
            self.stopped = True

    monkeypatch.setattr(rec, "SEOReconcilerScheduler", RecordingScheduler)

    # Reset BEFORE the test too, not only after. Another module that drove a
    # TestClient has already run this app's shutdown event, which sets the
    # module-level shutdown flag permanently; `start_seo_reconciler_scheduler`
    # would then correctly refuse to start and the test would fail for a reason
    # unrelated to the code under test.
    srv._seo_reconciler_scheduler = None
    srv._seo_reconciler_start_task = None
    srv._seo_reconciler_lifecycle_lock = None
    srv._seo_reconciler_shutdown = None

    yield started

    # Never leave module state pointing at a stub across tests. The lifecycle lock and
    # shutdown event are rebuilt per test so one test's shutdown flag (or a lock
    # acquired on a now-closed loop) cannot leak into the next.
    srv._seo_reconciler_scheduler = None
    srv._seo_reconciler_start_task = None
    srv._seo_reconciler_lifecycle_lock = None
    srv._seo_reconciler_shutdown = None


def _settings(srv, **env):
    return srv.seo_reconciler_settings(dict(env))


def _run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------- enabled
def test_reconciler_enabled_by_default(srv):
    enabled, interval, batch, note = _settings(srv)
    assert enabled is True
    assert interval == 300.0
    assert batch == 200
    assert note is None


def test_blank_value_falls_back_to_enabled(srv):
    assert _settings(srv, SEO_RECONCILER_ENABLED="   ")[0] is True


@pytest.mark.parametrize("raw", ["false", "FALSE", "0", "no", "off", " Off "])
def test_explicit_disable_values_disable_the_scheduler(srv, raw):
    enabled, interval, batch, note = _settings(srv, SEO_RECONCILER_ENABLED=raw)
    assert enabled is False
    assert note is None
    # A disable value must not stop the other settings from being validated.
    assert (interval, batch) == (300.0, 200)


@pytest.mark.parametrize("raw", ["true", "TRUE", "1", "yes", "on", " On "])
def test_accepted_enable_values_enable_the_scheduler(srv, raw):
    enabled, _, _, note = _settings(srv, SEO_RECONCILER_ENABLED=raw)
    assert enabled is True
    assert note is None


@pytest.mark.parametrize("raw", ["maybe", "ture", "2", "disabled", "-1"])
def test_unknown_enable_value_warns_and_stays_enabled(srv, raw):
    enabled, _, _, note = _settings(srv, SEO_RECONCILER_ENABLED=raw)
    assert enabled is True, "a typo must never silently switch version migration off"
    assert note and "not recognised" in note


# --------------------------------------------------------------- interval/batch
def test_interval_defaults_to_300(srv):
    assert _settings(srv)[1] == 300.0


@pytest.mark.parametrize("raw,expected", [("1", 1.0), ("900", 900.0), ("0.5", 0.5)])
def test_valid_interval_is_accepted(srv, raw, expected):
    assert _settings(srv, SEO_RECONCILER_INTERVAL_SECONDS=raw)[1] == expected


@pytest.mark.parametrize("raw", ["0", "0.0", "-1", "-0.5"])
def test_non_positive_interval_is_rejected(srv, raw):
    with pytest.raises(srv.SEOReconcilerConfigError) as exc:
        _settings(srv, SEO_RECONCILER_INTERVAL_SECONDS=raw)
    assert "SEO_RECONCILER_INTERVAL_SECONDS" in str(exc.value)
    assert "greater than 0" in str(exc.value)


def test_blank_interval_uses_the_default(srv):
    assert _settings(srv, SEO_RECONCILER_INTERVAL_SECONDS="  ")[1] == 300.0


@pytest.mark.parametrize("raw", ["inf", "-inf", "nan"])
def test_non_finite_interval_is_rejected(srv, raw):
    """``inf``/``nan`` parse as floats but would never tick sensibly."""
    with pytest.raises(srv.SEOReconcilerConfigError):
        _settings(srv, SEO_RECONCILER_INTERVAL_SECONDS=raw)


@pytest.mark.parametrize("raw", ["abc", "12x"])
def test_non_numeric_interval_is_rejected(srv, raw):
    with pytest.raises(srv.SEOReconcilerConfigError):
        _settings(srv, SEO_RECONCILER_INTERVAL_SECONDS=raw)


def test_batch_defaults_to_200(srv):
    assert _settings(srv)[2] == 200


@pytest.mark.parametrize("raw", ["1", "200"])
def test_batch_boundaries_are_accepted(srv, raw):
    assert _settings(srv, SEO_RECONCILER_BATCH_SIZE=raw)[2] == int(raw)


@pytest.mark.parametrize("raw", ["0", "-1", "201", "1000", "5000"])
def test_batch_outside_1_to_200_is_rejected(srv, raw):
    with pytest.raises(srv.SEOReconcilerConfigError) as exc:
        _settings(srv, SEO_RECONCILER_BATCH_SIZE=raw)
    assert "SEO_RECONCILER_BATCH_SIZE" in str(exc.value)


def test_non_integer_batch_is_rejected(srv):
    with pytest.raises(srv.SEOReconcilerConfigError):
        _settings(srv, SEO_RECONCILER_BATCH_SIZE="2.5")


# ------------------------------------------------------------------ lifecycle
def test_start_uses_validated_settings(srv, fake_scheduler, monkeypatch):
    monkeypatch.setenv("SEO_RECONCILER_ENABLED", "yes")
    monkeypatch.setenv("SEO_RECONCILER_INTERVAL_SECONDS", "45")
    monkeypatch.setenv("SEO_RECONCILER_BATCH_SIZE", "7")

    _run(srv.start_seo_reconciler_scheduler(0))

    assert len(fake_scheduler) == 1
    sched = fake_scheduler[0]
    assert sched.started is True
    assert (sched.interval, sched.batch_size) == (45.0, 7)
    assert srv._seo_reconciler_scheduler is sched


def test_disabled_scheduler_is_not_started(srv, fake_scheduler, monkeypatch):
    monkeypatch.setenv("SEO_RECONCILER_ENABLED", "off")

    _run(srv.start_seo_reconciler_scheduler(0))

    assert fake_scheduler == []
    assert srv._seo_reconciler_scheduler is None


def test_invalid_batch_does_not_start_a_misconfigured_scheduler(
    srv, fake_scheduler, monkeypatch, caplog
):
    monkeypatch.setenv("SEO_RECONCILER_ENABLED", "true")
    monkeypatch.setenv("SEO_RECONCILER_BATCH_SIZE", "500")

    with caplog.at_level(logging.ERROR, logger="server"):
        _run(srv.start_seo_reconciler_scheduler(0))

    assert fake_scheduler == [], "an invalid batch size must not start the scheduler"
    assert srv._seo_reconciler_scheduler is None
    assert any("SEO_RECONCILER_BATCH_SIZE" in r.getMessage() for r in caplog.records)


def test_invalid_interval_does_not_start_a_misconfigured_scheduler(
    srv, fake_scheduler, monkeypatch, caplog
):
    monkeypatch.setenv("SEO_RECONCILER_ENABLED", "true")
    monkeypatch.setenv("SEO_RECONCILER_INTERVAL_SECONDS", "0")

    with caplog.at_level(logging.ERROR, logger="server"):
        _run(srv.start_seo_reconciler_scheduler(0))

    assert fake_scheduler == []
    assert any(
        "SEO_RECONCILER_INTERVAL_SECONDS" in r.getMessage() for r in caplog.records
    )


def test_unknown_enable_value_logs_a_warning_at_startup(
    srv, fake_scheduler, monkeypatch, caplog
):
    monkeypatch.setenv("SEO_RECONCILER_ENABLED", "ture")

    with caplog.at_level(logging.WARNING, logger="server"):
        _run(srv.start_seo_reconciler_scheduler(0))

    assert len(fake_scheduler) == 1, "an unknown value stays enabled"
    assert any("not recognised" in r.getMessage() for r in caplog.records)


def test_scheduler_is_not_started_twice(srv, fake_scheduler, monkeypatch):
    monkeypatch.setenv("SEO_RECONCILER_ENABLED", "true")
    srv._seo_reconciler_lifecycle_lock = None
    srv._seo_reconciler_shutdown = None

    async def scenario():
        await srv.start_seo_reconciler_scheduler(0)
        first = srv._seo_reconciler_scheduler
        await srv.start_seo_reconciler_scheduler(0)
        return first, srv._seo_reconciler_scheduler

    first, second = _run(scenario())
    assert len(fake_scheduler) == 1, "one scheduler per application lifecycle"
    assert first is second


def test_concurrent_starts_create_one_scheduler(srv, fake_scheduler, monkeypatch):
    monkeypatch.setenv("SEO_RECONCILER_ENABLED", "true")

    async def scenario():
        await asyncio.gather(
            srv.start_seo_reconciler_scheduler(0),
            srv.start_seo_reconciler_scheduler(0),
        )
        return srv._seo_reconciler_scheduler

    _run(scenario())
    assert len(fake_scheduler) == 1


def test_shutdown_cancels_the_tracked_start_task(srv, fake_scheduler, monkeypatch):
    """The startup task is owned by the module, so shutdown can cancel it."""
    monkeypatch.setenv("SEO_RECONCILER_ENABLED", "true")

    async def scenario():
        # A long delay stands in for the real 8s delay: shutdown must cancel it
        # instead of waiting, and no scheduler may start afterwards.
        task = asyncio.create_task(srv.start_seo_reconciler_scheduler(30))
        srv._seo_reconciler_start_task = task
        await asyncio.sleep(0)  # let the task reach its sleep

        started_before = len(fake_scheduler)
        await srv.stop_seo_reconciler_scheduler()
        await asyncio.sleep(0)

        return task.cancelled(), started_before, len(fake_scheduler)

    cancelled, started_before, started_after = _run(scenario())
    assert cancelled is True, "the delayed start task must be cancelled by shutdown"
    assert started_before == 0
    assert started_after == 0, "no scheduler may start after shutdown"
    assert srv._seo_reconciler_scheduler is None
    assert srv._seo_reconciler_start_task is None


def test_shutdown_stops_the_running_scheduler_and_leaves_nothing_behind(
    srv, fake_scheduler, monkeypatch
):
    monkeypatch.setenv("SEO_RECONCILER_ENABLED", "true")

    async def scenario():
        await srv.start_seo_reconciler_scheduler(0)
        sched = srv._seo_reconciler_scheduler
        await srv.stop_seo_reconciler_scheduler()
        # A second stop is a no-op, not an error.
        await srv.stop_seo_reconciler_scheduler()
        return sched

    sched = _run(scenario())
    assert sched is not None and sched.stopped is True
    assert srv._seo_reconciler_scheduler is None
    assert srv._seo_reconciler_start_task is None


def test_shutdown_with_no_scheduler_is_safe(srv):
    srv._seo_reconciler_scheduler = None
    srv._seo_reconciler_start_task = None
    srv._seo_reconciler_lifecycle_lock = None
    srv._seo_reconciler_shutdown = None
    _run(srv.stop_seo_reconciler_scheduler())
    assert srv._seo_reconciler_scheduler is None
    # The lifecycle is now closed for good within this lifecycle.
    assert srv._seo_reconciler_shutdown.is_set()


# ------------------------------------------------------------- observability
def test_runtime_status_reports_enabled_configuration(srv, monkeypatch):
    """The admin health route must be able to show the resolved configuration.

    A scheduler that did not start is otherwise only a log line. The status helper
    is what makes "disabled", "misconfigured" and "running" distinguishable without
    reading backend logs.

    The database is injected rather than read from the module, so this test does not
    depend on another module having left ``server.db`` connected (the same fragility
    that makes the start/stop tests order-dependent).
    """
    from bson import ObjectId

    cursor_id = ObjectId()

    class _Cursor:
        async def find_one(self, *a, **kw):
            return {"_id": "product_reconcile", "afterId": cursor_id}

    class InjectedDb:
        def __getitem__(self, name):
            return _Cursor()

        def __getattr__(self, name):
            return _Cursor()

    monkeypatch.setattr(srv, "db", InjectedDb(), raising=False)
    monkeypatch.delenv("SEO_RECONCILER_ENABLED", raising=False)
    monkeypatch.delenv("SEO_RECONCILER_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("SEO_RECONCILER_BATCH_SIZE", raising=False)

    status = asyncio.run(srv.seo_reconciler_runtime_status())

    assert status["configError"] is None
    assert status["enabled"] is True, "unset must mean enabled"
    assert status["intervalSeconds"] == srv.SEO_RECONCILER_DEFAULT_INTERVAL
    assert status["batchSize"] == srv.SEO_RECONCILER_DEFAULT_BATCH
    assert status["cursorPresent"] is True
    assert status["cursorAfterId"] == str(cursor_id)
    assert status["running"] in (True, False)
    assert status["startTaskPending"] in (True, False)


def test_runtime_status_surfaces_a_config_error_instead_of_hiding_it(srv, monkeypatch):
    """A bad environment value must be visible through the status, not only a log."""
    monkeypatch.setenv("SEO_RECONCILER_BATCH_SIZE", "5000")

    async def scenario():
        return await srv.seo_reconciler_runtime_status()

    status = asyncio.run(scenario())
    assert status["configError"], "a rejected batch size must be reported"
    assert "SEO_RECONCILER_BATCH_SIZE" in status["configError"]
    assert status["running"] is False


def test_runtime_status_on_a_broken_cursor_does_not_raise(srv, monkeypatch):
    """A cursor read failure must degrade to a field, never break the health route."""
    class _BrokenCollection:
        async def find_one(self, *a, **kw):
            raise RuntimeError("cursor unreadable")

    class BrokenDb:
        def __getitem__(self, name):
            return _BrokenCollection()

        def __getattr__(self, name):
            return _BrokenCollection()

    monkeypatch.setattr(srv, "db", BrokenDb(), raising=False)

    status = asyncio.run(srv.seo_reconciler_runtime_status())
    assert status["cursorError"] == "RuntimeError"
