"""Контракт и in-memory хранилище заданий анализа."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Protocol
from uuid import uuid4

from .analysis import AnalysisReport
from .jobs import AnalysisJob, DiagnosticReport, JobResult, JobStatus
from .models import Submission


class IdempotencyConflict(ValueError):
    """Ключ идемпотентности повторно использован для другого запроса."""


class SubmissionConflict(ValueError):
    """Идентификатор сдачи уже сохранён с другим содержимым."""


class AnalysisJobRepository(Protocol):
    def enqueue(
        self,
        submission: Submission,
        analyzer_id: str,
        config_hash: str,
        idempotency_key: str,
        attempt_no: int = 1,
        job_id: str | None = None,
    ) -> tuple[AnalysisJob, bool]: ...

    def mark_running(self, job_id: str) -> AnalysisJob: ...

    def begin_retry(self, job_id: str) -> AnalysisJob: ...

    def finish(
        self,
        job_id: str,
        status: JobStatus,
        report: AnalysisReport | None = None,
        error: str | None = None,
        diagnostic: DiagnosticReport | None = None,
    ) -> AnalysisJob: ...

    def record_diagnostic(self, diagnostic: DiagnosticReport) -> None: ...

    def diagnostics(self, job_id: str | None = None) -> list[DiagnosticReport]: ...

    def recover_incomplete(self, max_attempts: int) -> list[AnalysisJob]: ...

    def get_job(self, job_id: str) -> AnalysisJob: ...

    def get_submission(self, submission_id: str) -> Submission: ...

    def get_report(self, job_id: str) -> dict[str, object] | None: ...

    def get_result(self, job_id: str) -> JobResult: ...

    def list_jobs(self, status: JobStatus | None = None) -> list[AnalysisJob]: ...

    def history(self, job_id: str) -> list[dict[str, object]]: ...


class InMemoryAnalysisRepository:

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._submissions: dict[str, Submission] = {}
        self._jobs: dict[str, AnalysisJob] = {}
        self._keys: dict[str, str] = {}
        self._reports: dict[str, AnalysisReport] = {}
        self._errors: dict[str, str | None] = {}
        self._events: dict[str, list[dict[str, object]]] = {}
        self._diagnostics: list[DiagnosticReport] = []

    def enqueue(
        self,
        submission: Submission,
        analyzer_id: str,
        config_hash: str,
        idempotency_key: str,
        attempt_no: int = 1,
        job_id: str | None = None,
    ) -> tuple[AnalysisJob, bool]:
        if not idempotency_key.strip():
            raise ValueError("idempotency_key must not be empty")
        if attempt_no < 1:
            raise ValueError("attempt_no must be at least 1")
        with self._lock:
            existing_id = self._keys.get(idempotency_key)
            if existing_id is not None:
                existing = self._jobs[existing_id]
                same_request = (
                    existing.submission_hash == submission.content_hash
                    and existing.analyzer_id == analyzer_id
                    and existing.config_hash == config_hash
                )
                if not same_request:
                    raise IdempotencyConflict(
                        "idempotency_key was already used for a different request"
                    )
                return existing, False

            existing_submission = self._submissions.get(submission.submission_id)
            if (
                existing_submission is not None
                and existing_submission.content_hash != submission.content_hash
            ):
                raise SubmissionConflict(
                    "submission_id already exists with different content: "
                    f"{submission.submission_id}"
                )
            job = AnalysisJob(
                job_id=job_id or str(uuid4()),
                submission_id=submission.submission_id,
                submission_hash=submission.content_hash,
                analyzer_id=analyzer_id,
                config_hash=config_hash,
                idempotency_key=idempotency_key,
                attempt_no=attempt_no,
            )
            if job.job_id in self._jobs:
                raise ValueError(f"duplicate job_id: {job.job_id}")
            self._submissions[submission.submission_id] = submission
            self._jobs[job.job_id] = job
            self._keys[idempotency_key] = job.job_id
            self._errors[job.job_id] = None
            self._events[job.job_id] = []
            self._record_event(job.job_id, JobStatus.QUEUED, None)
            return job, True

    def mark_running(self, job_id: str) -> AnalysisJob:
        with self._lock:
            job = self.get_job(job_id)
            if job.status != JobStatus.QUEUED:
                raise ValueError(f"job is not queued: {job_id}")
            running = _replace_job(
                job,
                JobStatus.RUNNING,
                started_at=_now(),
                execution_attempt=job.execution_attempt + 1,
            )
            self._jobs[job_id] = running
            self._record_event(job_id, JobStatus.RUNNING, None)
            return running

    def begin_retry(self, job_id: str) -> AnalysisJob:
        with self._lock:
            job = self.get_job(job_id)
            if job.status != JobStatus.RUNNING:
                raise ValueError(f"job is not running: {job_id}")
            retried = _replace_job(
                job,
                JobStatus.RUNNING,
                execution_attempt=job.execution_attempt + 1,
            )
            self._jobs[job_id] = retried
            self._record_event(job_id, JobStatus.RUNNING, "retrying transient failure")
            return retried

    def finish(
        self,
        job_id: str,
        status: JobStatus,
        report: AnalysisReport | None = None,
        error: str | None = None,
        diagnostic: DiagnosticReport | None = None,
    ) -> AnalysisJob:
        if status in {JobStatus.QUEUED, JobStatus.RUNNING}:
            raise ValueError("finish requires a terminal status")
        if status == JobStatus.SUCCEEDED and report is None:
            raise ValueError("a succeeded job must have an analysis report")
        if status != JobStatus.SUCCEEDED and report is not None:
            raise ValueError("only a succeeded job can have an analysis report")
        with self._lock:
            job = self.get_job(job_id)
            if job.status not in {JobStatus.QUEUED, JobStatus.RUNNING}:
                if job.status == status:
                    return job
                raise ValueError(f"job is already terminal: {job_id}")
            finished = _replace_job(job, status, finished_at=_now())
            self._jobs[job_id] = finished
            self._errors[job_id] = error
            if report is not None:
                self._reports[job_id] = report
            if diagnostic is not None:
                self._diagnostics.append(diagnostic)
            self._record_event(job_id, status, error)
            return finished

    def record_diagnostic(self, diagnostic: DiagnosticReport) -> None:
        with self._lock:
            self._diagnostics.append(diagnostic)

    def diagnostics(self, job_id: str | None = None) -> list[DiagnosticReport]:
        with self._lock:
            return [
                diagnostic
                for diagnostic in self._diagnostics
                if job_id is None or diagnostic.job_id == job_id
            ]

    def recover_incomplete(self, max_attempts: int) -> list[AnalysisJob]:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        with self._lock:
            recovered = []
            for job_id, job in tuple(self._jobs.items()):
                if job.status != JobStatus.RUNNING:
                    continue
                if job_id in self._reports:
                    succeeded = _replace_job(
                        job,
                        JobStatus.SUCCEEDED,
                        finished_at=_now(),
                    )
                    self._jobs[job_id] = succeeded
                    self._record_event(
                        job_id,
                        JobStatus.SUCCEEDED,
                        "recovered previously committed report",
                    )
                    recovered.append(succeeded)
                elif job.execution_attempt >= max_attempts:
                    failed = _replace_job(
                        job,
                        JobStatus.FAILED,
                        finished_at=_now(),
                    )
                    self._jobs[job_id] = failed
                    self._errors[job_id] = "attempt limit reached before process restart"
                    self._record_event(job_id, JobStatus.FAILED, self._errors[job_id])
                    recovered.append(failed)
                else:
                    queued = _replace_job(job, JobStatus.QUEUED)
                    self._jobs[job_id] = queued
                    self._record_event(job_id, JobStatus.QUEUED, "requeued after restart")
                    recovered.append(queued)
            return recovered

    def get_job(self, job_id: str) -> AnalysisJob:
        with self._lock:
            try:
                return self._jobs[job_id]
            except KeyError:
                raise KeyError(f"unknown job: {job_id}") from None

    def get_submission(self, submission_id: str) -> Submission:
        with self._lock:
            try:
                return self._submissions[submission_id]
            except KeyError:
                raise KeyError(f"unknown submission: {submission_id}") from None

    def get_report(self, job_id: str) -> dict[str, object] | None:
        with self._lock:
            report = self._reports.get(job_id)
            return report.as_dict() if report is not None else None

    def get_result(self, job_id: str) -> JobResult:
        with self._lock:
            return JobResult(
                self.get_job(job_id),
                self._reports.get(job_id),
                self._errors.get(job_id),
            )

    def list_jobs(self, status: JobStatus | None = None) -> list[AnalysisJob]:
        with self._lock:
            jobs = list(self._jobs.values())
            return [job for job in jobs if status is None or job.status == status]

    def history(self, job_id: str) -> list[dict[str, object]]:
        with self._lock:
            self.get_job(job_id)
            return [dict(event) for event in self._events[job_id]]

    def _record_event(
        self,
        job_id: str,
        status: JobStatus,
        details: str | None,
    ) -> None:
        self._events[job_id].append(
            {
                "status": status.value,
                "changed_at": _now().isoformat(),
                "details": details,
            }
        )


def _replace_job(
    job: AnalysisJob,
    status: JobStatus,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    execution_attempt: int | None = None,
) -> AnalysisJob:
    return AnalysisJob(
        job_id=job.job_id,
        submission_id=job.submission_id,
        submission_hash=job.submission_hash,
        analyzer_id=job.analyzer_id,
        config_hash=job.config_hash,
        idempotency_key=job.idempotency_key,
        correlation_id=job.correlation_id,
        status=status,
        attempt_no=job.attempt_no,
        execution_attempt=(
            job.execution_attempt
            if execution_attempt is None
            else execution_attempt
        ),
        created_at=job.created_at,
        started_at=started_at if started_at is not None else job.started_at,
        finished_at=finished_at,
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)
