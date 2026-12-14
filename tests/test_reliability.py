import json
import logging
import sqlite3

import pytest

from lab_system.analysis import AnalysisReport, Assignment
from lab_system.analysis_service import AnalysisService
from lab_system.job_repository import InMemoryAnalysisRepository
from lab_system.jobs import (
    AnalysisJobExecutor,
    JobStatus,
    PermanentAnalysisError,
    RetryPolicy,
    TransientAnalysisError,
    configuration_hash,
)
from lab_system.jobs_cli import _results_report, main
from lab_system.parser import parse_submission
from lab_system.registry import AnalyzerRegistry
from lab_system.sources import InMemoryAnalysisContext
from lab_system.sqlite_repository import SQLiteAnalysisRepository


def _submission(submission_id: str = "sub-1", code: str = "print('ok')\n"):
    return parse_submission(
        {
            "submission_id": submission_id,
            "assignment_id": "lab-1",
            "student_id": f"student-{submission_id}",
            "submitted_at": "2026-11-12T12:00:00+03:00",
            "text": "submission",
            "code": code,
            "ai_declaration": {"used": False, "description": ""},
        }
    )


def _report():
    return AnalysisReport(
        analyzer_id="plugin",
        analyzer_version="1",
        score=None,
        similarity=None,
        rubric_feedback=("finished",),
    )


def _context():
    return InMemoryAnalysisContext([Assignment("lab-1", "Lab 1")])


def test_transient_error_retries_with_bounded_jitter_and_persists_diagnostics(
    tmp_path,
    caplog,
):
    repository = SQLiteAnalysisRepository(tmp_path / "jobs.sqlite")
    submission = _submission(code="secret-source-marker")
    job, _ = repository.enqueue(submission, "plugin", "cfg", "retry-key")
    calls = 0
    waits = []

    def adapter(submission, analyzer_id, context, cancel_event):
        nonlocal calls
        del submission, analyzer_id, context, cancel_event
        calls += 1
        raise TransientAnalysisError("temporary dependency outage")

    retry_policy = RetryPolicy(
        max_attempts=3,
        base_delay_seconds=0.1,
        max_delay_seconds=0.5,
        jitter_ratio=0.5,
        random_source=lambda: 1.0,
        wait=lambda cancel_event, delay: waits.append(delay) or False,
    )
    with caplog.at_level(logging.INFO, logger="lab_system.jobs"):
        with AnalysisJobExecutor(
            adapter=adapter,
            repository=repository,
            retry_policy=retry_policy,
            timeout_seconds=None,
        ) as executor:
            executor.run_queued(job, submission, _context())
            result = executor.wait_all()[0]

    diagnostics = repository.diagnostics(job.job_id)
    assert calls == 3
    assert waits == pytest.approx([0.15, 0.3])
    assert result.job.status == JobStatus.FAILED
    assert result.job.execution_attempt == 3
    assert result.report is None
    result_summary = _results_report([result])
    assert result_summary["retry_count"] == 2
    assert result_summary["duration_ms"] >= 0
    assert [item.error_code for item in diagnostics] == [
        "TransientAnalysisError",
        "TransientAnalysisError",
        "TransientAnalysisError",
    ]
    assert all(item.failure_class == "transient" for item in diagnostics)
    assert all(item.correlation_id == job.correlation_id for item in diagnostics)
    assert all(item.job_id == job.job_id for item in diagnostics)
    assert all(item.attempt_no == job.attempt_no for item in diagnostics)
    assert all(item.duration_ms >= 0 for item in diagnostics)
    assert "secret-source-marker" not in caplog.text
    assert "temporary dependency outage" not in caplog.text
    assert all(hasattr(record, "diagnostic") for record in caplog.records)


def test_permanent_error_is_not_retried():
    calls = 0
    repository = InMemoryAnalysisRepository()

    def adapter(submission, analyzer_id, context, cancel_event):
        nonlocal calls
        del submission, analyzer_id, context, cancel_event
        calls += 1
        raise PermanentAnalysisError("invalid plugin configuration")

    job, _ = repository.enqueue(_submission(), "plugin", "cfg", "permanent-key")
    with AnalysisJobExecutor(
        adapter=adapter,
        repository=repository,
        retry_policy=RetryPolicy(max_attempts=5, wait=lambda event, delay: False),
        timeout_seconds=None,
    ) as executor:
        executor.run_queued(job, _submission(), _context())
        result = executor.wait_all()[0]

    assert calls == 1
    assert result.job.status == JobStatus.FAILED
    assert result.job.execution_attempt == 1
    diagnostics = repository.diagnostics(job.job_id)
    assert len(diagnostics) == 1
    assert diagnostics[0].failure_class == "permanent"


def test_failing_plugin_does_not_prevent_other_jobs_or_replace_final_report(
    tmp_path,
):
    repository = SQLiteAnalysisRepository(tmp_path / "jobs.sqlite")
    context = _context()
    submissions = [
        _submission("bad", code="secret-bad-code"),
        _submission("good", code="secret-good-code"),
    ]

    class ExamplePlugin:
        analyzer_id = "plugin"
        analyzer_version = "1"

        def analyze(self, submission, analysis_context):
            del analysis_context
            if submission.submission_id == "bad":
                raise PermanentAnalysisError("plugin rejected this submission")
            return _report()

    service = AnalysisService(
        AnalyzerRegistry({"plugin": ExamplePlugin})
    )
    jobs = [
        repository.enqueue(item, "plugin", "cfg", f"key-{item.submission_id}")[0]
        for item in submissions
    ]
    with AnalysisJobExecutor(
        analysis_service=service,
        repository=repository,
        timeout_seconds=None,
    ) as executor:
        for job, submission in zip(jobs, submissions):
            executor.run_queued(job, submission, context)
        results = executor.wait_all()

    by_id = {result.job.submission_id: result for result in results}
    assert by_id["bad"].job.status == JobStatus.FAILED
    assert by_id["bad"].report is None
    assert by_id["good"].job.status == JobStatus.SUCCEEDED
    assert by_id["good"].report == _report()
    assert repository.get_report(jobs[0].job_id) is None
    assert repository.get_report(jobs[1].job_id) == _report().as_dict()
    assert len(repository.diagnostics(jobs[0].job_id)) == 1
    assert len(repository.diagnostics(jobs[1].job_id)) == 1


def test_cli_requeues_running_job_after_restart_and_keeps_final_report_unique(
    tmp_path,
    capsys,
):
    database = tmp_path / "jobs.sqlite"
    repository = SQLiteAnalysisRepository(database)
    submission = _submission()
    assignments_path = tmp_path / "assignments.json"
    assignments = {"lab-1": {"title": "Lab 1", "allowed_templates": []}}
    assignments_path.write_text(json.dumps(assignments), encoding="utf-8")
    expected_config = configuration_hash(
        {"analyzer_id": "length", "assignments": assignments}
    )
    job, _ = repository.enqueue(
        submission,
        "length",
        expected_config,
        "restart-key",
    )
    repository.mark_running(job.job_id)

    args = [
        "--db",
        str(database),
        "analyze",
        "--assignments",
        str(assignments_path),
    ]
    assert main(args) == 0
    first_run = json.loads(capsys.readouterr().out)
    assert first_run["recovered_jobs"][0]["status"] == "queued"
    assert first_run["statuses"]["succeeded"] == 1
    assert repository.get_job(job.job_id).execution_attempt == 2
    assert [item.error_code for item in repository.diagnostics(job.job_id)] == [
        "cli_interrupted",
        None,
    ]
    assert main(
        ["--db", str(database), "diagnostics", job.job_id]
    ) == 0
    diagnostic_output = json.loads(capsys.readouterr().out)["diagnostics"]
    assert diagnostic_output[0]["error_code"] == "cli_interrupted"
    assert diagnostic_output[-1]["analyzer_version"] == "1.0"

    persisted_report = repository.get_report(job.job_id)
    assert main(args) == 0
    second_run = json.loads(capsys.readouterr().out)
    assert second_run["total"] == 0
    assert repository.get_report(job.job_id) == persisted_report
    with repository._read() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM analysis_reports WHERE job_id = ?",
            (job.job_id,),
        ).fetchone()[0] == 1


def test_saved_report_is_not_reprocessed_when_cli_restarts(tmp_path, capsys):
    database = tmp_path / "jobs.sqlite"
    repository = SQLiteAnalysisRepository(database)
    assignments = {"lab-1": {"title": "Lab 1", "allowed_templates": []}}
    assignments_path = tmp_path / "assignments.json"
    assignments_path.write_text(json.dumps(assignments), encoding="utf-8")
    expected_config = configuration_hash(
        {"analyzer_id": "length", "assignments": assignments}
    )
    job, _ = repository.enqueue(
        _submission(),
        "length",
        expected_config,
        "saved-key",
    )
    repository.mark_running(job.job_id)
    repository.finish(job.job_id, JobStatus.SUCCEEDED, report=_report())
    report_before = repository.get_report(job.job_id)

    assert main(
        [
            "--db",
            str(database),
            "analyze",
            "--assignments",
            str(assignments_path),
        ]
    ) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["total"] == 0
    assert repository.get_report(job.job_id) == report_before
    with repository._read() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM analysis_reports WHERE job_id = ?",
            (job.job_id,),
        ).fetchone()[0] == 1


def test_cli_recovers_report_saved_before_success_acknowledgement(tmp_path, capsys):
    database = tmp_path / "jobs.sqlite"
    repository = SQLiteAnalysisRepository(database)
    assignments = {"lab-1": {"title": "Lab 1", "allowed_templates": []}}
    assignments_path = tmp_path / "assignments.json"
    assignments_path.write_text(json.dumps(assignments), encoding="utf-8")
    expected_config = configuration_hash(
        {"analyzer_id": "length", "assignments": assignments}
    )
    job, _ = repository.enqueue(
        _submission(),
        "length",
        expected_config,
        "saved-before-ack-key",
    )
    repository.mark_running(job.job_id)

    connection = sqlite3.connect(database)
    try:
        connection.execute(
            """
            INSERT INTO analysis_reports (job_id, report_json, created_at)
            VALUES (?, ?, '2026-12-14T00:00:00+00:00')
            """,
            (
                job.job_id,
                json.dumps(_report().as_dict(), ensure_ascii=False),
            ),
        )
        connection.commit()
    finally:
        connection.close()

    assert main(
        [
            "--db",
            str(database),
            "analyze",
            "--assignments",
            str(assignments_path),
        ]
    ) == 0
    recovered = json.loads(capsys.readouterr().out)

    assert recovered["recovered_jobs"][0]["status"] == "succeeded"
    assert recovered["statuses"]["succeeded"] == 1
    assert repository.get_report(job.job_id) == _report().as_dict()
    with repository._read() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM analysis_reports WHERE job_id = ?",
            (job.job_id,),
        ).fetchone()[0] == 1
