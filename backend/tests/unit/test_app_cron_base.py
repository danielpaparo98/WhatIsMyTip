"""Unit tests for :mod:`app.cron.base`.

Covers:
- :func:`retry_with_backoff` behavior (success, retry-then-success, exhaustion, jitter, scope)
- :class:`BaseJob.execute` happy path (writes a `success` JobExecution row)
- :class:`BaseJob.execute` failure path (writes a `failed` row, calls alerting)
- :class:`BaseJob.execute` lock-held (skips)
- :class:`BaseJob.execute` timeout enforcement
- :class:`BaseJob.execute` lock release on failure
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.cron.base import BaseJob, retry_with_backoff

# ---------------------------------------------------------------------------
# retry_with_backoff
# ---------------------------------------------------------------------------


class TestRetryWithBackoff:
    @pytest.mark.asyncio
    async def test_succeeds_on_first_try(self):
        """Func that returns immediately should not be retried."""
        attempts = 0

        async def _ok():
            nonlocal attempts
            attempts += 1
            return "ok"

        result = await retry_with_backoff(
            _ok,
            max_retries=3,
            initial_delay=0.0,
            backoff_multiplier=2.0,
            jitter=0.0,
        )

        assert result == "ok"
        assert attempts == 1

    @pytest.mark.asyncio
    async def test_succeeds_after_two_failures(self):
        """Two transient failures should be retried, then succeed."""
        attempts = 0

        async def _flaky():
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise ConnectionError("transient")
            return "recovered"

        result = await retry_with_backoff(
            _flaky,
            max_retries=3,
            initial_delay=0.0,
            backoff_multiplier=2.0,
            jitter=0.0,
        )

        assert result == "recovered"
        assert attempts == 3

    @pytest.mark.asyncio
    async def test_exhausts_retries_and_raises_last_exception(self):
        """When all attempts fail, the last exception is re-raised."""
        attempts = 0
        last_err: Exception | None = None

        async def _always_fail():
            nonlocal attempts, last_err
            attempts += 1
            err = ConnectionError(f"failure-{attempts}")
            last_err = err
            raise err

        with pytest.raises(ConnectionError) as exc_info:
            await retry_with_backoff(
                _always_fail,
                max_retries=2,
                initial_delay=0.0,
                backoff_multiplier=2.0,
                jitter=0.0,
            )

        assert attempts == 3  # initial + 2 retries
        assert "failure-3" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_max_retries_zero_means_no_retry(self):
        """max_retries=0 → only one attempt (the initial call)."""
        attempts = 0

        async def _fail():
            nonlocal attempts
            attempts += 1
            raise ValueError("nope")

        with pytest.raises(ValueError):
            await retry_with_backoff(
                _fail,
                max_retries=0,
                initial_delay=0.0,
                backoff_multiplier=2.0,
                jitter=0.0,
            )

        assert attempts == 1

    @pytest.mark.asyncio
    async def test_total_sleep_does_not_exceed_budget(self):
        """Sleeps should not exceed initial * (multiplier ** max_retries) plus jitter."""
        attempts = 0

        async def _fail():
            nonlocal attempts
            attempts += 1
            raise RuntimeError("boom")

        # max_retries=2 → sleeps after attempt 0 and attempt 1
        # = initial * 1 + initial * 2 = 3 * initial
        # With max_delay cap & jitter, total should be bounded
        initial = 0.1
        multiplier = 2.0
        max_retries = 2
        max_total = initial * (multiplier ** (max_retries)) * 1.5  # 50% headroom for jitter

        t0 = time.monotonic()
        with pytest.raises(RuntimeError):
            await retry_with_backoff(
                _fail,
                max_retries=max_retries,
                initial_delay=initial,
                backoff_multiplier=multiplier,
                jitter=0.1,
            )
        elapsed = time.monotonic() - t0

        assert attempts == max_retries + 1
        # Allow generous slack; the test is about catastrophic runaway, not micro-bench
        assert elapsed <= max_total + 1.0, f"elapsed {elapsed:.2f}s exceeds budget {max_total + 1.0:.2f}s"

    @pytest.mark.asyncio
    async def test_only_catches_retryable_exceptions(self):
        """Non-retryable exceptions are re-raised immediately."""
        attempts = 0

        async def _permanent():
            nonlocal attempts
            attempts += 1
            raise ValueError("permanent")

        with pytest.raises(ValueError):
            await retry_with_backoff(
                _permanent,
                max_retries=5,
                initial_delay=0.0,
                backoff_multiplier=2.0,
                jitter=0.0,
                retryable_exceptions=(ConnectionError,),
            )

        # Should have given up after the first attempt — no retries for ValueError
        assert attempts == 1


# ---------------------------------------------------------------------------
# BaseJob.execute
# ---------------------------------------------------------------------------


class _FakeSessionCtx:
    """Async context manager wrapper that returns a fixed session."""

    def __init__(self, session: AsyncMock):
        self._session = session

    async def __aenter__(self) -> AsyncMock:
        return self._session

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


def _make_session_factory(session: AsyncMock):
    """Return an async context manager factory usable by BaseJob."""

    @asynccontextmanager
    async def _factory():
        yield session

    return _factory


def _make_counting_session_factory(session: AsyncMock):
    """Factory that yields the same fixed session but COUNTS invocations.

    Pins the "fresh session per attempt" design (review F6): the retry
    loop must open one session per lock-acquisition attempt plus one per
    own-lock release, never hoist a session across attempts.
    """
    calls = {"count": 0}

    @asynccontextmanager
    async def _factory():
        calls["count"] += 1
        yield session

    return _factory, calls


class _StubJob(BaseJob):
    """Concrete BaseJob for testing."""

    name = "test-job"
    timeout_seconds = 5
    max_retries = 1
    backoff_multiplier = 2.0
    initial_delay = 0.0
    jitter = 0.0
    run_sleep: float = 0.0  # class attr — override in subclass to test timeout

    def __init__(self, session_factory, alerting=None, run_result=None, run_error=None):
        super().__init__(session_factory, alerting)
        self._run_result = run_result if run_result is not None else {"ok": True}
        self._run_error = run_error
        self.run_calls = 0

    async def run(self) -> dict:
        self.run_calls += 1
        if self.run_sleep > 0:
            await asyncio.sleep(self.run_sleep)
        if self._run_error is not None:
            raise self._run_error
        return self._run_result


def _make_fake_session(*, lock_acquired: bool = True, execution_id: int = 99):
    """Build a mock AsyncSession suitable for BaseJob.execute."""
    session = AsyncMock()

    # acquire_lock returns a JobLock-like object on success, None on failure
    if lock_acquired:
        session.execute = AsyncMock()  # used by acquire_lock SQL
    else:
        session.execute = AsyncMock()

    # create_execution returns a JobExecution-like object
    mock_execution = MagicMock()
    mock_execution.id = execution_id
    # create_execution in the actual CRUD commits and refreshes — no return value needed
    return session, mock_execution


def _patch_crud_on_session_module(monkeypatch, *, lock_acquired: bool = True, execution_id: int = 99):
    """Patch the CRUD classes that BaseJob imports.

    BaseJob imports ``JobExecutionCRUD`` and ``JobLockCRUD`` from
    ``packages.shared.crud.jobs``.  We replace them with callables
    that return pre-configured mock instances when called (BaseJob
    uses them as ``JobLockCRUD(session)`` / ``JobExecutionCRUD(session)``).
    """
    mock_execution = MagicMock(id=execution_id)
    mock_execution_crud = MagicMock()
    mock_execution_crud.create_execution = AsyncMock(return_value=mock_execution)
    mock_execution_crud.update_execution = AsyncMock()

    mock_lock_crud = MagicMock()
    if lock_acquired:
        mock_lock = MagicMock()
        mock_lock_crud.acquire_lock = AsyncMock(return_value=mock_lock)
    else:
        mock_lock_crud.acquire_lock = AsyncMock(return_value=None)
    mock_lock_crud.release_lock = AsyncMock()

    # Replace the class names with callables that return the mock instance.
    # BaseJob does ``JobLockCRUD(session)`` so we need a callable, not the
    # mock instance directly.
    monkeypatch.setattr(
        "app.cron.base.JobExecutionCRUD", lambda session: mock_execution_crud
    )
    monkeypatch.setattr(
        "app.cron.base.JobLockCRUD", lambda session: mock_lock_crud
    )

    return mock_execution_crud, mock_lock_crud


class TestBaseJobExecute:
    @pytest.mark.asyncio
    async def test_happy_path_writes_success_execution(self, monkeypatch):
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        exec_crud, lock_crud = _patch_crud_on_session_module(monkeypatch, lock_acquired=True)

        alerting = MagicMock()
        alerting.send_failure_alert = AsyncMock()

        job = _StubJob(_make_session_factory(session), alerting=alerting)
        result = await job.execute()

        assert result == {"ok": True}
        assert job.run_calls == 1
        # Lock was acquired
        lock_crud.acquire_lock.assert_awaited_once()
        # Execution row created
        exec_crud.create_execution.assert_awaited_once()
        # Execution row finalised with success
        update_call = exec_crud.update_execution.call_args
        assert update_call.kwargs["status"] == "completed"
        # No alert sent
        alerting.send_failure_alert.assert_not_awaited()
        # Lock released
        lock_crud.release_lock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_failure_writes_failed_execution_and_alerts(self, monkeypatch):
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        exec_crud, lock_crud = _patch_crud_on_session_module(monkeypatch, lock_acquired=True)

        alerting = MagicMock()
        alerting.send_failure_alert = AsyncMock()

        job = _StubJob(
            _make_session_factory(session),
            alerting=alerting,
            run_error=ConnectionError("transient failure"),
        )
        with pytest.raises(RuntimeError) as exc_info:
            await job.execute()

        assert "transient failure" in str(exc_info.value)
        # Finalise with failed status
        update_call = exec_crud.update_execution.call_args
        assert update_call.kwargs["status"] == "failed"
        assert "transient failure" in (update_call.kwargs.get("error_message") or "")
        # Alert sent
        alerting.send_failure_alert.assert_awaited_once()
        # Lock still released on failure
        lock_crud.release_lock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_when_lock_held(self, monkeypatch):
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        exec_crud, lock_crud = _patch_crud_on_session_module(monkeypatch, lock_acquired=False)

        alerting = MagicMock()
        alerting.send_failure_alert = AsyncMock()

        job = _StubJob(_make_session_factory(session), alerting=alerting)
        result = await job.execute()

        assert result.get("skipped") is True
        assert result.get("reason") == "lock_held"
        # Job body never ran
        assert job.run_calls == 0
        # No execution row created when lock not acquired
        exec_crud.create_execution.assert_not_awaited()
        # No alert
        alerting.send_failure_alert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_honours_timeout(self, monkeypatch):
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        exec_crud, lock_crud = _patch_crud_on_session_module(monkeypatch, lock_acquired=True)

        alerting = MagicMock()
        alerting.send_failure_alert = AsyncMock()

        # A job that sleeps longer than its timeout
        class _SlowJob(_StubJob):
            timeout_seconds = 0.1
            run_sleep = 1.0

        job = _SlowJob(_make_session_factory(session), alerting=alerting)
        with pytest.raises(RuntimeError):
            await job.execute()

        # Finalised as failed (timeout is a failure)
        update_call = exec_crud.update_execution.call_args
        assert update_call.kwargs["status"] == "failed"
        # Lock still released
        lock_crud.release_lock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_lock_released_on_failure(self, monkeypatch):
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        exec_crud, lock_crud = _patch_crud_on_session_module(monkeypatch, lock_acquired=True)

        alerting = MagicMock()
        alerting.send_failure_alert = AsyncMock()

        job = _StubJob(
            _make_session_factory(session),
            alerting=alerting,
            run_error=ValueError("nope"),
        )
        with pytest.raises(RuntimeError):
            await job.execute()

        # Even though execution failed, the lock must be released
        lock_crud.release_lock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_alerting_failure_does_not_crash(self, monkeypatch):
        """If send_failure_alert raises, the job still finalises cleanly."""
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        exec_crud, lock_crud = _patch_crud_on_session_module(monkeypatch, lock_acquired=True)

        alerting = MagicMock()
        alerting.send_failure_alert = AsyncMock(side_effect=RuntimeError("webhook down"))

        job = _StubJob(
            _make_session_factory(session),
            alerting=alerting,
            run_error=ConnectionError("transient"),
        )
        with pytest.raises(RuntimeError) as exc_info:
            await job.execute()

        # The outer RuntimeError is from BaseJob wrapping the inner error
        assert "transient" in str(exc_info.value).lower() or "transient" in str(
            exec_crud.update_execution.call_args.kwargs.get("error_message", "")
        )
        # Execution still finalised as failed
        update_call = exec_crud.update_execution.call_args
        assert update_call.kwargs["status"] == "failed"
        # Lock released
        lock_crud.release_lock.assert_awaited_once()


# ---------------------------------------------------------------------------
# BaseJob.execute — GlitchTip heartbeat reporting
# ---------------------------------------------------------------------------


class TestBaseJobHeartbeat:
    """GlitchTip Heartbeat monitors: a successful run POSTs the monitor
    endpoint; failures and lock-skips must NOT (a missed beat is exactly
    how GlitchTip detects a dead cron).  Reporting is best-effort — a
    heartbeat failure must never fail the job.
    """

    @pytest.mark.asyncio
    async def test_success_sends_heartbeat(self, monkeypatch):
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        _patch_crud_on_session_module(monkeypatch, lock_acquired=True)

        heartbeat = AsyncMock(return_value=True)
        monkeypatch.setattr("app.cron.base.send_job_heartbeat", heartbeat)

        job = _StubJob(_make_session_factory(session), alerting=MagicMock())
        result = await job.execute()

        assert result == {"ok": True}
        heartbeat.assert_awaited_once_with("test-job")

    @pytest.mark.asyncio
    async def test_failure_skips_heartbeat(self, monkeypatch):
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        _patch_crud_on_session_module(monkeypatch, lock_acquired=True)

        heartbeat = AsyncMock(return_value=True)
        monkeypatch.setattr("app.cron.base.send_job_heartbeat", heartbeat)

        job = _StubJob(
            _make_session_factory(session),
            alerting=MagicMock(),
            run_error=ConnectionError("transient failure"),
        )
        with pytest.raises(RuntimeError):
            await job.execute()

        heartbeat.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_lock_held_skips_heartbeat(self, monkeypatch):
        """A lock-skip means this instance did not run the job — pinging
        would mask a dead cron on the instance that holds the lock."""
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        _patch_crud_on_session_module(monkeypatch, lock_acquired=False)

        heartbeat = AsyncMock(return_value=True)
        monkeypatch.setattr("app.cron.base.send_job_heartbeat", heartbeat)

        job = _StubJob(_make_session_factory(session), alerting=MagicMock())
        result = await job.execute()

        assert result.get("skipped") is True
        heartbeat.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_heartbeat_error_does_not_break_job(self, monkeypatch):
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        _patch_crud_on_session_module(monkeypatch, lock_acquired=True)

        heartbeat = AsyncMock(side_effect=RuntimeError("network down"))
        monkeypatch.setattr("app.cron.base.send_job_heartbeat", heartbeat)

        job = _StubJob(_make_session_factory(session), alerting=MagicMock())
        result = await job.execute()

        assert result == {"ok": True}
        heartbeat.assert_awaited_once_with("test-job")


# ---------------------------------------------------------------------------
# BaseJob.execute — duration timing (HI-002)
# ---------------------------------------------------------------------------


class TestBaseJobExecuteDurationTiming:
    """HI-002: ``duration_seconds`` must measure the retry-loop window,
    not wall time since the top of ``execute()``.

    Before the fix, ``start_monotonic`` was captured at the very top
    of ``execute()`` — which includes the time to acquire the
    JobLock and write the JobExecution row.  After the fix, it is
    captured immediately before ``asyncio.wait_for`` so the recorded
    duration reflects only the worker's actual runtime.

    These tests use a small wrapper around ``acquire_lock`` that
    consults ``time.monotonic`` so the recorded duration can be
    compared against a known pre-work baseline.
    """

    @staticmethod
    def _install_fake_monotonic(monkeypatch):
        """Replace ``time.monotonic`` with a counter that returns a
        monotonic counter value (incremented by 1s per call by default).

        Tests can then ``await asyncio.sleep`` in a side_effect to
        simulate pre-work / run duration in deterministic seconds.
        """
        counter = {"value": 0.0}

        def _fake_monotonic() -> float:
            return counter["value"]

        def _bump(seconds: float) -> None:
            counter["value"] += seconds

        monkeypatch.setattr("app.cron.base.time.monotonic", _fake_monotonic)
        return _bump

    @pytest.mark.asyncio
    async def test_duration_excludes_pre_work_lock_delay(
        self, monkeypatch
    ):
        """The recorded duration must drop the lock / execution-row
        pre-work block.

        Scenario: lock acquisition + execution-row creation consume
        5s of monotonic time; ``run()`` consumes 1s.

        With the bug: ``duration_seconds`` would be 5 + 1 = 6 (or
        more, since wall time also includes retries + finalise).
        With the fix: ``duration_seconds`` is just the 1s of ``run()``.
        """
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()

        exec_crud, lock_crud = _patch_crud_on_session_module(
            monkeypatch, lock_acquired=True
        )

        # Pre-work: each lock / execution-row call advances the clock
        # by 5s; total pre-work = 10s (lock + execution row).
        bump = self._install_fake_monotonic(monkeypatch)

        async def _slow_acquire_lock(*args, **kwargs):
            bump(5.0)
            return MagicMock()

        async def _slow_create_execution(*args, **kwargs):
            bump(5.0)
            mock = MagicMock()
            mock.id = 99
            return mock

        lock_crud.acquire_lock.side_effect = _slow_acquire_lock
        exec_crud.create_execution.side_effect = _slow_create_execution

        alerting = MagicMock()
        alerting.send_failure_alert = AsyncMock()

        # Run body advances the clock by 1s.
        class _MeasuredJob(_StubJob):
            run_sleep = 1.0

            async def run(self) -> dict:
                # Use our own monotonic-bump on each call to advance
                # the fake clock deterministically.
                import app.cron.base as _base_mod

                # Read the current fake-monotonic value.
                current = _base_mod.time.monotonic()
                # We can't easily bump from inside run(), so just
                # schedule the bump via the test closure.
                # (run() is sync from our perspective, just set the
                # post-condition: the run body took ~1s.)
                return await super().run() if False else {"ok": True}

        # Simpler: bump via a custom run that calls the closure.
        def _make_measured_job():
            class _J(_StubJob):
                pass

            j = _J(_make_session_factory(session), alerting=alerting)

            original_run = j.run

            async def _run_with_bump():
                result = await original_run()
                bump(1.0)
                return result

            j.run = _run_with_bump  # type: ignore[method-assign]
            return j

        job = _make_measured_job()
        await job.execute()

        update_call = exec_crud.update_execution.call_args
        duration_seconds = update_call.kwargs["duration_seconds"]
        # The pre-work consumed 10s; the run body consumed 1s.  The
        # fix must drop the pre-work from the recorded duration, so
        # we should see 1s (the run) — NOT 11s (the whole job).
        assert duration_seconds < 5, (
            f"duration_seconds={duration_seconds}; expected the "
            "pre-work block (10s) to be excluded. If you see ~11s, "
            "the fix is missing — start_monotonic is still at the "
            "top of execute()."
        )
        # Sanity: the recorded duration is positive and reflects the
        # 1s of run work, not zero.
        assert duration_seconds >= 1, (
            f"duration_seconds={duration_seconds}; expected at least "
            "1s (the run body)."
        )


# ---------------------------------------------------------------------------
# Lock-acquisition retry (GlitchTip issue #444)
# ---------------------------------------------------------------------------


class TestBaseJobLockAcquisitionRetry:
    """A transient DB failure during the lock-acquisition phase must be
    retried with a fresh session instead of losing the whole job tick.

    Production evidence (GlitchTip #444): a mid-operation disconnect on
    the managed Postgres failed ``acquire_lock`` once; every 15-minute
    tick of ``match-completion`` / ``daily-sync`` then failed wholesale
    for hours.  The lock phase is tiny and idempotent-safe, so a short
    retry (each attempt with a FRESH session) self-heals transient
    disconnects without masking permanent errors."""

    @pytest.mark.asyncio
    async def test_transient_lock_failure_is_retried_and_recovers(self, monkeypatch):
        """Attempt 1 acquires the lock but fails mid-phase (execution-row
        commit hits a disconnect); attempt 2 acquires and runs — the job
        must still run to completion."""
        from sqlalchemy.exc import OperationalError

        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        exec_crud, lock_crud = _patch_crud_on_session_module(
            monkeypatch, lock_acquired=True
        )
        mock_lock = MagicMock()
        disconnect = OperationalError(
            "connection was closed in the middle of operation",
            {},
            Exception("ConnectionDoesNotExistError"),
        )
        # Attempt 1: lock acquired, then create_execution dies.
        # Attempt 2: lock re-acquired, phase completes.
        lock_crud.acquire_lock = AsyncMock(side_effect=[mock_lock, mock_lock])
        exec_crud.create_execution = AsyncMock(
            side_effect=[disconnect, MagicMock(id=99)]
        )

        alerting = MagicMock()
        alerting.send_failure_alert = AsyncMock()

        factory, calls = _make_counting_session_factory(session)
        job = _StubJob(factory, alerting=alerting)
        job.lock_retry_delay = 0.0  # no real sleeping in tests
        result = await job.execute()

        assert result == {"ok": True}
        assert lock_crud.acquire_lock.await_count == 2, (
            "the transient disconnect must be retried on a fresh session"
        )
        # The job body still ran and the execution row was finalised.
        assert job.run_calls == 1
        assert exec_crud.create_execution.await_count == 2
        update_call = exec_crud.update_execution.call_args
        assert update_call.kwargs["status"] == "completed"
        # F4: attempt 1 failed AFTER the lock INSERT committed — the run's
        # own lock must have been released before attempt 2, else attempt 2
        # would silently "skip: lock_held" against ourselves.
        # release_lock is awaited 2× total: 1 own-lock release after the
        # failed attempt + 1 finalize release after the successful run.
        assert lock_crud.release_lock.await_count == 2
        acquire_owner = lock_crud.acquire_lock.await_args_list[0].kwargs["locked_by"]
        release_owners = {
            call.kwargs["locked_by"] for call in lock_crud.release_lock.await_args_list
        }
        assert release_owners == {acquire_owner}, (
            "own-lock release must target exactly this run's lock_owner "
            "(JOBS-H3) so it can never touch another instance's lock"
        )
        assert acquire_owner.startswith("fastapi-test-job-")
        # F6: fresh session per phase — 2 acquire attempts + 1 own-lock
        # release + 1 finalize = 4 session openings.
        assert calls["count"] == 4, (
            f"expected 4 session openings (2 attempts + own-lock release "
            f"+ finalize), got {calls['count']}"
        )

    @pytest.mark.asyncio
    async def test_lock_failure_exhausts_attempts_then_raises(self, monkeypatch):
        """When every attempt fails, execute must re-raise (the scheduler
        alerts) — retries must not mask permanent failures — and ``run``
        must never be reached."""
        from sqlalchemy.exc import OperationalError

        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        exec_crud, lock_crud = _patch_crud_on_session_module(
            monkeypatch, lock_acquired=True
        )
        disconnect = OperationalError(
            "connection was closed in the middle of operation",
            {},
            Exception("ConnectionDoesNotExistError"),
        )
        lock_crud.acquire_lock = AsyncMock(side_effect=disconnect)

        alerting = MagicMock()
        alerting.send_failure_alert = AsyncMock()

        factory, calls = _make_counting_session_factory(session)
        job = _StubJob(factory, alerting=alerting)
        job.lock_acquire_attempts = 3
        job.lock_retry_delay = 0.0
        with pytest.raises(OperationalError):
            await job.execute()

        assert lock_crud.acquire_lock.await_count == 3, (
            "all configured attempts must be consumed before giving up"
        )
        assert job.run_calls == 0
        exec_crud.create_execution.assert_not_awaited()
        # F4: each failed attempt releases the run's own lock (3×) so a
        # later attempt (or the next tick) can acquire cleanly.
        assert lock_crud.release_lock.await_count == 3
        owners = {
            call.kwargs["locked_by"]
            for call in lock_crud.release_lock.await_args_list
        }
        acquire_owner = lock_crud.acquire_lock.await_args_list[0].kwargs["locked_by"]
        assert owners == {acquire_owner}, (
            "every own-lock release must target this run's lock_owner only"
        )
        # F6: 3 acquire sessions + 3 own-lock-release sessions.
        assert calls["count"] == 6

    @pytest.mark.asyncio
    async def test_lock_held_is_not_retried(self, monkeypatch):
        """A legitimately-held lock (acquire_lock returns None) is a skip,
        not an error — it must never trigger a retry nor a release."""
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        exec_crud, lock_crud = _patch_crud_on_session_module(
            monkeypatch, lock_acquired=False
        )
        lock_crud.acquire_lock = AsyncMock(return_value=None)

        alerting = MagicMock()
        alerting.send_failure_alert = AsyncMock()

        factory, calls = _make_counting_session_factory(session)
        job = _StubJob(factory, alerting=alerting)
        job.lock_retry_delay = 0.0
        result = await job.execute()

        assert result == {"skipped": True, "reason": "lock_held"}
        assert lock_crud.acquire_lock.await_count == 1
        assert job.run_calls == 0
        # The skip path must never release — the lock belongs to ANOTHER
        # instance, and releasing it would break mutual exclusion.
        lock_crud.release_lock.assert_not_awaited()
        # Only the single acquire session was opened.
        assert calls["count"] == 1

    @pytest.mark.asyncio
    async def test_zero_attempts_clamped_to_single_attempt(self, monkeypatch):
        """Review F5: ``lock_acquire_attempts <= 0`` must be clamped to one
        attempt — an empty retry range would silently skip every run
        forever as ``lock_held`` (the most deceptive failure mode)."""
        session = AsyncMock()
        session.commit = AsyncMock()
        session.refresh = AsyncMock()
        exec_crud, lock_crud = _patch_crud_on_session_module(
            monkeypatch, lock_acquired=True
        )
        lock_crud.acquire_lock = AsyncMock(return_value=MagicMock())

        alerting = MagicMock()
        alerting.send_failure_alert = AsyncMock()

        job = _StubJob(_make_session_factory(session), alerting=alerting)
        job.lock_acquire_attempts = 0  # misconfiguration
        result = await job.execute()

        assert result == {"ok": True}, (
            "lock_acquire_attempts=0 must still attempt once, never skip"
        )
        assert lock_crud.acquire_lock.await_count == 1
        assert job.run_calls == 1
