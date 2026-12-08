import json

from lab_system.analysis import Assignment
from lab_system.experiments import (
    REPORT_VERSION,
    _error_analysis,
    _token_score_before_optimization,
    evaluate_corpus,
    generate_corpus,
    profile_corpus,
)
from lab_system.models import Submission
from lab_system.parser import parse_submission
from lab_system.similarity import SimilarityResult, compare_submissions


def _submission(submission_id: str, student_id: str, code: str) -> Submission:
    return parse_submission(
        {
            "submission_id": submission_id,
            "assignment_id": "lab-1",
            "student_id": student_id,
            "submitted_at": "2026-11-12T12:00:00+03:00",
            "text": "test",
            "code": code,
            "ai_declaration": {"used": False, "description": ""},
        }
    )


def test_generated_corpus_has_required_size_and_family_split(tmp_path):
    result = generate_corpus(tmp_path, seed=123)
    assert result["submissions"] == 30
    assert result["pairs"] == 40
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    pairs = [
        json.loads(line)
        for line in (tmp_path / "pairs.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert sum(pair["template_only"] for pair in pairs) >= 5
    assert len({item["family_id"] for item in manifest["items"]}) == 10
    manifest_by_id = {
        item["submission_id"]: item for item in manifest["items"]
    }
    dev_families = {
        item["family_id"] for item in manifest["items"] if item["split"] == "dev"
    }
    test_families = {
        item["family_id"] for item in manifest["items"] if item["split"] == "test"
    }
    assert dev_families.isdisjoint(test_families)
    assert all(
        manifest_by_id[pair["left_submission_id"]]["split"]
        == manifest_by_id[pair["right_submission_id"]]["split"]
        == pair["split"]
        for pair in pairs
    )
    assert sum(pair["derivation_relation"] for pair in pairs) == 20


def test_evaluation_produces_thresholds_metrics_and_error_analysis(tmp_path):
    generate_corpus(tmp_path, seed=123)
    report = evaluate_corpus(tmp_path)
    assert set(report["methods"]) == {"token", "ast"}
    assert report["report_version"] == REPORT_VERSION
    assert report["environment"]["python"]
    assert report["environment"]["platform"]
    assert report["environment"]["cpu"]
    for method in report["methods"].values():
        assert 0.0 <= method["dev_threshold"] <= 1.0
        assert "confusion_matrix" in method["test"]
        assert "f1" in method["test"]
        analysis = method["error_analysis"]
        if analysis["errors_found"] == 0:
            assert analysis["note"] == (
                "no errors found (FP=0, FN=0) on synthetic corpus; "
                "showing typical cases instead"
            )
        assert len(analysis["examples"]) >= 3
        assert any(item["result"]["template_only"] for item in analysis["examples"])


def test_assignment_configuration_change_changes_template_evidence():
    left = _submission("left", "student-1", "print(42)\n")
    right = _submission("right", "student-2", "print(42)\n")
    without_template = compare_submissions(
        left, right, Assignment("lab-1", "Lab 1"), "token"
    )
    with_template = compare_submissions(
        left,
        right,
        Assignment("lab-1", "Lab 1", ("print(42)",)),
        "token",
    )
    assert without_template.template_only is False
    assert with_template.template_only is True


def test_optimization_keeps_token_score_unchanged():
    left = _submission("left", "student-1", "first = 1\nresult = first + 2\n")
    right = _submission("right", "student-2", "renamed = 1\nresult = renamed + 2\n")
    assignment = Assignment("lab-1", "Lab 1")
    before_score = _token_score_before_optimization(left, right, assignment)
    after_score = compare_submissions(left, right, assignment, "token").score
    assert before_score == after_score


def test_error_analysis_uses_real_false_positive_and_specific_explanation():
    left = _submission("left", "student-1", "print(1)\n")
    right = _submission("right", "student-2", "print(1)\n")
    result = SimilarityResult(
        left_submission_id="left",
        right_submission_id="right",
        assignment_id="lab-1",
        method="token",
        score=0.9,
        status="ok",
        template_only=True,
        same_student=False,
        evidence=(),
    )
    false_negative_result = SimilarityResult(
        left_submission_id="left",
        right_submission_id="right",
        assignment_id="lab-1",
        method="token",
        score=0.1,
        status="ok",
        template_only=False,
        same_student=False,
        evidence=(),
    )
    analysis = _error_analysis(
        [(result, False), (false_negative_result, True)],
        0.5,
        [],
        {"left": left, "right": right},
        Assignment("lab-1", "Lab 1"),
        "token",
    )
    false_positive = analysis["examples"][0]
    false_negative = analysis["examples"][1]
    assert false_positive["case"] == "false_positive"
    assert false_positive["actual_error"] is True
    assert "шаблон" in false_positive["interpretation"]
    assert false_negative["case"] == "false_negative"
    assert "Пропуск" in false_negative["interpretation"]


def test_profile_contains_environment_version_and_optimization_evidence(tmp_path):
    generate_corpus(tmp_path, seed=123)
    report = profile_corpus(tmp_path, repeats=3)
    assert report["report_version"] == REPORT_VERSION
    assert report["environment"]["python"]
    assert report["environment"]["platform"]
    assert report["environment"]["cpu"]
    assert report["optimization"]["before"]["cprofile_top_cumulative"]
    assert report["optimization"]["after"]["cprofile_top_cumulative"]
    assert report["optimization"]["score_invariant"] is True
    before_tokenize = next(
        item
        for item in report["optimization"]["before"]["cprofile_top_cumulative"]
        if item["function"].endswith("(extract_code_features)")
    )
    after_tokenize = next(
        item
        for item in report["optimization"]["after"]["cprofile_top_cumulative"]
        if item["function"].endswith("(extract_code_features)")
    )
    pair_count = report["optimization"]["comparison_pairs"]
    assert before_tokenize["calls"] == pair_count * 4 
    assert after_tokenize["calls"] == pair_count * 2
    assert (
        report["optimization"]["before"]["score_checksum"]
        == report["optimization"]["after"]["score_checksum"]
    )
