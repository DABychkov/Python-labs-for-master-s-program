import json
import sqlite3

import pytest

from lab_system.analysis import AnalysisReport, Assignment, Evidence
from lab_system.job_repository import InMemoryAnalysisRepository
from lab_system.jobs import AnalysisJobExecutor, JobStatus
from lab_system.jobs_cli import main
from lab_system.parser import parse_submission
from lab_system.sqlite_repository import (
    IdempotencyConflict,
    SQLiteAnalysisRepository,
    SubmissionConflict,
)
from lab_system.sources import InMemoryAnalysisContext


def _submission(submission_id: str = "sub-1", code: str = "print('ok')\n"):
    return parse_submission(
        {
            "submission_id": submission_id,
            "assignment_id": "lab-1",
            "student_id": f"student-{submission_id}",
            "submitted_at": "2026-11-12T12:00:00+03:00",
            "text": "text",
            "code": code,
            "ai_declaration": {"used": False, "description": ""},
        }
    )


def _report():
    return AnalysisReport(
        analyzer_id="test",
        analyzer_version="1",
        score=0.75,
        similarity=None,
        rubric_feedback=("completed",),
        evidence=(Evidence("code", 1, 1, "checked"),),
    )


def _enqueue(repository, submission=None, key="request-1", analyzer="test", config="cfg", attempt=1):
    return repository.enqueue(
        submission or _submission(),
        analyzer,
        config,
        key,
        attempt_no=attempt,
    )


def test_idempotency_returns_existing_job_and_conflicting_payload_is_rejected(tmp_path):
    repository = SQLiteAnalysisRepository(tmp_path / "jobs.sqlite")
    original, created = _enqueue(repository)
    duplicate, duplicate_created = _enqueue(repository)

    assert created is True
    assert duplicate_created is False
    assert duplicate == original
    with pytest.raises(IdempotencyConflict):
        _enqueue(repository, key="request-1", config="different")
    with pytest.raises(SubmissionConflict):
        _enqueue(
            repository,
            submission=_submission(code="print('changed')\n"),
            key="request-2",
        )
    assert repository.get_submission(original.submission_id).code == "print('ok')\n"


def test_report_and_submission_survive_repository_reopen(tmp_path):
    database = tmp_path / "jobs.sqlite"
    repository = SQLiteAnalysisRepository(database)
    job, _ = _enqueue(repository)
    repository.mark_running(job.job_id)
    repository.finish(job.job_id, JobStatus.SUCCEEDED, report=_report())

    reopened = SQLiteAnalysisRepository(database)
    result = reopened.get_result(job.job_id)
    stored_submission = reopened.get_submission(job.submission_id)

    assert result.job.status == JobStatus.SUCCEEDED
    assert result.job.idempotency_key == "request-1"
    assert result.report == _report()
    assert stored_submission == _submission()
    assert [event["status"] for event in reopened.history(job.job_id)] == [
        "queued",
        "running",
        "succeeded",
    ]


def test_success_report_write_rolls_back_status_and_event_together(tmp_path):
    repository = SQLiteAnalysisRepository(tmp_path / "jobs.sqlite")
    job, _ = _enqueue(repository)
    repository.mark_running(job.job_id)
    connection = repository._connect()
    try:
        connection.execute(
            """
            CREATE TRIGGER reject_report BEFORE INSERT ON analysis_reports
            BEGIN SELECT RAISE(ABORT, 'injected report write failure'); END
            """
        )
    finally:
        connection.close()

    with pytest.raises(sqlite3.IntegrityError, match="injected report write failure"):
        repository.finish(job.job_id, JobStatus.SUCCEEDED, report=_report())

    assert repository.get_job(job.job_id).status == JobStatus.RUNNING
    assert repository.get_report(job.job_id) is None
    assert [event["status"] for event in repository.history(job.job_id)] == [
        "queued",
        "running",
    ]


def test_retry_preserves_prior_attempt_and_increments_attempt_number(tmp_path):
    repository = SQLiteAnalysisRepository(tmp_path / "jobs.sqlite")
    first, _ = _enqueue(repository)
    repository.mark_running(first.job_id)
    repository.finish(first.job_id, JobStatus.FAILED, error="temporary failure")

    retry, created = _enqueue(
        repository,
        key="request-2",
        attempt=first.attempt_no + 1,
    )

    assert created is True
    assert retry.job_id != first.job_id
    assert retry.attempt_no == 2
    assert retry.status == JobStatus.QUEUED
    assert repository.get_job(first.job_id).status == JobStatus.FAILED
    assert len(repository.list_jobs()) == 2


def test_persistent_cli_commands_share_database_between_invocations(tmp_path, capsys):
    database = tmp_path / "jobs.sqlite"
    submission_path = tmp_path / "submission.json"
    submission_path.write_text(
        json.dumps(_submission().as_dict()),
        encoding="utf-8",
    )
    assignments_path = tmp_path / "assignments.json"
    assignments_path.write_text(
        json.dumps({"lab-1": {"title": "Lab 1", "allowed_templates": []}}),
        encoding="utf-8",
    )

    assert main(
        [
            "--db",
            str(database),
            "submit",
            str(submission_path),
            "--assignments",
            str(assignments_path),
            "--analyzer",
            "length",
            "--idempotency-key",
            "cli-request",
        ]
    ) == 0
    submitted = json.loads(capsys.readouterr().out)
    job_id = submitted["job"]["job_id"]
    assert submitted["created"] is True

    assert main(
        [
            "--db",
            str(database),
            "analyze",
            "--assignments",
            str(assignments_path),
        ]
    ) == 0
    analyzed = json.loads(capsys.readouterr().out)
    assert analyzed["statuses"]["succeeded"] == 1
    assert analyzed["remaining_queued"] == 0

    assert main(["--db", str(database), "status", job_id]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["job"]["status"] == "succeeded"
    assert [event["status"] for event in status["history"]] == [
        "queued",
        "running",
        "succeeded",
    ]

    assert main(["--db", str(database), "report", job_id]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["report"]["analyzer_id"] == "length"
    assert report["job"]["job_id"] == job_id


def test_cli_retry_creates_a_new_attempt_without_replacing_failed_job(
    tmp_path,
    capsys,
):
    database = tmp_path / "jobs.sqlite"
    submission_path = tmp_path / "submission.json"
    submission_path.write_text(
        json.dumps(_submission().as_dict()),
        encoding="utf-8",
    )
    assignments_path = tmp_path / "assignments.json"
    assignments_path.write_text(json.dumps({}), encoding="utf-8")

    assert main(
        [
            "--db",
            str(database),
            "submit",
            str(submission_path),
            "--assignments",
            str(assignments_path),
            "--analyzer",
            "unknown",
            "--idempotency-key",
            "failed-request",
        ]
    ) == 0
    first = json.loads(capsys.readouterr().out)["job"]
    assert main(
        [
            "--db",
            str(database),
            "analyze",
            "--assignments",
            str(assignments_path),
        ]
    ) == 1
    assert json.loads(capsys.readouterr().out)["statuses"]["failed"] == 1

    assert main(
        [
            "--db",
            str(database),
            "submit",
            str(submission_path),
            "--assignments",
            str(assignments_path),
            "--analyzer",
            "unknown",
            "--idempotency-key",
            "retry-request",
            "--retry-of",
            first["job_id"],
        ]
    ) == 0
    second = json.loads(capsys.readouterr().out)["job"]

    assert second["job_id"] != first["job_id"]
    assert second["attempt_no"] == 2
    repository = SQLiteAnalysisRepository(database)
    assert repository.get_job(first["job_id"]).status == JobStatus.FAILED
    assert repository.get_job(second["job_id"]).status == JobStatus.QUEUED


def test_persistent_executor_uses_existing_idempotent_job(tmp_path):
    repository = SQLiteAnalysisRepository(tmp_path / "jobs.sqlite")
    context = InMemoryAnalysisContext([Assignment("lab-1", "Lab 1")])
    with AnalysisJobExecutor(
        timeout_seconds=None,
        repository=repository,
    ) as executor:
        first = executor.submit(
            _submission(),
            "length",
            context,
            "cfg",
            idempotency_key="same",
        )
        assert executor.wait_all()[0].job.status == JobStatus.SUCCEEDED

    with AnalysisJobExecutor(timeout_seconds=None, repository=repository) as executor:
        duplicate = executor.submit(
            _submission(),
            "length",
            context,
            "cfg",
            idempotency_key="same",
        )
        assert duplicate.job_id == first.job_id
        assert executor.wait_all()[0].job.status == JobStatus.SUCCEEDED


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_analysis_repository_contract_is_shared_by_both_backends(tmp_path, backend):
    repository = (
        InMemoryAnalysisRepository()
        if backend == "memory"
        else SQLiteAnalysisRepository(tmp_path / "jobs.sqlite")
    )
    job, created = _enqueue(repository, analyzer="length", config="contract")
    context = InMemoryAnalysisContext([Assignment("lab-1", "Lab 1")])

    with AnalysisJobExecutor(timeout_seconds=None, repository=repository) as executor:
        executor.run_queued(job, repository.get_submission(job.submission_id), context)
        result = executor.wait_all()[0]

    assert created is True
    assert result.job.status == JobStatus.SUCCEEDED
    assert result.report is not None
    assert repository.get_result(job.job_id).report == result.report
    assert [event["status"] for event in repository.history(job.job_id)] == [
        "queued",
        "running",
        "succeeded",
    ]
