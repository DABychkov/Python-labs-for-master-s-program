"""Ограниченный исполнитель заданий анализа."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import platform
import random
import sys
import threading
import time
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Callable
from uuid import uuid4

from .analysis import AnalysisContext, AnalysisReport
from .analysis_service import AnalysisService
from .models import Submission

if TYPE_CHECKING:
    from .job_repository import AnalysisJobRepository


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    REJECTED = "rejected"


class TransientAnalysisError(Exception):
    """Анализатор явно сообщил о временной ошибке, допускающей повтор."""


class PermanentAnalysisError(Exception):
    """Анализатор явно сообщил об ошибке, которую повторять нельзя."""


@dataclass(frozen=True)
class AnalysisJob:
    job_id: str
    submission_id: str
    submission_hash: str
    analyzer_id: str
    config_hash: str
    idempotency_key: str = ""
    correlation_id: str = field(default_factory=lambda: str(uuid4()))
    status: JobStatus = JobStatus.QUEUED
    attempt_no: int = 1
    execution_attempt: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    started_at: datetime | None = None
    finished_at: datetime | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "submission_id": self.submission_id,
            "submission_hash": self.submission_hash,
            "analyzer_id": self.analyzer_id,
            "config_hash": self.config_hash,
            "idempotency_key": self.idempotency_key,
            "correlation_id": self.correlation_id,
            "status": self.status.value,
            "attempt_no": self.attempt_no,
            "execution_attempt": self.execution_attempt,
            "created_at": self.created_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


@dataclass(frozen=True)
class JobResult:
    job: AnalysisJob
    report: AnalysisReport | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            **self.job.as_dict(),
            "report": self.report.as_dict() if self.report else None,
            "error": self.error,
        }


@dataclass(frozen=True)
class DiagnosticReport:
    correlation_id: str
    job_id: str
    attempt_no: int
    execution_attempt: int
    status: str
    duration_ms: float
    error_code: str | None
    analyzer_version: str | None
    failure_class: str | None
    occurred_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def as_dict(self) -> dict[str, object]:
        return {
            "correlation_id": self.correlation_id,
            "job_id": self.job_id,
            "attempt_no": self.attempt_no,
            "execution_attempt": self.execution_attempt,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "error_code": self.error_code,
            "analyzer_version": self.analyzer_version,
            "failure_class": self.failure_class,
            "occurred_at": self.occurred_at.isoformat(),
        }


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay_seconds: float = 0.05
    max_delay_seconds: float = 0.5
    jitter_ratio: float = 0.2
    random_source: Callable[[], float] = random.random
    wait: Callable[[threading.Event, float], bool] = (
        lambda cancel_event, delay: cancel_event.wait(delay)
    )

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if (
            not math.isfinite(self.base_delay_seconds)
            or self.base_delay_seconds < 0
        ):
            raise ValueError("base_delay_seconds must be finite and non-negative")
        if (
            not math.isfinite(self.max_delay_seconds)
            or self.max_delay_seconds < 0
        ):
            raise ValueError("max_delay_seconds must be finite and non-negative")
        if not 0 <= self.jitter_ratio <= 1:
            raise ValueError("jitter_ratio must be between 0 and 1")

    def delay_before(self, next_attempt: int) -> float:
        exponential = min(
            self.max_delay_seconds,
            self.base_delay_seconds * (2 ** max(0, next_attempt - 2)),
        )
        jitter = 1 + self.jitter_ratio * (2 * self.random_source() - 1)
        return max(0.0, min(self.max_delay_seconds, exponential * jitter))


class JobCancelled(Exception):
    """Исключение, которое должен выбросить адаптер, если задача была отменена."""


JobAdapter = Callable[
    [Submission, str, AnalysisContext, threading.Event], AnalysisReport
]

_LOGGER = logging.getLogger(__name__)


def configuration_hash(configuration: object) -> str:
    payload = json.dumps(
        configuration,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class AnalysisJobExecutor:

    def __init__(
        self,
        concurrency_limit: int = 3,
        queue_limit: int = 20,
        timeout_seconds: float | None = 30.0,
        analysis_service: AnalysisService | None = None,
        adapter: JobAdapter | None = None,
        repository: AnalysisJobRepository | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        if concurrency_limit < 1:
            raise ValueError("concurrency_limit must be at least 1")
        if queue_limit < 0:
            raise ValueError("queue_limit must not be negative")
        if timeout_seconds is not None and (
            not math.isfinite(timeout_seconds) or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be positive or None")

        self._concurrency_limit = concurrency_limit
        self._queue_limit = queue_limit
        self._timeout_seconds = timeout_seconds
        self._analysis_service = analysis_service or AnalysisService()
        self._adapter = adapter or self._default_adapter
        self._repository = repository
        self._retry_policy = retry_policy or RetryPolicy()
        self._executor = ThreadPoolExecutor(
            max_workers=concurrency_limit,
            thread_name_prefix="analysis-job",
        )
        self._lock = threading.RLock()
        self._jobs: dict[str, AnalysisJob] = {}
        self._results: dict[str, JobResult] = {}
        self._futures: dict[str, Future[AnalysisReport | None]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._cancel_requested: set[str] = set()
        self._closed = False

    def __enter__(self) -> AnalysisJobExecutor:
        if self._closed:
            raise RuntimeError("executor is already closed")
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        del exc_type, exc, traceback
        self.shutdown()

    def submit(
        self,
        submission: Submission,
        analyzer_id: str,
        context: AnalysisContext,
        config_hash: str,
        attempt_no: int = 1,
        job_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> AnalysisJob:
        if attempt_no < 1:
            raise ValueError("attempt_no must be at least 1")
        request_key = idempotency_key or str(uuid4())
        job = AnalysisJob(
            job_id=job_id or str(uuid4()),
            submission_id=submission.submission_id,
            submission_hash=submission.content_hash,
            analyzer_id=analyzer_id,
            config_hash=config_hash,
            idempotency_key=request_key,
            attempt_no=attempt_no,
        )
        with self._lock:
            if self._closed:
                raise RuntimeError("executor is closed")
            created = True
            if self._repository is not None:
                job, created = self._repository.enqueue(
                    submission,
                    analyzer_id,
                    config_hash,
                    request_key,
                    attempt_no,
                    job.job_id,
                )
                if not created:
                    if job.job_id not in self._jobs:
                        self._jobs[job.job_id] = job
                        self._results[job.job_id] = self._repository.get_result(
                            job.job_id
                        )
                    return job
            elif job.job_id in self._jobs:
                raise ValueError(f"duplicate job_id: {job.job_id}")

            active_count = sum(not future.done() for future in self._futures.values())
            capacity = self._concurrency_limit + self._queue_limit
            if active_count >= capacity:
                rejected = replace(
                    job,
                    status=JobStatus.REJECTED,
                    finished_at=_now(),
                )
                if self._repository is not None:
                    rejected = self._repository.finish(
                        job.job_id,
                        JobStatus.REJECTED,
                        error="executor queue is full",
                    )
                self._jobs[job.job_id] = rejected
                self._results[job.job_id] = JobResult(
                    rejected,
                    error="executor queue is full",
                )
                return rejected

            cancel_event = threading.Event()
            self._jobs[job.job_id] = job
            self._cancel_events[job.job_id] = cancel_event
            future = self._executor.submit(
                self._run_job,
                job.job_id,
                submission,
                analyzer_id,
                context,
                cancel_event,
            )
            self._futures[job.job_id] = future
            return job

    def run_queued(
        self,
        job: AnalysisJob,
        submission: Submission,
        context: AnalysisContext,
    ) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("executor is closed")
            if job.status != JobStatus.QUEUED:
                raise ValueError(f"job is not queued: {job.job_id}")
            if job.job_id in self._futures:
                raise ValueError(f"job is already scheduled: {job.job_id}")
            active_count = sum(not future.done() for future in self._futures.values())
            if active_count >= self._concurrency_limit + self._queue_limit:
                raise RuntimeError("executor capacity is full")
            cancel_event = threading.Event()
            self._jobs[job.job_id] = job
            self._cancel_events[job.job_id] = cancel_event
            future = self._executor.submit(
                self._run_job,
                job.job_id,
                submission,
                job.analyzer_id,
                context,
                cancel_event,
            )
            self._futures[job.job_id] = future

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in {JobStatus.QUEUED, JobStatus.RUNNING}:
                return False
            cancel_event = self._cancel_events[job_id]
            cancel_event.set()
            self._cancel_requested.add(job_id)
            future = self._futures[job_id]
            if future.cancel():
                if self._repository is not None:
                    job = self._repository.finish(job_id, JobStatus.CANCELLED)
                    self._jobs[job_id] = job
                cancelled = replace(
                    job,
                    status=JobStatus.CANCELLED,
                    finished_at=_now(),
                )
                self._jobs[job_id] = cancelled
                self._results[job_id] = JobResult(cancelled)
            return True

    def wait_all(self) -> list[JobResult]:
        with self._lock:
            futures = tuple(self._futures.items())
            job_ids = tuple(self._jobs)
        for _, future in futures:
            if future.cancelled():
                continue
            future.result()
        with self._lock:
            return [
                self._results.get(job_id, JobResult(self._jobs[job_id]))
                for job_id in job_ids
            ]

    def get_job(self, job_id: str) -> AnalysisJob:
        with self._lock:
            return self._jobs[job_id]

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            timers = tuple(self._timers.values())
        for timer in timers:
            timer.cancel()
        self._executor.shutdown(wait=True)

    def _run_job(
        self,
        job_id: str,
        submission: Submission,
        analyzer_id: str,
        context: AnalysisContext,
        cancel_event: threading.Event,
    ) -> AnalysisReport | None:
        with self._lock:
            job = self._jobs[job_id]
            if cancel_event.is_set():
                self._finish(job_id, JobStatus.CANCELLED)
                return None
            if self._repository is not None:
                job = self._repository.mark_running(job_id)
            else:
                job = replace(
                    job,
                    status=JobStatus.RUNNING,
                    started_at=_now(),
                    execution_attempt=job.execution_attempt + 1,
                )
            self._jobs[job_id] = job
            if self._timeout_seconds is not None:
                timer = threading.Timer(
                    self._timeout_seconds,
                    self._timeout_job,
                    args=(job_id,),
                )
                timer.daemon = True
                self._timers[job_id] = timer
                timer.start()

        while True:
            with self._lock:
                job = self._jobs[job_id]
            started = time.perf_counter()
            try:
                report = self._adapter(
                    submission,
                    analyzer_id,
                    context,
                    cancel_event,
                )
            except JobCancelled:
                self._finish(job_id, JobStatus.CANCELLED)
                return None
            except Exception as error:
                duration_ms = (time.perf_counter() - started) * 1000
                failure_class = _failure_class(error)
                diagnostic = DiagnosticReport(
                    correlation_id=job.correlation_id,
                    job_id=job.job_id,
                    attempt_no=job.attempt_no,
                    execution_attempt=job.execution_attempt,
                    status=JobStatus.FAILED.value,
                    duration_ms=duration_ms,
                    error_code=type(error).__name__,
                    analyzer_version=None,
                    failure_class=failure_class,
                )
                self._log_diagnostic(diagnostic)
                if (
                    failure_class == "transient"
                    and job.execution_attempt < self._retry_policy.max_attempts
                ):
                    if cancel_event.is_set() or self._retry_policy.wait(
                        cancel_event,
                        self._retry_policy.delay_before(
                            job.execution_attempt + 1
                        ),
                    ):
                        self._finish(job_id, JobStatus.CANCELLED)
                        return None
                    if self._repository is not None:
                        self._repository.record_diagnostic(diagnostic)
                        job = self._repository.begin_retry(job_id)
                    else:
                        job = replace(
                            job,
                            execution_attempt=job.execution_attempt + 1,
                        )
                    with self._lock:
                        self._jobs[job_id] = job
                    continue
                self._finish(
                    job_id,
                    JobStatus.FAILED,
                    error=f"{type(error).__name__}: {error}",
                    diagnostic=diagnostic,
                )
                return None
            duration_ms = (time.perf_counter() - started) * 1000
            if cancel_event.is_set():
                self._finish(job_id, JobStatus.CANCELLED)
                return None
            diagnostic = DiagnosticReport(
                correlation_id=job.correlation_id,
                job_id=job.job_id,
                attempt_no=job.attempt_no,
                execution_attempt=job.execution_attempt,
                status=JobStatus.SUCCEEDED.value,
                duration_ms=duration_ms,
                error_code=None,
                analyzer_version=report.analyzer_version,
                failure_class=None,
            )
            self._finish(
                job_id,
                JobStatus.SUCCEEDED,
                report=report,
                diagnostic=diagnostic,
            )
            self._log_diagnostic(diagnostic)
            return report

    def _timeout_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs[job_id]
            if (
                job.status != JobStatus.RUNNING
                or job_id in self._cancel_requested
            ):
                return
            self._cancel_events[job_id].set()
            diagnostic = DiagnosticReport(
                correlation_id=job.correlation_id,
                job_id=job.job_id,
                attempt_no=job.attempt_no,
                execution_attempt=job.execution_attempt,
                status=JobStatus.TIMED_OUT.value,
                duration_ms=(
                    (_now() - job.started_at).total_seconds() * 1000
                    if job.started_at
                    else 0.0
                ),
                error_code="job_timeout",
                analyzer_version=None,
                failure_class="transient",
            )
            self._log_diagnostic(diagnostic)
            self._finish(
                job_id,
                JobStatus.TIMED_OUT,
                error=f"job exceeded timeout of {self._timeout_seconds} seconds",
                diagnostic=diagnostic,
            )

    def _finish(
        self,
        job_id: str,
        status: JobStatus,
        report: AnalysisReport | None = None,
        error: str | None = None,
        diagnostic: DiagnosticReport | None = None,
    ) -> None:
        with self._lock:
            job = self._jobs[job_id]
            if job.status not in {JobStatus.QUEUED, JobStatus.RUNNING}:
                return
            if self._repository is not None:
                finished = self._repository.finish(
                    job_id,
                    status,
                    report=report,
                    error=error,
                    diagnostic=diagnostic,
                )
            else:
                finished = replace(job, status=status, finished_at=_now())
            self._jobs[job_id] = finished
            self._results[job_id] = JobResult(finished, report, error)
            timer = self._timers.pop(job_id, None)
            if timer is not None:
                timer.cancel()

    @staticmethod
    def _log_diagnostic(diagnostic: DiagnosticReport) -> None:
        _LOGGER.info(
            "analysis_diagnostic",
            extra={"diagnostic": diagnostic.as_dict()},
        )

    def _default_adapter(
        self,
        submission: Submission,
        analyzer_id: str,
        context: AnalysisContext,
        cancel_event: threading.Event,
    ) -> AnalysisReport:
        if cancel_event.is_set():
            raise JobCancelled()
        report = self._analysis_service.analyze(submission, analyzer_id, context)
        if cancel_event.is_set():
            raise JobCancelled()
        return report


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _failure_class(error: Exception) -> str:
    if isinstance(error, PermanentAnalysisError):
        return "permanent"
    if isinstance(error, (TransientAnalysisError, TimeoutError, ConnectionError)):
        return "transient"
    return "permanent"


def benchmark_execution(
    task_count: int = 20,
    workers: int = 3,
    io_delay_seconds: float = 0.01,
    cpu_iterations: int = 2_000_000,
) -> dict[str, object]:
    if task_count < 1 or workers < 1:
        raise ValueError("task_count and workers must be at least 1")
    if (
        not math.isfinite(io_delay_seconds)
        or io_delay_seconds < 0
        or cpu_iterations < 1
    ):
        raise ValueError("workload parameters are out of range")

    io_inputs = [io_delay_seconds] * task_count
    cpu_inputs = [cpu_iterations] * task_count
    results = {
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cpu": platform.processor() or platform.machine() or "unknown",
        },
        "parameters": {
            "task_count": task_count,
            "workers": workers,
            "io_delay_seconds": io_delay_seconds,
            "cpu_iterations": cpu_iterations,
        },
        "io_workload": {
            "sequential": _measure(_delayed_work, io_inputs),
            "threads": _measure_pool(
                ThreadPoolExecutor, _delayed_work, io_inputs, workers
            ),
        },
        "cpu_workload": {
            "sequential": _measure(_cpu_work, cpu_inputs),
            "processes": _measure_pool(ProcessPoolExecutor, _cpu_work, cpu_inputs, workers),
        },
    }
    return results


def _measure(
    function: Callable[[float | int], int],
    inputs: list[float | int],
) -> dict[str, float | int]:
    started = time.perf_counter()
    errors = 0
    completed = 0
    for item in inputs:
        try:
            function(item)
            completed += 1
        except Exception:
            errors += 1
    return _measurement_result(started, completed, errors)


def _measure_pool(
    executor_type: type[ThreadPoolExecutor] | type[ProcessPoolExecutor],
    function: Callable[[float | int], int],
    inputs: list[float | int],
    workers: int,
) -> dict[str, float | int]:
    started = time.perf_counter()
    errors = 0
    completed = 0
    with executor_type(max_workers=workers) as executor:
        futures = [executor.submit(function, item) for item in inputs]
        for future in futures:
            try:
                future.result()
                completed += 1
            except Exception:
                errors += 1
    return _measurement_result(started, completed, errors)


def _measurement_result(
    started: float, completed: int, errors: int
) -> dict[str, float | int]:
    elapsed = time.perf_counter() - started
    return {
        "wall_time_ms": elapsed * 1000,
        "completed": completed,
        "errors": errors,
        "throughput_per_second": completed / elapsed if elapsed else 0.0,
    }


def _delayed_work(delay_seconds: float | int) -> int:
    time.sleep(float(delay_seconds))
    return 1


def _cpu_work(iterations: float | int) -> int:
    value = 0
    for index in range(int(iterations)):
        value = (value * 33 + index) % 1_000_003
    return value
