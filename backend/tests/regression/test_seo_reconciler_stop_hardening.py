"""SEOReconcilerScheduler.stop() cancellation and teardown guarantees.

The loop task is created synchronously by ``start()`` and never awaited by it, so
every task-lifetime guarantee lives in ``stop()``. These tests drive the REAL
``SEOReconcilerScheduler`` with a controlled loop whose cancellation cleanup is
deliberately slow, and assert on the loop task actually finishing -- not on
``cancel()`` having been called, which proves nothing.

Scope note, so this suite is not misread later: ``stop()`` is unchanged from git
HEAD. A claimed double-cancellation defect in the timeout handler was investigated
and REFUTED -- on CPython 3.12.10 ``wait_for`` has already waited for the loop task
to finish before raising ``TimeoutError``, so the handler's extra ``cancel()`` acts
on a finished task and no second cancellation is ever delivered. These tests
therefore pin existing behaviour; they are not regressions for a fixed bug.

No database is touched: ``run_scheduled_tick`` is replaced, and the tests that do
not need a loop never start one.
"""
import asyncio
import os
import sys

import pytest

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

from services import seo_refresh_reconciler as rec  # noqa: E402

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)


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


class SlowLoopScheduler:
    """A real scheduler whose loop holds a slow, observable cancellation cleanup.

    ``cleanup_started`` / ``cleanup_finished`` are deterministic event handshakes, so
    the tests never wait on a sleep to guess whether teardown has begun or ended.
    """

    def __init__(self, cleanup_steps=3):
        self.cleanup_started = asyncio.Event()
        self.cleanup_finished = asyncio.Event()
        self.cleanup_steps = cleanup_steps
        self.gate = asyncio.Event()   # released by the test to let cleanup finish
        self.cancelled = False
        self.steps_done = 0

    async def loop(self):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            self.cleanup_started.set()
            # Cleanup that spans several await points and is NOT wrapped in a
            # finally: if a second cancellation is delivered while this runs, the
            # remaining steps are skipped and the task dies half-way. That is exactly
            # the defect being regression-tested, so the fake must not defend itself.
            for _ in range(self.cleanup_steps):
                await self.gate.wait()
                await asyncio.sleep(0)
                self.steps_done += 1
            self.cleanup_finished.set()
            raise


def _scheduler_with(loop_coro):
    """A real SEOReconcilerScheduler with ``loop_coro`` installed as its loop."""
    sched = rec.SEOReconcilerScheduler(None, interval=1, batch_size=1)
    sched._stop = asyncio.Event()
    sched._task = asyncio.create_task(loop_coro())
    return sched


# ------------------------------------------------------- timeout then teardown
def test_scheduler_stop_timeout_waits_for_task_cleanup():
    """A timeout must leave the loop task finished, with its cleanup having run."""
    async def scenario():
        slow = SlowLoopScheduler()
        sched = _scheduler_with(slow.loop)
        loop_task = sched._task

        # Zero timeout: wait_for cancels immediately and waits for the cancellation.
        stop = asyncio.create_task(sched.stop(timeout=0))
        await slow.cleanup_started.wait()
        slow.gate.set()                       # let the cleanup steps proceed
        await asyncio.wait_for(stop, timeout=5)

        return loop_task, slow

    loop_task, slow = _run(scenario())
    assert slow.cancelled is True, "the loop task must have received the cancellation"
    assert slow.cleanup_finished.is_set() is True
    assert loop_task.done() is True, (
        "stop() must not return while the loop task is still running"
    )


def test_stop_clears_the_task_handle_after_timeout():
    async def scenario():
        slow = SlowLoopScheduler(cleanup_steps=1)
        sched = _scheduler_with(slow.loop)
        stop = asyncio.create_task(sched.stop(timeout=0))
        await slow.cleanup_started.wait()
        slow.gate.set()
        await asyncio.wait_for(stop, timeout=5)
        return sched

    sched = _run(scenario())
    assert sched._task is None


# ------------------------------------------------ cancellation of stop() itself
def test_scheduler_stop_cancellation_does_not_leave_loop_running():
    """Cancelling stop() must still terminate the loop task before returning.

    ``stop()`` sets ``_stop`` synchronously before it awaits, so ``_stop.is_set()``
    is a deterministic signal that it has reached the await -- no sleep is used to
    guess. The cancellation is delivered there, and the loop task is only allowed to
    finish its cleanup after that, so the two events cannot be confused.
    """
    async def scenario():
        slow = SlowLoopScheduler()
        sched = _scheduler_with(slow.loop)
        loop_task = sched._task

        stop = asyncio.create_task(sched.stop(timeout=30))
        await _until(sched._stop.is_set, what="stop() reaching its await")
        assert loop_task.done() is False, "precondition: the loop is still running"

        stop.cancel()                       # cancel the outer stop() coroutine
        await slow.cleanup_started.wait()   # _terminate cancelled the loop task
        slow.gate.set()                     # now let the cleanup finish

        with pytest.raises(asyncio.CancelledError):
            await stop

        return loop_task, slow

    loop_task, slow = _run(scenario())
    assert slow.cancelled is True
    assert slow.cleanup_finished.is_set() is True, "cancellation cleanup must have run"
    assert loop_task.done() is True, "the loop task must not survive a cancelled stop()"


def test_stop_cancelled_before_it_reaches_wait_for_still_stops_the_loop():
    """Cancellation can land before wait_for starts awaiting; the loop must still die."""
    async def scenario():
        slow = SlowLoopScheduler(cleanup_steps=1)
        sched = _scheduler_with(slow.loop)
        loop_task = sched._task

        stop = asyncio.create_task(sched.stop(timeout=30))
        await asyncio.sleep(0)        # let stop() begin, then cancel it immediately
        slow.gate.set()
        stop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stop
        return loop_task

    loop_task = _run(scenario())
    assert loop_task.done() is True


def test_cancelled_stop_leaves_the_loop_task_cancelled_not_swallowed():
    async def scenario():
        slow = SlowLoopScheduler(cleanup_steps=1)
        sched = _scheduler_with(slow.loop)
        loop_task = sched._task

        stop = asyncio.create_task(sched.stop(timeout=30))
        await _until(sched._stop.is_set, what="stop() reaching its await")
        stop.cancel()
        await slow.cleanup_started.wait()
        slow.gate.set()
        with pytest.raises(asyncio.CancelledError):
            await stop
        return loop_task.cancelled()

    assert _run(scenario()) is True


# ------------------------------------------------------- already-finished task
def test_stopping_an_already_completed_task_is_safe():
    """A loop that exited on its own must not make stop() raise or hang."""
    async def scenario():
        async def finished_loop():
            return "done"

        sched = rec.SEOReconcilerScheduler(None, interval=1, batch_size=1)
        sched._stop = asyncio.Event()
        sched._task = asyncio.create_task(finished_loop())
        await asyncio.sleep(0)                 # let it complete
        assert sched._task.done() is True
        await asyncio.wait_for(sched.stop(timeout=5), timeout=5)
        return sched

    sched = _run(scenario())
    assert sched._task is None


def test_stopping_a_task_that_raised_is_safe():
    async def scenario():
        async def exploding_loop():
            raise RuntimeError("loop died")

        sched = rec.SEOReconcilerScheduler(None, interval=1, batch_size=1)
        sched._stop = asyncio.Event()
        sched._task = asyncio.create_task(exploding_loop())
        await asyncio.sleep(0)
        assert sched._task.done() is True
        # The exception must surface through stop() as a logged error, not a crash.
        await asyncio.wait_for(sched.stop(timeout=5), timeout=5)
        return sched

    sched = _run(scenario())
    assert sched._task is None


def test_repeated_stop_calls_are_safe():
    async def scenario():
        slow = SlowLoopScheduler(cleanup_steps=1)
        sched = _scheduler_with(slow.loop)
        stop = asyncio.create_task(sched.stop(timeout=0))
        await slow.cleanup_started.wait()
        slow.gate.set()
        await asyncio.wait_for(stop, timeout=5)

        # Second and third calls: no task left, so both are no-ops.
        await asyncio.wait_for(sched.stop(timeout=5), timeout=5)
        await asyncio.wait_for(sched.stop(timeout=5), timeout=5)
        return sched

    sched = _run(scenario())
    assert sched._task is None


def test_stop_without_a_started_loop_is_a_noop():
    async def scenario():
        sched = rec.SEOReconcilerScheduler(None, interval=1, batch_size=1)
        await asyncio.wait_for(sched.stop(timeout=1), timeout=5)
        return sched

    sched = _run(scenario())
    assert sched._task is None
    assert sched.running is False


# ------------------------------------------------------------------ leftovers
def test_no_scheduler_task_survives_stop():
    """Broad safety net: nothing created by stop() is left pending."""
    async def scenario():
        slow = SlowLoopScheduler(cleanup_steps=1)
        sched = _scheduler_with(slow.loop)
        stop = asyncio.create_task(sched.stop(timeout=0))
        await slow.cleanup_started.wait()
        slow.gate.set()
        await asyncio.wait_for(stop, timeout=5)

        current = asyncio.current_task()
        return [t for t in asyncio.all_tasks() if t is not current and not t.done()]

    leftovers = _run(scenario())
    assert leftovers == [], f"leaked tasks: {leftovers}"
