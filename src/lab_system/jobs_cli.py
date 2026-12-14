"""CLI пакетной обработки и состояния заданий анализа."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Sequence, TextIO

from .analysis import Assignment
from .jobs import (
    AnalysisJobExecutor,
    JobResult,
    JobStatus,
    RetryPolicy,
    benchmark_execution,
    configuration_hash,
)
from .parser import parse_submission_line
from .sqlite_repository import SQLiteAnalysisRepository
from .sources import InMemoryAnalysisContext, JsonlSubmissionSource
from .teacher_decision import TeacherOutcome


def analyze_jsonl(
    submissions_path: Path,
    assignments_path: Path,
    analyzer_id: str,
    concurrency_limit: int = 3,
    queue_limit: int = 20,
    timeout_seconds: float | None = 30.0,
) -> dict[str, object]:
    context, raw_assignments = _load_context(assignments_path)
    config_hash = _configuration_hash(analyzer_id, raw_assignments)
    with JsonlSubmissionSource(submissions_path) as source, AnalysisJobExecutor(
        concurrency_limit=concurrency_limit,
        queue_limit=queue_limit,
        timeout_seconds=timeout_seconds,
    ) as executor:
        for submission in source.submissions():
            executor.submit(
                submission,
                analyzer_id,
                context,
                config_hash,
            )
        results = executor.wait_all()
    return _results_report(results)


def main(argv: Sequence[str] | None = None, stdout: TextIO | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    commands = {
        "submit",
        "analyze",
        "status",
        "report",
        "diagnostics",
        "decision",
        "decisions",
        "student-report",
        "backup",
        "restore",
        "batch",
    }
    if not any(argument in commands for argument in arguments) and not any(
        argument in {"-h", "--help"} for argument in arguments
    ):
        return _legacy_batch(arguments, stdout)

    parser = argparse.ArgumentParser(description="Manage persisted analysis jobs")
    parser.add_argument("--db", type=Path, default=Path("data/lab3.sqlite"))
    subparsers = parser.add_subparsers(dest="command", required=True)

    submit_parser = subparsers.add_parser("submit", help="persist one submission as an analysis job")
    submit_parser.add_argument("submission", type=Path)
    submit_parser.add_argument("--assignments", type=Path, default=Path("assignments.json"))
    submit_parser.add_argument("--analyzer", default="length")
    submit_parser.add_argument("--idempotency-key", required=True)
    submit_parser.add_argument("--retry-of")

    analyze_parser = subparsers.add_parser("analyze", help="run queued jobs from SQLite")
    analyze_parser.add_argument("--assignments", type=Path, default=Path("assignments.json"))
    analyze_parser.add_argument("--concurrency-limit", type=int, default=3)
    analyze_parser.add_argument("--queue-limit", type=int, default=20)
    analyze_parser.add_argument("--timeout", type=float, default=30.0)
    analyze_parser.add_argument("--max-attempts", type=int, default=3)

    status_parser = subparsers.add_parser("status", help="show persisted job statuses")
    status_parser.add_argument("job_id", nargs="?")

    report_parser = subparsers.add_parser("report", help="show a persisted analysis report")
    report_parser.add_argument("job_id")

    diagnostics_parser = subparsers.add_parser(
        "diagnostics",
        help="show diagnostic reports separately from final analysis reports",
    )
    diagnostics_parser.add_argument("job_id", nargs="?")

    decision_parser = subparsers.add_parser(
        "decision",
        help="record a human teacher decision for a successful report",
    )
    decision_parser.add_argument("report_id")
    decision_parser.add_argument("--teacher-id", required=True)
    decision_parser.add_argument(
        "--outcome",
        required=True,
        choices=[outcome.value for outcome in TeacherOutcome],
    )
    decision_parser.add_argument("--rationale", default="")

    decisions_parser = subparsers.add_parser(
        "decisions",
        help="show the append-only teacher decision history for a report",
    )
    decisions_parser.add_argument("report_id")

    student_report_parser = subparsers.add_parser(
        "student-report",
        help="show public reports and feedback for a submission ID",
    )
    student_report_parser.add_argument("submission_id")

    backup_parser = subparsers.add_parser(
        "backup",
        help="create a consistent SQLite backup",
    )
    backup_parser.add_argument("--to", required=True, type=Path)

    restore_parser = subparsers.add_parser(
        "restore",
        help="restore this database from a validated SQLite backup",
    )
    restore_parser.add_argument("--from", dest="backup_path", required=True, type=Path)

    batch_parser = subparsers.add_parser("batch", help="run an in-memory JSONL batch")
    batch_parser.add_argument("submissions", type=Path)
    batch_parser.add_argument("--assignments", type=Path, default=Path("assignments.json"))
    batch_parser.add_argument("--analyzer", default="length")
    batch_parser.add_argument("--concurrency-limit", type=int, default=3)
    batch_parser.add_argument("--queue-limit", type=int, default=20)
    batch_parser.add_argument("--timeout", type=float, default=30.0)

    args = parser.parse_args(arguments)
    output = stdout if stdout is not None else sys.stdout

    if args.command == "batch":
        result = analyze_jsonl(
            args.submissions,
            args.assignments,
            args.analyzer,
            args.concurrency_limit,
            args.queue_limit,
            args.timeout,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2), file=output)
        return _failure_exit_code(result)

    repository = SQLiteAnalysisRepository(args.db)
    if args.command == "submit":
        result = _submit(args, repository)
    elif args.command == "analyze":
        result = _analyze(args, repository)
    elif args.command == "status":
        result = _status(args, repository)
    elif args.command == "diagnostics":
        result = _diagnostics(args, repository)
    elif args.command == "decision":
        result = _teacher_decision(args, repository)
    elif args.command == "decisions":
        result = _teacher_decisions(args, repository)
    elif args.command == "student-report":
        result = _student_report(args, repository)
    elif args.command == "backup":
        result = {"backup_path": str(repository.backup_to(args.to))}
    elif args.command == "restore":
        repository.restore_from(args.backup_path)
        result = {"restored_from": str(args.backup_path), "database": str(args.db)}
    else:
        result = _report(args, repository)
    print(json.dumps(result, ensure_ascii=False, indent=2), file=output)
    if args.command == "analyze":
        return _failure_exit_code(result)
    return 0


def benchmark_main(argv: Sequence[str] | None = None, stdout: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare sequential and concurrent workloads")
    parser.add_argument("--tasks", type=int, default=20)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--io-delay", type=float, default=0.01)
    parser.add_argument("--cpu-iterations", type=int, default=2_000_000)
    args = parser.parse_args(argv)
    result = benchmark_execution(
        task_count=args.tasks,
        workers=args.workers,
        io_delay_seconds=args.io_delay,
        cpu_iterations=args.cpu_iterations,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2), file=stdout)
    return int(
        any(
            outcome["errors"] > 0
            for workload in (result["io_workload"], result["cpu_workload"])
            for outcome in workload.values()
        )
    )


def _submit(args: argparse.Namespace, repository: SQLiteAnalysisRepository) -> dict[str, object]:
    submission = parse_submission_line(
        args.submission.read_text(encoding="utf-8-sig")
    )
    context, assignments = _load_context(args.assignments)
    del context
    config_hash = _configuration_hash(args.analyzer, assignments)
    attempt_no = 1
    if args.retry_of:
        previous = repository.get_job(args.retry_of)
        if previous.status not in {JobStatus.FAILED, JobStatus.TIMED_OUT}:
            raise ValueError("only failed or timed-out jobs can be retried")
        previous_diagnostics = repository.diagnostics(previous.job_id)
        if (
            previous_diagnostics
            and previous_diagnostics[-1].failure_class != "transient"
        ):
            raise ValueError("permanent analysis failures cannot be retried")
        if args.idempotency_key == previous.idempotency_key:
            raise ValueError("a retry must use a new idempotency_key")
        if (
            previous.submission_id != submission.submission_id
            or previous.submission_hash != submission.content_hash
            or previous.analyzer_id != args.analyzer
            or previous.config_hash != config_hash
        ):
            raise ValueError("retry workload must match the failed job")
        attempt_no = previous.attempt_no + 1
    job, created = repository.enqueue(
        submission,
        args.analyzer,
        config_hash,
        args.idempotency_key,
        attempt_no=attempt_no,
    )
    return {"created": created, "job": job.as_dict()}


def _analyze(
    args: argparse.Namespace,
    repository: SQLiteAnalysisRepository,
) -> dict[str, object]:
    if args.max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    recovered = repository.recover_incomplete(args.max_attempts)
    context, assignments = _load_context(args.assignments)
    pending = repository.list_jobs(JobStatus.QUEUED)
    capacity = args.concurrency_limit + args.queue_limit
    if capacity < 1:
        raise ValueError("executor capacity must be at least 1")
    completed_ids: list[str] = []
    with AnalysisJobExecutor(
        concurrency_limit=args.concurrency_limit,
        queue_limit=args.queue_limit,
        timeout_seconds=args.timeout,
        repository=repository,
        retry_policy=RetryPolicy(max_attempts=args.max_attempts),
    ) as executor:
        for offset in range(0, len(pending), capacity):
            batch = pending[offset : offset + capacity]
            for job in batch:
                expected_config_hash = _configuration_hash(
                    job.analyzer_id,
                    assignments,
                )
                if expected_config_hash != job.config_hash:
                    raise ValueError(
                        f"assignment/analyzer configuration changed for job {job.job_id}"
                    )
                executor.run_queued(
                    job,
                    repository.get_submission(job.submission_id),
                    context,
                )
            executor.wait_all()
            completed_ids.extend(job.job_id for job in batch)
    recovered_terminal_ids = [
        job.job_id
        for job in recovered
        if job.status in {JobStatus.SUCCEEDED, JobStatus.FAILED}
        and job.job_id not in completed_ids
    ]
    result_ids = completed_ids + recovered_terminal_ids
    results = [repository.get_result(job_id) for job_id in result_ids]
    return {
        **_results_report(results),
        "recovered_jobs": [job.as_dict() for job in recovered],
        "remaining_queued": len(repository.list_jobs(JobStatus.QUEUED)),
    }


def _status(
    args: argparse.Namespace,
    repository: SQLiteAnalysisRepository,
) -> dict[str, object]:
    if args.job_id:
        job = repository.get_job(args.job_id)
        return {
            "job": job.as_dict(),
            "history": repository.history(args.job_id),
        }
    return {"jobs": [job.as_dict() for job in repository.list_jobs()]}


def _report(
    args: argparse.Namespace,
    repository: SQLiteAnalysisRepository,
) -> dict[str, object]:
    result = repository.get_result(args.job_id)
    if result.job.status != JobStatus.SUCCEEDED or result.report is None:
        raise ValueError(f"job has no successful report: {args.job_id}")
    return {
        "job": result.job.as_dict(),
        "report": result.report.as_dict(),
    }


def _diagnostics(
    args: argparse.Namespace,
    repository: SQLiteAnalysisRepository,
) -> dict[str, object]:
    return {
        "diagnostics": [
            diagnostic.as_dict()
            for diagnostic in repository.diagnostics(args.job_id)
        ]
    }


def _teacher_decision(
    args: argparse.Namespace,
    repository: SQLiteAnalysisRepository,
) -> dict[str, object]:
    decision = repository.add_teacher_decision(
        report_id=args.report_id,
        teacher_id=args.teacher_id,
        outcome=args.outcome,
        rationale=args.rationale,
    )
    return {
        "decision": decision.as_dict(),
        "history": [
            item.as_dict()
            for item in repository.list_teacher_decisions(args.report_id)
        ],
    }


def _teacher_decisions(
    args: argparse.Namespace,
    repository: SQLiteAnalysisRepository,
) -> dict[str, object]:
    return {
        "report_id": args.report_id,
        "decisions": [
            decision.as_dict()
            for decision in repository.list_teacher_decisions(args.report_id)
        ],
    }


def _student_report(
    args: argparse.Namespace,
    repository: SQLiteAnalysisRepository,
) -> dict[str, object]:
    repository.get_submission(args.submission_id)
    reports = []
    for job in repository.list_jobs():
        if job.submission_id != args.submission_id or job.status != JobStatus.SUCCEEDED:
            continue
        result = repository.get_result(job.job_id)
        if result.report is None:
            continue
        reports.append(
            {
                "report_id": job.job_id,
                "report": result.report.as_dict(),
                "teacher_decisions": [
                    decision.as_dict()
                    for decision in repository.list_teacher_decisions(job.job_id)
                ],
            }
        )
    if not reports:
        raise ValueError(
            f"submission has no successful analysis report: {args.submission_id}"
        )
    return {"submission_id": args.submission_id, "reports": reports}


def _load_context(
    assignments_path: Path,
) -> tuple[InMemoryAnalysisContext, dict[str, object]]:
    raw_assignments = json.loads(assignments_path.read_text(encoding="utf-8"))
    if not isinstance(raw_assignments, dict):
        raise ValueError("assignments configuration must be a JSON object")
    assignments: list[Assignment] = []
    for assignment_id, config in raw_assignments.items():
        if not isinstance(assignment_id, str) or not isinstance(config, dict):
            raise ValueError("each assignment must be an object keyed by its ID")
        templates = config.get("allowed_templates", config.get("allowed_template", []))
        if not isinstance(templates, list) or not all(
            isinstance(template, str) for template in templates
        ):
            raise ValueError(
                f"assignment {assignment_id!r} allowed templates must be a list of strings"
            )
        title = config.get("title")
        if not isinstance(title, str):
            raise ValueError(f"assignment {assignment_id!r} title must be a string")
        assignments.append(
            Assignment(
                assignment_id=assignment_id,
                title=title,
                allowed_templates=tuple(templates),
            )
        )
    return InMemoryAnalysisContext(assignments), raw_assignments


def _configuration_hash(
    analyzer_id: str,
    assignments: dict[str, object],
) -> str:
    return configuration_hash({"analyzer_id": analyzer_id, "assignments": assignments})


def _results_report(results: list[JobResult]) -> dict[str, object]:
    counts = Counter(result.job.status.value for result in results)
    duration_ms = sum(
        (result.job.finished_at - result.job.started_at).total_seconds() * 1000
        for result in results
        if result.job.started_at is not None and result.job.finished_at is not None
    )
    retry_count = sum(
        max(0, result.job.attempt_no - 1)
        + max(0, result.job.execution_attempt - 1)
        for result in results
    )
    return {
        "total": len(results),
        "statuses": {
            status.value: counts.get(status.value, 0)
            for status in JobStatus
        },
        "duration_ms": duration_ms,
        "retry_count": retry_count,
        "jobs": [result.as_dict() for result in results],
    }


def _failure_exit_code(report: dict[str, object]) -> int:
    statuses = report["statuses"]
    assert isinstance(statuses, dict)
    return int(
        statuses["failed"] > 0
        or statuses["timed_out"] > 0
        or statuses["rejected"] > 0
    )


def _legacy_batch(argv: list[str], stdout: TextIO | None) -> int:
    parser = argparse.ArgumentParser(description="Run an in-memory analysis batch")
    parser.add_argument("submissions", type=Path)
    parser.add_argument("--assignments", type=Path, default=Path("assignments.json"))
    parser.add_argument("--analyzer", default="length")
    parser.add_argument("--concurrency-limit", type=int, default=3)
    parser.add_argument("--queue-limit", type=int, default=20)
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)
    report = analyze_jsonl(
        args.submissions,
        args.assignments,
        args.analyzer,
        args.concurrency_limit,
        args.queue_limit,
        args.timeout,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2), file=stdout)
    return _failure_exit_code(report)
