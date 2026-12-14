"""SQLite-хранилище сдач, заданий анализа и их отчётов."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Generator, TypeVar
from uuid import uuid4

from .analysis import AnalysisReport, Evidence
from .job_repository import IdempotencyConflict, SubmissionConflict
from .jobs import AnalysisJob, DiagnosticReport, JobResult, JobStatus
from .models import Submission
from .parser import parse_submission
from .teacher_decision import TeacherDecision, TeacherOutcome

T = TypeVar("T")


class SQLiteAnalysisRepository:
    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)
        if str(self.database_path) != ":memory:":
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            raise ValueError("SQLiteAnalysisRepository requires a persistent file path")
        self._create_schema()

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
        proposed = AnalysisJob(
            job_id=job_id or _new_job_id(),
            submission_id=submission.submission_id,
            submission_hash=submission.content_hash,
            analyzer_id=analyzer_id,
            config_hash=config_hash,
            idempotency_key=idempotency_key,
            attempt_no=attempt_no,
        )

        def operation(connection: sqlite3.Connection) -> tuple[AnalysisJob, bool]:
            existing_request = connection.execute(
                """
                SELECT job_id, submission_hash, analyzer_id, config_hash
                FROM analysis_jobs WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
            if existing_request is not None:
                same_request = (
                    existing_request["submission_hash"] == submission.content_hash
                    and existing_request["analyzer_id"] == analyzer_id
                    and existing_request["config_hash"] == config_hash
                )
                if not same_request:
                    raise IdempotencyConflict(
                        "idempotency_key was already used for a different request"
                    )
                return self._get_job(connection, existing_request["job_id"]), False

            existing_submission = connection.execute(
                "SELECT content_hash FROM submissions WHERE submission_id = ?",
                (submission.submission_id,),
            ).fetchone()
            if (
                existing_submission is not None
                and existing_submission["content_hash"] != submission.content_hash
            ):
                raise SubmissionConflict(
                    f"submission_id already exists with different content: "
                    f"{submission.submission_id}"
                )
            if existing_submission is None:
                self._insert_submission(connection, submission)

            connection.execute(
                """
                INSERT INTO analysis_jobs (
                    job_id, submission_id, submission_hash, analyzer_id,
                    config_hash, idempotency_key, correlation_id, status,
                    attempt_no, execution_attempt, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proposed.job_id,
                    proposed.submission_id,
                    proposed.submission_hash,
                    proposed.analyzer_id,
                    proposed.config_hash,
                    idempotency_key,
                    proposed.correlation_id,
                    proposed.status.value,
                    proposed.attempt_no,
                    proposed.execution_attempt,
                    proposed.created_at.isoformat(),
                ),
            )
            self._insert_event(connection, proposed.job_id, proposed.status, None)
            return proposed, True

        return self._write(operation)

    def mark_running(self, job_id: str) -> AnalysisJob:
        started_at = _now_iso()

        def operation(connection: sqlite3.Connection) -> AnalysisJob:
            cursor = connection.execute(
                """
                UPDATE analysis_jobs
                SET status = ?, started_at = ?, finished_at = NULL, error = NULL,
                    execution_attempt = execution_attempt + 1
                WHERE job_id = ? AND status = ?
                """,
                (
                    JobStatus.RUNNING.value,
                    started_at,
                    job_id,
                    JobStatus.QUEUED.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"job is not queued: {job_id}")
            self._insert_event(connection, job_id, JobStatus.RUNNING, None)
            return self._get_job(connection, job_id)

        return self._write(operation)

    def begin_retry(self, job_id: str) -> AnalysisJob:
        def operation(connection: sqlite3.Connection) -> AnalysisJob:
            cursor = connection.execute(
                """
                UPDATE analysis_jobs
                SET execution_attempt = execution_attempt + 1
                WHERE job_id = ? AND status = ?
                """,
                (job_id, JobStatus.RUNNING.value),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"job is not running: {job_id}")
            self._insert_event(
                connection,
                job_id,
                JobStatus.RUNNING,
                "retrying transient failure",
            )
            return self._get_job(connection, job_id)

        return self._write(operation)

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
        finished_at = _now_iso()

        def operation(connection: sqlite3.Connection) -> AnalysisJob:
            current = self._get_job(connection, job_id)
            if current.status not in {JobStatus.QUEUED, JobStatus.RUNNING}:
                if current.status == status:
                    return current
                raise ValueError(f"job is already terminal: {job_id}")
            if report is not None:
                report_json = json.dumps(
                    report.as_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                existing_report = connection.execute(
                    "SELECT report_json FROM analysis_reports WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if existing_report is None:
                    connection.execute(
                        """
                        INSERT INTO analysis_reports (job_id, report_json, created_at)
                        VALUES (?, ?, ?)
                        """,
                        (job_id, report_json, finished_at),
                    )
                elif existing_report["report_json"] != report_json:
                    raise ValueError(
                        f"job already has a different canonical report: {job_id}"
                    )
            if diagnostic is not None:
                self._insert_diagnostic(connection, diagnostic)
            connection.execute(
                """
                UPDATE analysis_jobs SET status = ?, finished_at = ?, error = ?
                WHERE job_id = ?
                """,
                (status.value, finished_at, error, job_id),
            )
            self._insert_event(connection, job_id, status, error)
            return self._get_job(connection, job_id)

        return self._write(operation)

    def record_diagnostic(self, diagnostic: DiagnosticReport) -> None:
        self._write(
            lambda connection: self._insert_diagnostic(connection, diagnostic)
        )

    def diagnostics(self, job_id: str | None = None) -> list[DiagnosticReport]:
        with self._read() as connection:
            if job_id is None:
                rows = connection.execute(
                    "SELECT report_json FROM diagnostic_reports ORDER BY sequence"
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT report_json FROM diagnostic_reports
                    WHERE job_id = ? ORDER BY sequence
                    """,
                    (job_id,),
                ).fetchall()
            return [
                _diagnostic_from_dict(json.loads(row["report_json"]))
                for row in rows
            ]

    def add_teacher_decision(
        self,
        report_id: str,
        teacher_id: str,
        outcome: TeacherOutcome | str,
        rationale: str = "",
    ) -> TeacherDecision:
        decision = TeacherDecision(
            report_id=report_id,
            teacher_id=teacher_id,
            outcome=TeacherOutcome(outcome),
            rationale=rationale,
        )

        def operation(connection: sqlite3.Connection) -> TeacherDecision:
            report = connection.execute(
                "SELECT job_id FROM analysis_reports WHERE job_id = ?",
                (report_id,),
            ).fetchone()
            if report is None:
                raise KeyError(f"unknown analysis report: {report_id}")
            connection.execute(
                """
                INSERT INTO teacher_decisions (
                    decision_id, report_id, teacher_id, outcome, rationale,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    decision.decision_id,
                    decision.report_id,
                    decision.teacher_id,
                    decision.outcome.value,
                    decision.rationale,
                    decision.created_at.isoformat(),
                ),
            )
            return decision

        return self._write(operation)

    def list_teacher_decisions(self, report_id: str) -> list[TeacherDecision]:
        with self._read() as connection:
            report = connection.execute(
                "SELECT job_id FROM analysis_reports WHERE job_id = ?",
                (report_id,),
            ).fetchone()
            if report is None:
                raise KeyError(f"unknown analysis report: {report_id}")
            rows = connection.execute(
                """
                SELECT decision_id, report_id, teacher_id, outcome, rationale,
                       created_at
                FROM teacher_decisions
                WHERE report_id = ?
                ORDER BY created_at, rowid
                """,
                (report_id,),
            ).fetchall()
            return [
                TeacherDecision(
                    decision_id=row["decision_id"],
                    report_id=row["report_id"],
                    teacher_id=row["teacher_id"],
                    outcome=TeacherOutcome(row["outcome"]),
                    rationale=row["rationale"],
                    created_at=datetime.fromisoformat(row["created_at"]),
                )
                for row in rows
            ]

    def backup_to(self, backup_path: Path) -> Path:
        destination_path = Path(backup_path)
        if destination_path.resolve() == self.database_path.resolve():
            raise ValueError("backup destination must differ from the database")
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        destination = sqlite3.connect(str(destination_path))
        try:
            with self._read() as source:
                source.backup(destination)
        finally:
            destination.close()
        return destination_path

    def restore_from(self, backup_path: Path) -> None:
        source_path = Path(backup_path)
        if source_path.resolve() == self.database_path.resolve():
            raise ValueError("restore source must differ from the database")
        if not source_path.is_file():
            raise FileNotFoundError(f"SQLite backup does not exist: {source_path}")
        source = sqlite3.connect(str(source_path))
        try:
            source.row_factory = sqlite3.Row
            integrity = source.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise ValueError(f"SQLite backup is not healthy: {integrity}")
            tables = {
                row["name"]
                for row in source.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            required_tables = {
                "analysis_jobs",
                "analysis_reports",
                "submissions",
                "teacher_decisions",
                "diagnostic_reports",
                "job_status_events",
            }
            if not required_tables.issubset(tables):
                raise ValueError("SQLite backup does not contain the application schema")
            destination = self._connect()
            try:
                source.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()

    def recover_incomplete(self, max_attempts: int) -> list[AnalysisJob]:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        recovered_at = _now_iso()

        def operation(connection: sqlite3.Connection) -> list[AnalysisJob]:
            rows = connection.execute(
                "SELECT * FROM analysis_jobs WHERE status = ?",
                (JobStatus.RUNNING.value,),
            ).fetchall()
            recovered: list[AnalysisJob] = []
            for row in rows:
                job_id = row["job_id"]
                report_row = connection.execute(
                    "SELECT report_json FROM analysis_reports WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if report_row is not None:
                    connection.execute(
                        """
                        UPDATE analysis_jobs
                        SET status = ?, finished_at = ?, error = NULL
                        WHERE job_id = ?
                        """,
                        (JobStatus.SUCCEEDED.value, recovered_at, job_id),
                    )
                    self._insert_event(
                        connection,
                        job_id,
                        JobStatus.SUCCEEDED,
                        "recovered previously committed report",
                    )
                elif row["execution_attempt"] >= max_attempts:
                    error_code = "interrupted_attempt_limit"
                    details = "attempt limit reached before CLI restart"
                    connection.execute(
                        """
                        UPDATE analysis_jobs
                        SET status = ?, finished_at = ?, error = ?
                        WHERE job_id = ?
                        """,
                        (JobStatus.FAILED.value, recovered_at, details, job_id),
                    )
                    self._insert_diagnostic(
                        connection,
                        DiagnosticReport(
                            correlation_id=row["correlation_id"],
                            job_id=job_id,
                            attempt_no=row["attempt_no"],
                            execution_attempt=row["execution_attempt"],
                            status=JobStatus.FAILED.value,
                            duration_ms=0.0,
                            error_code=error_code,
                            analyzer_version=None,
                            failure_class="transient",
                        ),
                    )
                    self._insert_event(
                        connection,
                        job_id,
                        JobStatus.FAILED,
                        details,
                    )
                else:
                    details = "requeued after interrupted CLI attempt"
                    connection.execute(
                        """
                        UPDATE analysis_jobs
                        SET status = ?, started_at = NULL, finished_at = NULL, error = NULL
                        WHERE job_id = ?
                        """,
                        (JobStatus.QUEUED.value, job_id),
                    )
                    self._insert_diagnostic(
                        connection,
                        DiagnosticReport(
                            correlation_id=row["correlation_id"],
                            job_id=job_id,
                            attempt_no=row["attempt_no"],
                            execution_attempt=row["execution_attempt"],
                            status="recovered",
                            duration_ms=0.0,
                            error_code="cli_interrupted",
                            analyzer_version=None,
                            failure_class="transient",
                        ),
                    )
                    self._insert_event(
                        connection,
                        job_id,
                        JobStatus.QUEUED,
                        details,
                    )
                recovered.append(self._get_job(connection, job_id))
            return recovered

        return self._write(operation)

    def get_job(self, job_id: str) -> AnalysisJob:
        with self._read() as connection:
            return self._get_job(connection, job_id)

    def get_submission(self, submission_id: str) -> Submission:
        with self._read() as connection:
            row = connection.execute(
                "SELECT * FROM submissions WHERE submission_id = ?",
                (submission_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown submission: {submission_id}")
            submission = parse_submission(
                {
                    "submission_id": row["submission_id"],
                    "assignment_id": row["assignment_id"],
                    "student_id": row["student_id"],
                    "submitted_at": row["submitted_at"],
                    "text": row["text"],
                    "code": row["code"],
                    "ai_declaration": {
                        "used": bool(row["ai_used"]),
                        "description": row["ai_description"],
                    },
                }
            )
            if submission.content_hash != row["content_hash"]:
                raise RuntimeError(
                    f"stored submission hash mismatch: {submission_id}"
                )
            return submission

    def get_report(self, job_id: str) -> dict[str, object] | None:
        with self._read() as connection:
            row = connection.execute(
                "SELECT report_json FROM analysis_reports WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return json.loads(row["report_json"]) if row is not None else None

    def get_result(self, job_id: str) -> JobResult:
        with self._read() as connection:
            job = self._get_job(connection, job_id)
            report_row = connection.execute(
                "SELECT report_json FROM analysis_reports WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            report = (
                _report_from_dict(json.loads(report_row["report_json"]))
                if report_row is not None
                else None
            )
            return JobResult(job, report, self._get_error(connection, job_id))

    def list_jobs(self, status: JobStatus | None = None) -> list[AnalysisJob]:
        with self._read() as connection:
            if status is None:
                rows = connection.execute(
                    "SELECT job_id FROM analysis_jobs ORDER BY created_at, rowid"
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT job_id FROM analysis_jobs
                    WHERE status = ? ORDER BY created_at, rowid
                    """,
                    (status.value,),
                ).fetchall()
            return [self._get_job(connection, row["job_id"]) for row in rows]

    def history(self, job_id: str) -> list[dict[str, object]]:
        with self._read() as connection:
            self._get_job(connection, job_id)
            rows = connection.execute(
                """
                SELECT status, changed_at, details FROM job_status_events
                WHERE job_id = ? ORDER BY sequence
                """,
                (job_id,),
            ).fetchall()
            return [
                {
                    "status": row["status"],
                    "changed_at": row["changed_at"],
                    "details": row["details"],
                }
                for row in rows
            ]

    def _create_schema(self) -> None:
        schema = (
            """
        CREATE TABLE IF NOT EXISTS submissions (
            submission_id TEXT PRIMARY KEY,
            assignment_id TEXT NOT NULL,
            student_id TEXT NOT NULL,
            submitted_at TEXT NOT NULL,
            text TEXT NOT NULL,
            code TEXT NOT NULL,
            ai_used INTEGER NOT NULL CHECK (ai_used IN (0, 1)),
            ai_description TEXT NOT NULL,
            content_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS analysis_jobs (
            job_id TEXT PRIMARY KEY,
            submission_id TEXT NOT NULL REFERENCES submissions(submission_id),
            submission_hash TEXT NOT NULL,
            analyzer_id TEXT NOT NULL,
            config_hash TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            correlation_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL CHECK (
                status IN (
                    'queued', 'running', 'succeeded', 'failed', 'cancelled',
                    'timed_out', 'rejected'
                )
            ),
            attempt_no INTEGER NOT NULL CHECK (attempt_no >= 1),
            execution_attempt INTEGER NOT NULL DEFAULT 0 CHECK (execution_attempt >= 0),
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            error TEXT
        );
        CREATE TABLE IF NOT EXISTS analysis_reports (
            job_id TEXT PRIMARY KEY REFERENCES analysis_jobs(job_id),
            report_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS teacher_decisions (
            decision_id TEXT PRIMARY KEY,
            report_id TEXT NOT NULL REFERENCES analysis_reports(job_id),
            teacher_id TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK (
                outcome IN ('no_issue', 'needs_clarification', 'policy_violation')
            ),
            rationale TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS job_status_events (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL REFERENCES analysis_jobs(job_id),
            status TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            details TEXT
        );
        CREATE TABLE IF NOT EXISTS diagnostic_reports (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL REFERENCES analysis_jobs(job_id),
            report_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
        )

        def operation(connection: sqlite3.Connection) -> None:
            for statement in schema.split(";"):
                if statement.strip():
                    connection.execute(statement)
            columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(analysis_jobs)"
                ).fetchall()
            }
            if "correlation_id" not in columns:
                connection.execute(
                    "ALTER TABLE analysis_jobs ADD COLUMN "
                    "correlation_id TEXT NOT NULL DEFAULT ''"
                )
            if "execution_attempt" not in columns:
                connection.execute(
                    "ALTER TABLE analysis_jobs ADD COLUMN "
                    "execution_attempt INTEGER NOT NULL DEFAULT 0"
                )
            rows = connection.execute(
                "SELECT job_id FROM analysis_jobs WHERE correlation_id = ''"
            ).fetchall()
            for row in rows:
                connection.execute(
                    "UPDATE analysis_jobs SET correlation_id = ? WHERE job_id = ?",
                    (_new_job_id(), row["job_id"]),
                )

        self._write(operation)

    def _insert_submission(
        self,
        connection: sqlite3.Connection,
        submission: Submission,
    ) -> None:
        connection.execute(
            """
            INSERT INTO submissions (
                submission_id, assignment_id, student_id, submitted_at,
                text, code, ai_used, ai_description, content_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                submission.submission_id,
                submission.assignment_id,
                submission.student_id,
                submission.submitted_at.isoformat(),
                submission.text,
                submission.code,
                int(submission.ai_declaration.used),
                submission.ai_declaration.description,
                submission.content_hash,
            ),
        )

    def _insert_event(
        self,
        connection: sqlite3.Connection,
        job_id: str,
        status: JobStatus,
        details: str | None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO job_status_events (job_id, status, changed_at, details)
            VALUES (?, ?, ?, ?)
            """,
            (job_id, status.value, _now_iso(), details),
        )

    def _insert_diagnostic(
        self,
        connection: sqlite3.Connection,
        diagnostic: DiagnosticReport,
    ) -> None:
        connection.execute(
            """
            INSERT INTO diagnostic_reports (job_id, report_json, created_at)
            VALUES (?, ?, ?)
            """,
            (
                diagnostic.job_id,
                json.dumps(
                    diagnostic.as_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                diagnostic.occurred_at.isoformat(),
            ),
        )

    def _get_job(self, connection: sqlite3.Connection, job_id: str) -> AnalysisJob:
        row = connection.execute(
            "SELECT * FROM analysis_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown job: {job_id}")
        return AnalysisJob(
            job_id=row["job_id"],
            submission_id=row["submission_id"],
            submission_hash=row["submission_hash"],
            analyzer_id=row["analyzer_id"],
            config_hash=row["config_hash"],
            idempotency_key=row["idempotency_key"],
            correlation_id=row["correlation_id"],
            status=JobStatus(row["status"]),
            attempt_no=row["attempt_no"],
            execution_attempt=row["execution_attempt"],
            created_at=datetime.fromisoformat(row["created_at"]),
            started_at=(
                datetime.fromisoformat(row["started_at"])
                if row["started_at"]
                else None
            ),
            finished_at=(
                datetime.fromisoformat(row["finished_at"])
                if row["finished_at"]
                else None
            ),
        )

    def _get_error(self, connection: sqlite3.Connection, job_id: str) -> str | None:
        row = connection.execute(
            "SELECT error FROM analysis_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        return row["error"] if row is not None else None

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            str(self.database_path),
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _read(self) -> Generator[sqlite3.Connection, None, None]:
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    def _write(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            result = operation(connection)
            connection.commit()
            return result
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


def _report_from_dict(data: dict[str, object]) -> AnalysisReport:
    evidence_data = data["evidence"]
    feedback_data = data["rubric_feedback"]
    if not isinstance(evidence_data, list) or not isinstance(feedback_data, list):
        raise ValueError("stored report has an invalid shape")
    return AnalysisReport(
        analyzer_id=str(data["analyzer_id"]),
        analyzer_version=str(data["analyzer_version"]),
        score=_optional_float(data["score"]),
        similarity=_optional_float(data["similarity"]),
        rubric_feedback=tuple(str(item) for item in feedback_data),
        evidence=tuple(
            Evidence(
                source=str(item["source"]),
                line_start=int(item["line_start"]),
                line_end=int(item["line_end"]),
                explanation=str(item["explanation"]),
            )
            for item in evidence_data
            if isinstance(item, dict)
        ),
    )


def _diagnostic_from_dict(data: dict[str, object]) -> DiagnosticReport:
    return DiagnosticReport(
        correlation_id=str(data["correlation_id"]),
        job_id=str(data["job_id"]),
        attempt_no=int(data["attempt_no"]),
        execution_attempt=int(data["execution_attempt"]),
        status=str(data["status"]),
        duration_ms=float(data["duration_ms"]),
        error_code=(
            str(data["error_code"])
            if data["error_code"] is not None
            else None
        ),
        analyzer_version=(
            str(data["analyzer_version"])
            if data["analyzer_version"] is not None
            else None
        ),
        failure_class=(
            str(data["failure_class"])
            if data["failure_class"] is not None
            else None
        ),
        occurred_at=datetime.fromisoformat(str(data["occurred_at"])),
    )


def _optional_float(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_job_id() -> str:
    return str(uuid4())
