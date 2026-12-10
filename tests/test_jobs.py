import json
import threading

from lab_system.analysis import AnalysisReport, Assignment
from lab_system.jobs import (
    AnalysisJobExecutor,
    JobCancelled,
    JobStatus,
    benchmark_execution,
    configuration_hash,
)
from lab_system.jobs_cli import main
from lab_system.parser import parse_submission
from lab_system.sources import InMemoryAnalysisContext


def _submission(submission_id: str = "sub-1"):
    return parse_submission(
        {
            "submission_id": submission_id,
            "assignment_id": "lab-1",
            "student_id": f"student-{submission_id}",
            "submitted_at": "2026-11-12T12:00:00+03:00",
            "text": "text",
            "code": "print('ok')\n",
            "ai_declaration": {"used": False, "description": ""},
        }
    )


def _context():
    return InMemoryAnalysisContext([Assignment("lab-1", "Lab 1")])


def _report():
    return AnalysisReport(
        analyzer_id="test",
        analyzer_version="1",
        score=None,
        similarity=None,
        rubric_feedback=("completed",),
    )


def test_executor_respects_concurrency_limit_for_twenty_jobs():
    active = 0
    maximum_active = 0
    lock = threading.Lock()
    three_started = threading.Event()
    release = threading.Event()

    def adapter(submission, analyzer_id, context, cancel_event):
        nonlocal active, maximum_active
        del submission, analyzer_id, context
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
            if active == 3:
                three_started.set()
        try:
            if not release.wait(5):
                raise TimeoutError("test release was not signaled")
            if cancel_event.is_set():
                raise JobCancelled()
            return _report()
        finally:
            with lock:
                active -= 1

    with AnalysisJobExecutor(
        concurrency_limit=3,
        queue_limit=17,
        timeout_seconds=None,
        adapter=adapter,
    ) as executor:
        jobs = [
            executor.submit(
                _submission(f"sub-{index}"),
                "test",
                _context(),
                configuration_hash({"test": True}),
            )
            for index in range(20)
        ]
        try:
            assert three_started.wait(3)
        finally:
            release.set()
        results = executor.wait_all()

    assert len(jobs) == 20
    assert all(job.status == JobStatus.QUEUED for job in jobs)
    assert all(result.job.status == JobStatus.SUCCEEDED for result in results)
    assert maximum_active == 3
    assert active == 0


def test_full_queue_rejects_excess_job_and_cancels_queued_job():
    started = threading.Event()
    release = threading.Event()

    def adapter(submission, analyzer_id, context, cancel_event):
        del submission, analyzer_id, context
        started.set()
        if not release.wait(5):
            raise TimeoutError("test release was not signaled")
        if cancel_event.is_set():
            raise JobCancelled()
        return _report()

    with AnalysisJobExecutor(
        concurrency_limit=1,
        queue_limit=1,
        timeout_seconds=None,
        adapter=adapter,
    ) as executor:
        running = executor.submit(_submission("running"), "test", _context(), "hash")
        assert started.wait(3)
        queued = executor.submit(_submission("queued"), "test", _context(), "hash")
        rejected = executor.submit(_submission("rejected"), "test", _context(), "hash")
        assert rejected.status == JobStatus.REJECTED
        assert executor.cancel(queued.job_id) is True
        try:
            assert executor.cancel(running.job_id) is True
        finally:
            release.set()
        results = executor.wait_all()

    by_id = {result.job.job_id: result.job.status for result in results}
    assert by_id[running.job_id] == JobStatus.CANCELLED
    assert by_id[queued.job_id] == JobStatus.CANCELLED
    assert by_id[rejected.job_id] == JobStatus.REJECTED


def test_running_job_timeout_is_visible_and_cooperative():
    started = threading.Event()

    def adapter(submission, analyzer_id, context, cancel_event):
        del submission, analyzer_id, context
        started.set()
        if cancel_event.wait(5):
            raise JobCancelled()
        return _report()

    with AnalysisJobExecutor(
        concurrency_limit=1,
        queue_limit=0,
        timeout_seconds=0.1,
        adapter=adapter,
    ) as executor:
        job = executor.submit(_submission(), "test", _context(), "hash")
        assert started.wait(3)
        result = executor.wait_all()[0]

    assert result.job.job_id == job.job_id
    assert result.job.status == JobStatus.TIMED_OUT
    assert result.error is not None
    assert "timeout" in result.error
    assert result.job.started_at is not None
    assert result.job.finished_at is not None


def test_adapter_failure_is_recorded_and_other_jobs_still_complete():
    def adapter(submission, analyzer_id, context, cancel_event):
        del analyzer_id, context, cancel_event
        if submission.submission_id == "sub-bad":
            raise RuntimeError("adapter failed")
        return _report()

    with AnalysisJobExecutor(
        concurrency_limit=2,
        queue_limit=1,
        timeout_seconds=None,
        adapter=adapter,
    ) as executor:
        bad = executor.submit(_submission("sub-bad"), "test", _context(), "hash")
        good = executor.submit(_submission("sub-good"), "test", _context(), "hash")
        results = executor.wait_all()

    by_id = {result.job.job_id: result for result in results}
    assert by_id[bad.job_id].job.status == JobStatus.FAILED
    assert by_id[bad.job_id].error == "RuntimeError: adapter failed"
    assert by_id[good.job_id].job.status == JobStatus.SUCCEEDED


def test_job_configuration_hash_and_report_are_serializable():
    value = {"analyzer": "length", "version": 1}
    assert configuration_hash(value) == configuration_hash(
        {"version": 1, "analyzer": "length"}
    )
    with AnalysisJobExecutor(timeout_seconds=None) as executor:
        job = executor.submit(_submission(), "length", _context(), "config")
        result = executor.wait_all()[0]

    assert job.submission_hash == _submission().content_hash
    assert result.job.status == JobStatus.SUCCEEDED
    assert result.report is not None
    assert result.as_dict()["report"]["analyzer_id"] == "length"


def test_executor_rejects_submission_after_context_exit():
    executor = AnalysisJobExecutor(timeout_seconds=None)
    with executor:
        executor.submit(_submission(), "length", _context(), "config")
        executor.wait_all()

    try:
        executor.submit(_submission("after-close"), "length", _context(), "config")
    except RuntimeError as error:
        assert str(error) == "executor is closed"
    else:
        raise AssertionError("closed executor accepted a job")


def test_cli_runs_batch_and_prints_final_statuses(tmp_path, capsys):
    submission_path = tmp_path / "submissions.jsonl"
    submission_path.write_text(
        json.dumps(_submission().as_dict()) + "\n",
        encoding="utf-8",
    )
    assignments_path = tmp_path / "assignments.json"
    assignments_path.write_text(
        json.dumps({"lab-1": {"title": "Lab 1", "allowed_template": []}}),
        encoding="utf-8",
    )

    exit_code = main(
        [
            str(submission_path),
            "--assignments",
            str(assignments_path),
            "--analyzer",
            "length",
        ]
    )
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert output["total"] == 1
    assert output["statuses"]["succeeded"] == 1
    assert output["jobs"][0]["report"]["analyzer_id"] == "length"


def test_execution_benchmark_reports_throughput_and_errors():
    report = benchmark_execution(
        task_count=3,
        workers=2,
        io_delay_seconds=0.001,
        cpu_iterations=100,
    )

    assert report["io_workload"]["threads"]["completed"] == 3
    assert report["io_workload"]["threads"]["errors"] == 0
    assert report["cpu_workload"]["processes"]["completed"] == 3
    assert report["cpu_workload"]["processes"]["errors"] == 0
    assert report["cpu_workload"]["processes"]["throughput_per_second"] > 0
