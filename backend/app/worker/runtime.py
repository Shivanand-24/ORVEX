import asyncio
import logging
import signal
import threading
import time
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import bind_log_context
from app.core.middleware import _SAFE_REQUEST_ID_RE
from app.embeddings import EmbeddingGateway
from app.llm import LLMGateway
from app.models.job import BackgroundJob
from app.repositories.job_repository import JobRepository, job_repository
from app.repositories.worker_heartbeat_repository import (
    DuplicateWorkerError,
    WorkerHeartbeatRepository,
    worker_heartbeat_repository,
)
from app.worker.config import WorkerConfig
from app.worker.registry import (
    JobContext,
    JobHandlerRegistry,
    NonRetryableJobError,
    create_default_registry,
)

logger = logging.getLogger(__name__)
metrics_logger = logging.getLogger("orvex.worker.metrics")


def _sanitize_error(exc: Exception) -> str:
    """Return a bounded, secret-safe error summary.

    Preserves explicit domain messages from `NonRetryableJobError` while returning
    only the exception category for arbitrary third-party exceptions so URLs, tokens,
    or sensitive fragments are never persisted or logged.
    """
    exc_name = type(exc).__name__
    if isinstance(exc, NonRetryableJobError):
        raw = str(exc).strip().replace("\n", " ")
        if raw:
            return f"{exc_name}: {raw[:240]}"[:500]
    return f"Job failed ({exc_name})."


class BackgroundWorker:
    """PostgreSQL-backed async background worker with atomic claiming, heartbeats, and graceful shutdown."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        config: WorkerConfig | None = None,
        registry: JobHandlerRegistry | None = None,
        job_repo: JobRepository = job_repository,
        worker_heartbeat_repo: WorkerHeartbeatRepository = worker_heartbeat_repository,
        *,
        llm_gateway: LLMGateway | None = None,
        embedding_gateway: EmbeddingGateway | None = None,
        metrics_log_interval_seconds: float = 60.0,
    ) -> None:
        if metrics_log_interval_seconds <= 0:
            raise ValueError("metrics_log_interval_seconds must be > 0.")
        self._session_factory = session_factory
        self.config = config or WorkerConfig.from_settings()
        self.registry = registry or create_default_registry()
        self._job_repo = job_repo
        self._worker_hb_repo = worker_heartbeat_repo
        self._public_id: UUID = uuid4()
        self._worker_hb_registered: bool = False
        self._worker_hb_duplicate: bool = False
        self._llm_gateway = llm_gateway
        self._embedding_gateway = embedding_gateway
        self._shutdown_event = asyncio.Event()
        self._last_stale_recovery_monotonic = 0.0
        self._current_job_task: asyncio.Task[None] | None = None
        self._installed_loop_signals: list[int] = []
        self._previous_signal_handlers: dict[int, Any] = {}

        now_mono = time.monotonic()
        self._metrics_lock = threading.Lock()
        self._started_at: datetime | None = None
        self._started_monotonic: float | None = None
        self._metrics_log_interval_seconds: float = float(metrics_log_interval_seconds)
        self._last_metrics_log_monotonic: float = now_mono
        self._prune_interval_seconds: float = 3600.0
        self._last_prune_monotonic: float = now_mono
        self._jobs_completed: int = 0
        self._jobs_failed: int = 0
        self._jobs_retried: int = 0
        self._stale_recovered: int = 0
        self._heartbeat_failures: int = 0
        self._last_poll_at: datetime | None = None
        self._last_job_finished_at: datetime | None = None

    @property
    def worker_id(self) -> str:
        return self.config.worker_id

    @property
    def is_shutting_down(self) -> bool:
        return self._shutdown_event.is_set()

    def _mark_started(self) -> None:
        """Record actual worker runtime start once when entering run_forever()."""
        now_utc = datetime.now(timezone.utc)
        now_mono = time.monotonic()
        with self._metrics_lock:
            if self._started_monotonic is None:
                self._started_at = now_utc
                self._started_monotonic = now_mono
                self._last_metrics_log_monotonic = now_mono

    def _record_poll(self) -> None:
        now = datetime.now(timezone.utc)
        with self._metrics_lock:
            self._last_poll_at = now

    def _record_stale_recovered(self, count: int) -> None:
        if count <= 0:
            return
        with self._metrics_lock:
            self._stale_recovered += count

    def _record_heartbeat_failure(self) -> None:
        with self._metrics_lock:
            self._heartbeat_failures += 1

    def _record_job_completed(self) -> None:
        now = datetime.now(timezone.utc)
        with self._metrics_lock:
            self._jobs_completed += 1
            self._last_job_finished_at = now

    def _record_job_failed(self) -> None:
        now = datetime.now(timezone.utc)
        with self._metrics_lock:
            self._jobs_failed += 1
            self._last_job_finished_at = now

    def _record_job_retried(self) -> None:
        now = datetime.now(timezone.utc)
        with self._metrics_lock:
            self._jobs_retried += 1
            self._last_job_finished_at = now

    def get_metrics(self) -> dict[str, int | float | str | None]:
        """Return a safe, isolated snapshot of in-process worker operational metrics."""
        with self._metrics_lock:
            if self._started_monotonic is None:
                uptime = 0.0
                started_at = None
            else:
                uptime = max(0.0, time.monotonic() - self._started_monotonic)
                started_at = self._started_at.isoformat() if self._started_at else None
            return {
                "jobs_completed": self._jobs_completed,
                "jobs_failed": self._jobs_failed,
                "jobs_retried": self._jobs_retried,
                "stale_recovered": self._stale_recovered,
                "heartbeat_failures": self._heartbeat_failures,
                "started_at": started_at,
                "last_poll_at": self._last_poll_at.isoformat() if self._last_poll_at else None,
                "last_job_finished_at": (
                    self._last_job_finished_at.isoformat() if self._last_job_finished_at else None
                ),
                "uptime_seconds": round(uptime, 3),
            }

    def _maybe_log_metrics_summary(self, *, force: bool = False) -> bool:
        """Emit an aggregate-only operational summary log at most once per interval."""
        now_mono = time.monotonic()
        with self._metrics_lock:
            if (
                not force
                and (now_mono - self._last_metrics_log_monotonic)
                < self._metrics_log_interval_seconds
            ):
                return False
            self._last_metrics_log_monotonic = now_mono
            if self._started_monotonic is None:
                uptime = 0.0
                started_at = None
            else:
                uptime = max(0.0, now_mono - self._started_monotonic)
                started_at = self._started_at.isoformat() if self._started_at else None
            snapshot = {
                "jobs_completed": self._jobs_completed,
                "jobs_failed": self._jobs_failed,
                "jobs_retried": self._jobs_retried,
                "stale_recovered": self._stale_recovered,
                "heartbeat_failures": self._heartbeat_failures,
                "started_at": started_at,
                "last_poll_at": self._last_poll_at.isoformat() if self._last_poll_at else None,
                "last_job_finished_at": (
                    self._last_job_finished_at.isoformat() if self._last_job_finished_at else None
                ),
                "uptime_seconds": round(uptime, 3),
            }

        metrics_logger.info(
            "Worker metrics summary: completed=%d failed=%d retried=%d stale_recovered=%d heartbeat_failures=%d uptime_seconds=%.3f",
            snapshot["jobs_completed"],
            snapshot["jobs_failed"],
            snapshot["jobs_retried"],
            snapshot["stale_recovered"],
            snapshot["heartbeat_failures"],
            snapshot["uptime_seconds"],
            extra=snapshot,
        )
        return True

    def request_shutdown(self) -> None:
        """Signal the worker loop to stop claiming new jobs and allow bounded grace time."""
        if not self._shutdown_event.is_set():
            logger.info("Graceful shutdown requested for worker %s", self.worker_id)
        self._shutdown_event.set()

    def install_signal_handlers(self) -> None:
        """Register SIGINT and SIGTERM handlers with Windows-safe fallback."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_shutdown)
                self._installed_loop_signals.append(sig)
            except (NotImplementedError, RuntimeError):
                prev_handler = signal.getsignal(sig)
                self._previous_signal_handlers[sig] = prev_handler

                def _handle(_signum, _frame, _loop=loop) -> None:
                    if _loop.is_closed():
                        return
                    try:
                        _loop.call_soon_threadsafe(self.request_shutdown)
                    except RuntimeError:
                        pass

                signal.signal(sig, _handle)

    def restore_signal_handlers(self) -> None:
        """Restore previously installed signal handlers safely (idempotent)."""
        if self._installed_loop_signals:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None and not loop.is_closed():
                for sig in self._installed_loop_signals:
                    try:
                        loop.remove_signal_handler(sig)
                    except (NotImplementedError, RuntimeError, ValueError):
                        pass
            self._installed_loop_signals.clear()

        for sig, prev in list(self._previous_signal_handlers.items()):
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError, RuntimeError):
                pass
        self._previous_signal_handlers.clear()

    async def _sleep_or_shutdown(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._shutdown_event.wait(), timeout=max(0.0, seconds))
        except asyncio.TimeoutError:
            pass

    async def _maybe_recover_stale_jobs(self) -> None:
        now_mono = time.monotonic()
        if (
            self._last_stale_recovery_monotonic > 0
            and (now_mono - self._last_stale_recovery_monotonic)
            < self.config.stale_recovery_interval_seconds
        ):
            return
        self._last_stale_recovery_monotonic = now_mono

        async with self._session_factory() as db:
            recovered = await self._job_repo.recover_stale_jobs(
                db,
                max_age_seconds=self.config.stale_job_max_age_seconds,
                base_backoff_seconds=self.config.base_retry_backoff_seconds,
                max_backoff_seconds=self.config.max_retry_backoff_seconds,
            )
            await db.commit()
        if recovered:
            self._record_stale_recovered(len(recovered))
            logger.info(
                "Worker %s recovered %d stale job(s)", self.worker_id, len(recovered)
            )

    async def _claim_job_snapshot(self) -> JobContext | None:
        """Claim a single job in a short transaction and immediately release DB locks."""
        async with self._session_factory() as db:
            job = await self._job_repo.claim_next(
                db,
                worker_id=self.worker_id,
                job_types=self.config.job_types,
            )
            if job is None:
                await db.commit()
                return None

            snapshot = JobContext(
                job_id=job.id,
                organization_id=job.organization_id,
                job_type=job.job_type,
                resource_id=job.resource_id,
                worker_id=self.worker_id,
                attempt_count=int(job.attempt_count),
                max_attempts=int(job.max_attempts),
                payload=dict(job.payload or {}),
                session_factory=self._session_factory,
                request_id=job.request_id,
                llm_gateway=self._llm_gateway,
                embedding_gateway=self._embedding_gateway,
            )
            await db.commit()
            return snapshot

    async def _heartbeat_loop(self, ctx: JobContext, stop_event: asyncio.Event) -> None:
        """Maintain worker lease heartbeat; signal cancel_event if cancelled or reclaimed."""
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=self.config.heartbeat_interval_seconds
                )
                return
            except asyncio.TimeoutError:
                pass

            try:
                async with self._session_factory() as db:
                    still_owned = await self._job_repo.touch_heartbeat(
                        db,
                        job_id=ctx.job_id,
                        worker_id=self.worker_id,
                    )
                    await db.commit()
                if not still_owned:
                    logger.warning(
                        "Worker %s lost ownership or job cancelled (job_id=%s)",
                        self.worker_id,
                        ctx.job_id,
                    )
                    ctx.cancel_event.set()
                    return
            except Exception as exc:
                logger.warning(
                    "Heartbeat update failed for job %s (%s)",
                    ctx.job_id,
                    type(exc).__name__,
                )

    async def _mark_terminal_failed(
        self,
        *,
        job_id: UUID,
        attempt_count: int,
        error_message: str,
    ) -> bool:
        """Conditionally mark a job terminally failed without overwriting cancelled or newer attempts."""
        now = datetime.now(timezone.utc)
        async with self._session_factory() as db:
            stmt = (
                update(BackgroundJob)
                .where(
                    BackgroundJob.id == job_id,
                    BackgroundJob.status == "running",
                    BackgroundJob.worker_id == self.worker_id,
                    BackgroundJob.attempt_count == attempt_count,
                )
                .values(
                    status="failed",
                    error_message=error_message[:1000],
                    completed_at=now,
                    updated_at=now,
                )
            )
            result = await db.execute(stmt)
            await db.commit()
            return result.rowcount == 1

    async def _execute_snapshot(self, ctx: JobContext) -> None:
        raw_rid = ctx.request_id
        safe_rid: str | None = None
        if isinstance(raw_rid, str):
            cleaned_rid = raw_rid.strip()
            if _SAFE_REQUEST_ID_RE.fullmatch(cleaned_rid):
                safe_rid = cleaned_rid

        with bind_log_context(
            request_id=safe_rid,
            organization_id=ctx.organization_id,
            job_id=ctx.job_id,
            worker_id=self.worker_id,
            job_type=ctx.job_type,
        ):
            await self._execute_snapshot_in_context(ctx)

    async def _execute_snapshot_in_context(self, ctx: JobContext) -> None:
        handler = self.registry.get(ctx.job_type)
        if handler is None:
            safe_err = f"Unknown job_type '{ctx.job_type}'."
            updated = await self._mark_terminal_failed(
                job_id=ctx.job_id,
                attempt_count=ctx.attempt_count,
                error_message=safe_err,
            )
            if updated:
                self._record_job_failed()
            logger.warning(
                "Worker %s failed unknown job_type=%s job_id=%s org_id=%s",
                self.worker_id,
                ctx.job_type,
                ctx.job_id,
                ctx.organization_id,
            )
            return

        logger.info(
            "Worker %s started job_id=%s job_type=%s org_id=%s attempt=%d/%d",
            self.worker_id,
            ctx.job_id,
            ctx.job_type,
            ctx.organization_id,
            ctx.attempt_count,
            ctx.max_attempts,
        )

        stop_heartbeat = asyncio.Event()
        heartbeat_task = asyncio.create_task(self._heartbeat_loop(ctx, stop_heartbeat))
        started_mono = time.monotonic()

        try:
            await handler(ctx)
        except NonRetryableJobError as exc:
            safe_err = _sanitize_error(exc)
            updated = await self._mark_terminal_failed(
                job_id=ctx.job_id,
                attempt_count=ctx.attempt_count,
                error_message=safe_err,
            )
            if updated:
                self._record_job_failed()
            logger.warning(
                "Worker %s permanently failed job_id=%s job_type=%s org_id=%s updated=%s error=%s",
                self.worker_id,
                ctx.job_id,
                ctx.job_type,
                ctx.organization_id,
                updated,
                safe_err,
            )
        except asyncio.CancelledError:
            logger.warning(
                "Worker %s handler cancelled mid-flight job_id=%s job_type=%s org_id=%s",
                self.worker_id,
                ctx.job_id,
                ctx.job_type,
                ctx.organization_id,
            )
            raise
        except Exception as exc:
            safe_err = _sanitize_error(exc)
            async with self._session_factory() as db:
                outcome = await self._job_repo.fail_or_retry(
                    db,
                    job_id=ctx.job_id,
                    worker_id=self.worker_id,
                    error_message=safe_err,
                    base_backoff_seconds=self.config.base_retry_backoff_seconds,
                    max_backoff_seconds=self.config.max_retry_backoff_seconds,
                )
                await db.commit()
            if outcome == "pending":
                self._record_job_retried()
            elif outcome == "failed":
                self._record_job_failed()
            logger.warning(
                "Worker %s failed job_id=%s job_type=%s org_id=%s attempt=%d/%d outcome=%s error=%s",
                self.worker_id,
                ctx.job_id,
                ctx.job_type,
                ctx.organization_id,
                ctx.attempt_count,
                ctx.max_attempts,
                outcome,
                safe_err,
            )
        else:
            duration_ms = int((time.monotonic() - started_mono) * 1000)
            if ctx.cancel_event.is_set():
                logger.info(
                    "Worker %s skipped completing cancelled/reclaimed job_id=%s job_type=%s org_id=%s duration_ms=%d",
                    self.worker_id,
                    ctx.job_id,
                    ctx.job_type,
                    ctx.organization_id,
                    duration_ms,
                )
                return
            async with self._session_factory() as db:
                completed = await self._job_repo.complete(
                    db,
                    job_id=ctx.job_id,
                    worker_id=self.worker_id,
                )
                await db.commit()
            if completed:
                self._record_job_completed()
            logger.info(
                "Worker %s finished job_id=%s job_type=%s org_id=%s completed=%s duration_ms=%d",
                self.worker_id,
                ctx.job_id,
                ctx.job_type,
                ctx.organization_id,
                completed,
                duration_ms,
            )
        finally:
            stop_heartbeat.set()
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass

    async def _await_current_job_with_grace(self) -> None:
        """Allow an in-flight job up to shutdown_grace_seconds, then cancel and clean up safely."""
        task = self._current_job_task
        if task is None or task.done():
            self._current_job_task = None
            return
        try:
            await asyncio.wait_for(
                asyncio.shield(task), timeout=self.config.shutdown_grace_seconds
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Worker %s shutdown grace period (%.1fs) elapsed; cancelling in-flight task",
                self.worker_id,
                self.config.shutdown_grace_seconds,
            )
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        except asyncio.CancelledError:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            raise
        finally:
            self._current_job_task = None

    async def run_once(self) -> bool:
        """Recover stale jobs if due, then claim and execute at most one job.

        Returns True if a job was claimed and processed, False if the queue was empty.
        """
        await self._maybe_recover_stale_jobs()
        snapshot = await self._claim_job_snapshot()
        self._record_poll()
        if snapshot is None:
            return False

        task = asyncio.create_task(self._execute_snapshot(snapshot))
        self._current_job_task = task
        try:
            await task
        finally:
            if task.done():
                self._current_job_task = None
        return True

    def _durable_hb_counters(self) -> tuple[datetime | None, int, int, int]:
        """Return (last_poll_at, jobs_completed, jobs_failed, jobs_retried) safely."""
        with self._metrics_lock:
            return (
                self._last_poll_at,
                self._jobs_completed,
                self._jobs_failed,
                self._jobs_retried,
            )

    async def _register_worker_heartbeat(self, *, status: str = "starting") -> bool:
        """Best-effort initial durable heartbeat registration."""
        if self._worker_hb_registered or self._worker_hb_duplicate:
            return self._worker_hb_registered
        try:
            async with self._session_factory() as db:
                await self._worker_hb_repo.register(
                    db,
                    worker_id=self.worker_id,
                    public_id=self._public_id,
                    status=status,
                    started_at=self._started_at,
                )
                await db.commit()
            self._worker_hb_registered = True
            return True
        except DuplicateWorkerError:
            self._worker_hb_duplicate = True
            logger.warning(
                "Durable worker heartbeat registration skipped: duplicate worker_id"
            )
            return False
        except Exception as exc:
            self._record_heartbeat_failure()
            logger.warning(
                "Durable worker heartbeat register failed (%s)",
                type(exc).__name__,
            )
            return False

    async def _send_worker_heartbeat(self) -> None:
        """Best-effort periodic heartbeat write using an isolated DB session."""
        if self._worker_hb_duplicate:
            return
        if not self._worker_hb_registered:
            registered = await self._register_worker_heartbeat(status="running")
            if not registered:
                return
        last_poll_at, completed, failed, retried = self._durable_hb_counters()
        try:
            async with self._session_factory() as db:
                await self._worker_hb_repo.update_heartbeat(
                    db,
                    worker_id=self.worker_id,
                    last_poll_at=last_poll_at,
                    jobs_completed=completed,
                    jobs_failed=failed,
                    jobs_retried=retried,
                )
                await db.commit()
        except Exception as exc:
            self._record_heartbeat_failure()
            logger.warning(
                "Durable worker heartbeat update failed (%s)",
                type(exc).__name__,
            )

    async def _transition_worker_heartbeat(self, status: str) -> None:
        """Best-effort lifecycle transition isolated from job execution and shutdown."""
        if self._worker_hb_duplicate or not self._worker_hb_registered:
            return
        last_poll_at, completed, failed, retried = self._durable_hb_counters()
        try:
            async with self._session_factory() as db:
                await self._worker_hb_repo.update_status(
                    db,
                    worker_id=self.worker_id,
                    status=status,
                    last_poll_at=last_poll_at,
                    jobs_completed=completed,
                    jobs_failed=failed,
                    jobs_retried=retried,
                )
                await db.commit()
        except Exception as exc:
            self._record_heartbeat_failure()
            logger.warning(
                "Durable worker heartbeat transition to %s failed (%s)",
                status,
                type(exc).__name__,
            )

    async def _maybe_prune_stopped_workers(self) -> int:
        """Conservatively prune expired stopped worker heartbeats in an isolated session.

        Initialized to current monotonic time on startup so restarts never trigger
        immediate thundering-herd pruning across a fleet.
        """
        now_mono = time.monotonic()
        if (now_mono - self._last_prune_monotonic) < self._prune_interval_seconds:
            return 0
        self._last_prune_monotonic = now_mono
        try:
            async with self._session_factory() as db:
                deleted = await self._worker_hb_repo.prune_stopped_workers(db)
                await db.commit()
            if deleted > 0:
                logger.info(
                    "Pruned %d expired stopped worker heartbeat record(s)",
                    deleted,
                )
            return deleted
        except Exception as exc:
            logger.warning(
                "Durable worker heartbeat prune failed (%s)",
                type(exc).__name__,
            )
            return 0

    async def _worker_heartbeat_loop(self, stop_event: asyncio.Event) -> None:
        """Maintain independent worker heartbeats even while idle or executing long jobs."""
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self.config.heartbeat_interval_seconds,
                )
                return
            except asyncio.TimeoutError:
                pass
            await self._send_worker_heartbeat()
            await self._maybe_prune_stopped_workers()

    async def run_forever(self) -> None:
        """Continuously poll and execute jobs until graceful shutdown is requested."""
        self._mark_started()
        logger.info(
            "Starting ORVEX background worker %s (poll=%.2fs, max_backoff=%.2fs, types=%s)",
            self.worker_id,
            self.config.poll_interval_seconds,
            self.config.max_backoff_seconds,
            self.config.job_types or self.registry.supported_types,
        )
        await self._register_worker_heartbeat(status="starting")
        stop_worker_hb = asyncio.Event()
        worker_hb_task = asyncio.create_task(self._worker_heartbeat_loop(stop_worker_hb))

        empty_streak = 0
        error_streak = 0
        stopping_sent = False

        try:
            await self._transition_worker_heartbeat("running")
            while not self._shutdown_event.is_set():
                try:
                    await self._maybe_recover_stale_jobs()
                    snapshot = await self._claim_job_snapshot()
                    self._record_poll()
                    error_streak = 0

                    if snapshot is None:
                        self._maybe_log_metrics_summary()
                        delay = min(
                            self.config.poll_interval_seconds * (2 ** min(empty_streak, 10)),
                            self.config.max_backoff_seconds,
                        )
                        empty_streak += 1
                        await self._sleep_or_shutdown(delay)
                        continue

                    empty_streak = 0
                    job_task = asyncio.create_task(self._execute_snapshot(snapshot))
                    self._current_job_task = job_task
                    shutdown_task = asyncio.create_task(self._shutdown_event.wait())
                    try:
                        done, _pending = await asyncio.wait(
                            {job_task, shutdown_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if shutdown_task in done and not job_task.done():
                            break
                        # Job finished first: propagate any unexpected exception and clear ref
                        if job_task.done():
                            await job_task
                            self._current_job_task = None
                    finally:
                        if not shutdown_task.done():
                            shutdown_task.cancel()
                            try:
                                await shutdown_task
                            except asyncio.CancelledError:
                                pass
                    self._maybe_log_metrics_summary()
                except asyncio.CancelledError:
                    self.request_shutdown()
                    stopping_sent = True
                    await self._transition_worker_heartbeat("stopping")
                    await self._await_current_job_with_grace()
                    raise
                except Exception as exc:
                    error_delay = min(
                        self.config.poll_interval_seconds * (2 ** min(error_streak, 10)),
                        self.config.max_backoff_seconds,
                    )
                    error_streak += 1
                    logger.warning(
                        "Worker %s poll loop error (%s); backing off %.2fs",
                        self.worker_id,
                        type(exc).__name__,
                        error_delay,
                    )
                    await self._sleep_or_shutdown(error_delay)
        finally:
            if not stopping_sent:
                await self._transition_worker_heartbeat("stopping")
            if self._current_job_task is not None and not self._current_job_task.done():
                await self._await_current_job_with_grace()
            stop_worker_hb.set()
            worker_hb_task.cancel()
            try:
                await worker_hb_task
            except asyncio.CancelledError:
                pass
            await self._transition_worker_heartbeat("stopped")
            self._maybe_log_metrics_summary(force=True)
            logger.info("Worker %s stopped cleanly", self.worker_id)
