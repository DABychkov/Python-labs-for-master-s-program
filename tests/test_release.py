import json

import pytest

from lab_system import Analyzer, AnalysisContext, AnalysisReport, Submission
from lab_system.analysis import Assignment, Evidence
from lab_system.analysis_service import AnalysisService
from lab_system.jobs import AnalysisJobExecutor, JobStatus
from lab_system.jobs_cli import main
from lab_system.parser import parse_submission
from lab_system.registry import AnalyzerRegistry
from lab_system.sources import InMemoryAnalysisContext
from lab_system.sqlite_repository import SQLiteAnalysisRepository
from lab_system.teacher_decision import TeacherOutcome


def _submission(submission_id: str = "sub-release"):
    return parse_submission(
        {
            "submission_id": submission_id,
            "assignment_id": "lab-1",
            "student_id": f"student-{submission_id}",
            "submitted_at": "2026-11-12T12:00:00+03:00",
            "text": "Release demonstration",
            "code": "print('release')\n",
            "ai_declaration": {"used": True, "description": "Used for formatting"},
        }
    )


def _report():
    return AnalysisReport(
        analyzer_id="release-plugin",
        analyzer_version="1.0",
        score=None,
        similarity=None,
        rubric_feedback=("Manual review is required.",),
        evidence=(Evidence("code", 1, 1, "Example evidence."),),
    )


def test_documented_plugin_contract_runs_without_creating_teacher_decision(
    tmp_path,
):
    class ReleasePlugin:
        analyzer_id = "release-plugin"
        analyzer_version = "1.0"

        def analyze(
            self,
            submission: Submission,
            context: AnalysisContext,
        ) -> AnalysisReport:
            assert context.get_assignment(submission.assignment_id).assignment_id == "lab-1"
            return _report()

    repository = SQLiteAnalysisRepository(tmp_path / "jobs.sqlite")
    submission = _submission()
    plugin: Analyzer = ReleasePlugin()
    job, _ = repository.enqueue(
        submission,
        "release-plugin",
        "config",
        "release-plugin-request",
    )
    service = AnalysisService(
        AnalyzerRegistry({"release-plugin": lambda: plugin})
    )
    with AnalysisJobExecutor(
        analysis_service=service,
        repository=repository,
        timeout_seconds=None,
    ) as executor:
        executor.run_queued(
            job,
            submission,
            InMemoryAnalysisContext([Assignment("lab-1", "Lab 1")]),
        )
        result = executor.wait_all()[0]

    assert result.job.status == JobStatus.SUCCEEDED
    assert result.report == _report()
    assert repository.list_teacher_decisions(job.job_id) == []


def test_teacher_decisions_are_append_only_validated_and_visible_to_student(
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
            "student-release-request",
        ]
    ) == 0
    job_id = json.loads(capsys.readouterr().out)["job"]["job_id"]
    assert main(
        [
            "--db",
            str(database),
            "analyze",
            "--assignments",
            str(assignments_path),
        ]
    ) == 0
    capsys.readouterr()

    with pytest.raises(ValueError, match="policy_violation requires"):
        main(
            [
                "--db",
                str(database),
                "decision",
                job_id,
                "--teacher-id",
                "teacher-1",
                "--outcome",
                TeacherOutcome.POLICY_VIOLATION.value,
            ]
        )
    assert SQLiteAnalysisRepository(database).list_teacher_decisions(job_id) == []

    assert main(
        [
            "--db",
            str(database),
            "decision",
            job_id,
            "--teacher-id",
            "teacher-1",
            "--outcome",
            TeacherOutcome.NEEDS_CLARIFICATION.value,
            "--rationale",
            "Please clarify the cited source.",
        ]
    ) == 0
    first_decision = json.loads(capsys.readouterr().out)["decision"]
    assert first_decision["report_id"] == job_id

    assert main(
        [
            "--db",
            str(database),
            "decision",
            job_id,
            "--teacher-id",
            "teacher-2",
            "--outcome",
            TeacherOutcome.NO_ISSUE.value,
        ]
    ) == 0
    second_decision = json.loads(capsys.readouterr().out)["decision"]
    assert second_decision["decision_id"] != first_decision["decision_id"]

    repository = SQLiteAnalysisRepository(database)
    history = repository.list_teacher_decisions(job_id)
    assert [decision.outcome for decision in history] == [
        TeacherOutcome.NEEDS_CLARIFICATION,
        TeacherOutcome.NO_ISSUE,
    ]

    assert main(
        [
            "--db",
            str(database),
            "student-report",
            _submission().submission_id,
        ]
    ) == 0
    student_view = json.loads(capsys.readouterr().out)
    assert student_view["submission_id"] == _submission().submission_id
    assert student_view["reports"][0]["report"]["analyzer_id"] == "length"
    assert len(student_view["reports"][0]["teacher_decisions"]) == 2
    assert "analysis_reports" not in student_view
    assert "diagnostics" not in student_view


def test_sqlite_backup_and_restore_preserve_reports_and_teacher_history(
    tmp_path,
    capsys,
):
    database = tmp_path / "original.sqlite"
    backup = tmp_path / "backups" / "release.sqlite"
    restored_database = tmp_path / "restored.sqlite"
    repository = SQLiteAnalysisRepository(database)
    submission = _submission()
    job, _ = repository.enqueue(
        submission,
        "release-plugin",
        "config",
        "backup-request",
    )
    repository.mark_running(job.job_id)
    repository.finish(job.job_id, JobStatus.SUCCEEDED, report=_report())
    decision = repository.add_teacher_decision(
        job.job_id,
        "teacher-1",
        TeacherOutcome.NO_ISSUE,
    )

    assert main(
        ["--db", str(database), "backup", "--to", str(backup)]
    ) == 0
    assert json.loads(capsys.readouterr().out)["backup_path"] == str(backup)

    assert main(
        [
            "--db",
            str(restored_database),
            "restore",
            "--from",
            str(backup),
        ]
    ) == 0
    assert json.loads(capsys.readouterr().out)["restored_from"] == str(backup)
    restored = SQLiteAnalysisRepository(restored_database)
    assert restored.get_report(job.job_id) == _report().as_dict()
    assert restored.list_teacher_decisions(job.job_id) == [decision]


def test_teacher_decision_requires_existing_canonical_report(tmp_path):
    repository = SQLiteAnalysisRepository(tmp_path / "jobs.sqlite")

    with pytest.raises(KeyError, match="unknown analysis report"):
        repository.add_teacher_decision(
            "missing-report",
            "teacher-1",
            TeacherOutcome.NO_ISSUE,
        )
