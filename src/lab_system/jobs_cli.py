"""CLI пакетного запуска анализаторов."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import TextIO

from .analysis import Assignment
from .jobs import (
    AnalysisJobExecutor,
    JobStatus,
    benchmark_execution,
    configuration_hash,
)
from .sources import InMemoryAnalysisContext, JsonlSubmissionSource


def analyze_jsonl(
    submissions_path: Path,
    assignments_path: Path,
    analyzer_id: str,
    concurrency_limit: int = 3,
    queue_limit: int = 20,
    timeout_seconds: float | None = 30.0,
) -> dict[str, object]:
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
    context = InMemoryAnalysisContext(assignments)
    config_hash = configuration_hash(
        {"analyzer_id": analyzer_id, "assignments": raw_assignments}
    )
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

    counts = Counter(result.job.status.value for result in results)
    return {
        "total": len(results),
        "statuses": {status.value: counts.get(status.value, 0) for status in JobStatus},
        "jobs": [result.as_dict() for result in results],
    }


def main(argv: list[str] | None = None, stdout: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run bounded analysis jobs")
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
    statuses = report["statuses"]
    assert isinstance(statuses, dict)
    return int(
        statuses["failed"] > 0
        or statuses["timed_out"] > 0
        or statuses["rejected"] > 0
    )


def benchmark_main(argv: list[str] | None = None, stdout: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare sequential and concurrent workloads")
    parser.add_argument("--tasks", type=int, default=20)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--io-delay", type=float, default=0.01)
    parser.add_argument("--cpu-iterations", type=int, default=2_000_000)
    args = parser.parse_args(argv)
    report = benchmark_execution(
        task_count=args.tasks,
        workers=args.workers,
        io_delay_seconds=args.io_delay,
        cpu_iterations=args.cpu_iterations,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2), file=stdout)
    workloads = (report["io_workload"], report["cpu_workload"])
    return int(
        any(
            result["errors"] > 0
            for workload in workloads
            for result in workload.values()
        )
    )
