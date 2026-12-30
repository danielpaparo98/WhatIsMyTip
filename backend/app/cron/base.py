"""Base class and shared helpers for in-process cron jobs.

Phase 3 of the FastAPI reimplementation ported the historical
``BaseJob`` / ``retry_with_backoff`` machinery that was lost during the
FaaS migration.  See ``docs/BACKEND-FAAS-CODE-REVIEW.md`` §3.11 and
``docs/FULL-REVIEW.md`` for the original design notes.

Public API:
    - :class:`BaseJob` — abstract base for cron jobs.
    - :func:`retry_with_backoff` — re-exported from
      :mod:`packages.shared.exceptions` so callers can ``from
      app.cron.base import retry_with_backoff`` without reaching into
      the shared package directly.
"""

from __future__ import annotations

import asyncio
import os
import socket
import time
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Optional

from packages.shared.alerting import AlertingService
from packages.shared.crud.jobs import JobExecutionCRUD, JobLockCRUD

# Re-export so tests and BaseJob subclasses can import retry_with_backoff
# from a single, app-level location.
from packages.shared.exceptions import (
    classify_error,
    retry_with_backoff,  # noqa: F401
)
from packages.shared.logger import generate_execution_id, get_logger
from packages.shared.monitoring import send_job_heartbeat

logger = get_logger(__name__)

#: Extra seconds added on top of ``timeout_seconds`` when requesting the
#: advisory-lock TTL.  The lock must outlive the job's own
#: ``asyncio.wait_for`` timeout — otherwise the lock expires while the
#: job is still legitimately running and a second instance (or the next
#: scheduler tick) can start the same job concurrently (JOBS-H2).
LOCK_TTL_BUFFER_SECONDS = 60


def _make_lock_owner(job_name: str) -> str:
    """Build a lock-ownership string that is unique per process AND per run.

    The historical constant ``"fastapi-{name}"`` was identical on every
    replica: after a TTL expiry, instance B could acquire the lock with
    the same ``locked_by`` and instance A's ``release_lock`` (matching on
    ``job_name AND locked_by``) would delete **B's** lock (JOBS-H3).
    Uniqueness per run closes that hole — a release can now only ever
    target the exact lock this run acquired.
    """
    host = socket.gethostname()
    token = uuid.uuid4().hex[:8]
    owner = f"fastapi-{job_name}-{host}-{os.getpid()}-{token}"
    # JobLock.locked_by is String(100) — truncate defensively so a very
    # long hostname/job name can never fail the INSERT.
    return owner[:100]


class BaseJob(ABC):
    """Abstract cron job. Subclasses implement :meth:`run`.

    The :meth:`execute` wrapper handles:

    1. Generating a unique ``execution_id`` for correlation in logs.
    2. Acquiring a :class:`JobLock` (DB row with ``expires_at``); the
       job is skipped if another instance is already running.  Transient
       DB failures during acquisition are retried on a fresh session
       (``lock_acquire_attempts``) so one disconnect doesn't lose the
       whole tick (GlitchTip #444).
    3. Writing a :class:`JobExecution` row in ``running`` state.
    4. Calling :func:`retry_with_backoff` around :meth:`run` with
       ``max_retries`` and exponential backoff + jitter.
    5. Enforcing an ``asyncio`` timeout via
       :func:`asyncio.wait_for` so a stuck job cannot block the
       scheduler forever.
    6. Sending a webhook alert via :class:`AlertingService` on final
       failure.
    7. Finalising the :class:`JobExecution` row (``completed`` /
       ``failed``) and releasing the :class:`JobLock` — *always*, even
       on failure.

    Class attributes are overridden by subclasses to customise the
    schedule, timeout, and retry behaviour.
    """

    name: str = "base"
    timeout_seconds: int = 300
    max_retries: int = 3
    backoff_multiplier: float = 2.0
    initial_delay: float = 1.0
    jitter: float = 0.1

    #: Attempts for the lock-acquisition phase (acquire + execution row).
    #: A transient DB failure there — e.g. a mid-operation disconnect on
    #: managed Postgres (GlitchTip #444) — used to lose the whole job
    #: tick.  Each attempt uses a FRESH session, so a poisoned session
    #: from a failed attempt can never leak into the next one.
    lock_acquire_attempts: int = 3
    #: Base delay (seconds) between lock-acquisition attempts, multiplied
    #: by the attempt number (1→2 s, 2→4 s with the default 2.0).
    lock_retry_delay: float = 2.0

    def __init__(
        self,
        session_factory: Any,
        alerting: Optional[AlertingService] = None,
    ) -> None:
        """Initialise the job.

        Args:
            session_factory: A zero-argument callable that returns an
                async context manager wrapping an :class:`AsyncSession`.
                This is normally ``packages.shared.db.get_session``.
            alerting: Optional :class:`AlertingService` instance. If
                omitted, a default is instantiated (reads webhook
                settings from :mod:`packages.shared.config`).
        """
        self._session_factory = session_factory
        self._alerting = alerting or AlertingService()

    @abstractmethod
    async def run(self) -> dict:
        """Execute the job. Return a JSON-serialisable result dict.

        Subclasses do their actual work here.  The base class wraps
        this in locking, retry, timeout, alerting, and execution-row
        bookkeeping.
        """
        raise NotImplementedError

    async def _acquire_lock_and_start_execution(self, lock_owner: str) -> Optional[int]:
        """Acquire the job lock and write the initial execution row.

        Opens ONE FRESH session per call — callers may retry this method
        after a transient DB failure, and a session poisoned by a
        previous attempt (e.g. left pending-rollback after a disconnect)
        must never leak into the next one.

        Returns:
            The execution PK, or ``None`` if the lock is held by another
            instance (the caller should skip the run).

        Raises:
            Exception: any DB failure propagates to the caller, which
                retries with backoff before giving up.
        """
        async with self._session_factory() as session:
            lock_crud = JobLockCRUD(session)
            execution_crud = JobExecutionCRUD(session)

            lock = await lock_crud.acquire_lock(
                job_name=self.name,
                locked_by=lock_owner,
                # TTL must cover the job's own timeout, plus a small
                # buffer, so the lock never expires mid-run (JOBS-H2).
                expires_seconds=self.timeout_seconds + LOCK_TTL_BUFFER_SECONDS,
            )
            if lock is None:
                return None

            execution = await execution_crud.create_execution(
                job_name=self.name,
                status="running",
            )
            await session.commit()
            return execution.id

    async def execute(self) -> dict:
        """Top-level entry point. Wraps :meth:`run` in the full cron lifecycle.

        Returns:
            The result dict from :meth:`run` on success, or
            ``{"skipped": True, "reason": "lock_held"}`` if another
            instance is already running.

        Raises:
            RuntimeError: When the job fails after all retries (the
                original exception is wrapped so the scheduler sees a
                non-:class:`PermanentJobError` failure as a hard error
                and triggers a webhook alert).
        """
        execution_id = generate_execution_id()
        result: dict = {}
        error_message: Optional[str] = None
        status: str = "running"
        execution_pk: Optional[int] = None
        # Unique per run — release must target exactly the lock this run
        # acquired, never another replica's (JOBS-H3).
        lock_owner = _make_lock_owner(self.name)

        # ----- 1. Acquire lock and write execution row (with retry) -----
        #
        # Transient DB failures here (mid-operation disconnects — GlitchTip
        # #444) must not lose the whole tick: retry with a short delay,
        # each attempt on a FRESH session.  A permanently-held lock (None)
        # is a skip, not an error, and is never retried.
        #
        # ``max(1, ...)`` clamps a misconfigured ``lock_acquire_attempts <= 0``
        # to a single attempt — an empty range would silently skip every run
        # forever as ``lock_held`` (review F4/F5).
        attempts = max(1, self.lock_acquire_attempts)
        for attempt in range(1, attempts + 1):
            try:
                execution_pk = await self._acquire_lock_and_start_execution(lock_owner)
                break
            except Exception as exc:  # noqa: BLE001
                # A failure AFTER the lock INSERT committed (e.g. the
                # execution-row commit hit a disconnect) leaves THIS run's
                # own lock in place.  Without releasing it, the next
                # attempt can never re-acquire (expires_at is still in the
                # future) and would silently "skip: lock_held" against
                # ourselves.  Best-effort release of our own lock first —
                # safe because lock_owner is unique per run (JOBS-H3), so
                # release can never touch another instance's lock; a
                # commit that never happened simply finds no row.
                try:
                    async with self._session_factory() as session:
                        await JobLockCRUD(session).release_lock(
                            job_name=self.name, locked_by=lock_owner
                        )
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "job %s own-lock release after failed attempt failed",
                        self.name,
                        exc_info=True,
                    )
                if attempt >= attempts:
                    logger.exception(
                        "job %s failed to acquire lock or create execution "
                        "after %d attempts: %r",
                        self.name,
                        attempts,
                        exc,
                        extra={"job_name": self.name, "execution_id": execution_id},
                    )
                    # If we couldn't even acquire a lock, there's nothing
                    # to alert about (the infrastructure is down) — let
                    # the caller decide.
                    raise
                logger.warning(
                    "job %s lock-acquisition attempt %d/%d failed, retrying: %r",
                    self.name,
                    attempt,
                    attempts,
                    exc,
                    extra={"job_name": self.name, "execution_id": execution_id},
                )
                await asyncio.sleep(self.lock_retry_delay * attempt)

        if execution_pk is None:
            logger.info(
                "job %s skipped: lock held by another instance",
                self.name,
                extra={"job_name": self.name, "execution_id": execution_id},
            )
            return {"skipped": True, "reason": "lock_held"}

        # ----- 2. Run with retry + timeout -----
        #
        # ``start_monotonic`` is captured HERE (immediately before the
        # ``asyncio.wait_for`` call) so that ``duration_seconds`` only
        # covers the actual run window.  Previously it was captured at
        # the top of ``execute()`` and included the lock-acquisition
        # + execution-row-write overhead, which made the recorded
        # duration misleadingly large under DB contention.
        start_monotonic = time.monotonic()
        try:
            result = await asyncio.wait_for(
                retry_with_backoff(
                    self.run,
                    max_retries=self.max_retries,
                    initial_delay=self.initial_delay,
                    backoff_multiplier=self.backoff_multiplier,
                    jitter=self.jitter,
                ),
                timeout=self.timeout_seconds,
            )
            status = "completed"
        except asyncio.TimeoutError:
            error_message = (
                f"TimeoutError: job exceeded {self.timeout_seconds}s timeout"
            )
            status = "failed"
            logger.error(
                "job %s timed out after %ss",
                self.name,
                self.timeout_seconds,
                extra={"job_name": self.name, "execution_id": execution_id},
            )
            try:
                await self._alerting.send_timeout_alert(
                    job_name=self.name,
                    elapsed_seconds=float(self.timeout_seconds),
                    remaining_work="job killed by timeout",
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "job %s failed to send timeout alert", self.name
                )
        except Exception as exc:
            error_message = repr(exc)
            status = "failed"
            error_type = classify_error(exc)
            logger.exception(
                "job %s failed: %r", self.name, exc,
                extra={
                    "job_name": self.name,
                    "execution_id": execution_id,
                    "error_type": type(error_type).__name__,
                },
            )
            try:
                await self._alerting.send_failure_alert(
                    job_name=self.name,
                    error=error_message,
                    execution_id=execution_id,
                    duration_seconds=time.monotonic() - start_monotonic,
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "job %s failed to send failure alert", self.name
                )

        # ----- 3. Finalise execution row and release lock -----
        duration_ms = int((time.monotonic() - start_monotonic) * 1000)
        try:
            async with self._session_factory() as session:
                execution_crud = JobExecutionCRUD(session)
                if execution_pk is not None:
                    await execution_crud.update_execution(
                        execution_pk,
                        status=status,
                        completed_at=datetime.now(timezone.utc),
                        duration_seconds=duration_ms // 1000,
                        error_message=error_message,
                        result_summary=str(result) if status == "completed" else None,
                    )
                lock_crud = JobLockCRUD(session)
                await lock_crud.release_lock(
                    job_name=self.name,
                    locked_by=lock_owner,
                )
                await session.commit()
        except Exception:  # noqa: BLE001
            logger.exception(
                "job %s failed to finalise execution / release lock", self.name
            )

        # ----- 4. GlitchTip heartbeat (success only) -----
        #
        # GlitchTip Heartbeat monitors detect dead crons by the ABSENCE of
        # beats: a successful run pings the job's monitor endpoint, while
        # failures and lock-skips stay silent (a skip must never mask a
        # dead scheduler elsewhere).  Best-effort — never fails the job.
        # Weekly jobs (historic-refresh, model-retrain) have no monitor:
        # GlitchTip caps heartbeat intervals at 86400s, so their failures
        # are covered by error issues + alert rules instead.
        if status == "completed":
            try:
                await send_job_heartbeat(self.name)
            except Exception:  # noqa: BLE001
                logger.exception("job %s heartbeat reporting failed", self.name)

        if status == "failed":
            raise RuntimeError(f"job {self.name!r} failed: {error_message}")
        return result
