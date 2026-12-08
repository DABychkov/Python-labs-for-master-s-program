"""Воспроизводимые эксперименты этапа Б лабораторной работы 2."""

from __future__ import annotations

import argparse
import cProfile
import json
import platform
import pstats
import statistics
import sys
import time
import tracemalloc
from dataclasses import dataclass
from pathlib import Path
from random import Random
from typing import Any

from .analysis import Assignment
from .models import Submission
from .parser import parse_submission
from .similarity import (
    SimilarityResult,
    compare_submissions,
    extract_code_features,
    top_k_similar,
)

CORPUS_VERSION = "lab2-stage-b-1"
REPORT_VERSION = "1.1"
SEED = 20261117


@dataclass(frozen=True)
class PairRecord:
    left_submission_id: str
    right_submission_id: str
    derivation_relation: bool
    template_only: bool
    split: str
    family_id_left: str
    family_id_right: str


def generate_corpus(output_dir: Path, seed: int = SEED) -> dict[str, Any]:
    rng = Random(seed)
    output_dir.mkdir(parents=True, exist_ok=True)
    submissions: list[dict[str, Any]] = []
    manifest: list[dict[str, str]] = []
    for family_number in range(10):
        family_id = f"family-{family_number:02d}"
        split = "dev" if family_number < 5 else "test"
        base = family_number + 1
        for version in range(3):
            submission_id = f"sub-{family_number:02d}-{version}"
            student_id = f"student-{family_number:02d}-{version}"
            variable = f"value_{family_number}_{version}"
            if family_number % 2 == 0:
                code = (
                    f"{variable} = {base}\n"
                    f"result = {variable} + {base}\n"
                    "print(result)\n"
                )
                if version == 1 and family_number == 0:
                    code = (
                        f"value_{family_number}_0 = {base}\n"
                        f"result = value_{family_number}_0 + {base}\n"
                        "print(result)\n"
                    )
                elif version == 1:
                    code = code.replace("result =", "answer =").replace(
                        "print(result)", "print(answer)"
                    )
                if version == 2:
                    code = code.replace(variable, f"renamed_{family_number}")
            else:
                code = (
                    f"values = [{base}, {base}]\n"
                    "result = sum(values)\n"
                    "print(result)\n"
                )
                if version == 1:
                    code = code.replace("values", "items")
                if version == 2:
                    code = code.replace("sum(values)", "max(values)")
            if family_number in {0, 1, 2, 5, 6}:
                code = "print(1)\n" + code
            payload = {
                "submission_id": submission_id,
                "assignment_id": "lab-1",
                "student_id": student_id,
                "submitted_at": f"2026-11-{12 + family_number:02d}T12:00:00+03:00",
                "text": f"Synthetic family {family_id} version {version}",
                "code": code,
                "ai_declaration": {"used": False, "description": ""},
            }
            submissions.append(payload)
            manifest.append(
                {
                    "submission_id": submission_id,
                    "family_id": family_id,
                    "origin": "synthetic-derived" if version else "synthetic-original",
                    "split": split,
                }
            )

    pairs: list[dict[str, Any]] = []
    for family_number in range(10):
        family_id = f"family-{family_number:02d}"
        split = "dev" if family_number < 5 else "test"
        ids = [f"sub-{family_number:02d}-{version}" for version in range(3)]
        pairs.extend(
            [
                _pair(ids[0], ids[1], True, family_id, family_id, split, False),
                _pair(ids[0], ids[2], True, family_id, family_id, split, family_number in {0, 1, 2, 5, 6}),
            ]
        )
        split_start = 0 if family_number < 5 else 5
        other_family = split_start + ((family_number - split_start + 1) % 5)
        other_id = f"family-{other_family:02d}"
        other_submission = f"sub-{other_family:02d}-0"
        pairs.append(
            _pair(ids[0], other_submission, False, family_id, other_id, split, False)
        )
        pairs.append(
            _pair(ids[1], other_submission, False, family_id, other_id, split, False)
        )
    rng.shuffle(pairs)
    _write_jsonl(output_dir / "submissions.jsonl", submissions)
    (output_dir / "manifest.json").write_text(
        json.dumps({"version": CORPUS_VERSION, "seed": seed, "items": manifest}, indent=2),
        encoding="utf-8",
    )
    _write_jsonl(output_dir / "pairs.jsonl", pairs)
    (output_dir / "assignments.json").write_text(
        json.dumps(
            {
                "lab-1": {
                    "assignment_id": "lab-1",
                    "title": "Synthetic lab 1",
                    "allowed_templates": ["print(1)"],
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return {"seed": seed, "submissions": len(submissions), "pairs": len(pairs)}


def evaluate_corpus(corpus_dir: Path) -> dict[str, Any]:
    submissions = _load_submissions(corpus_dir / "submissions.jsonl")
    pairs = [
        PairRecord(**item)
        for item in _read_jsonl(corpus_dir / "pairs.jsonl")
    ]
    assignments_data = json.loads((corpus_dir / "assignments.json").read_text(encoding="utf-8"))
    assignment = Assignment(
        assignment_id="lab-1",
        title=assignments_data["lab-1"]["title"],
        allowed_templates=tuple(assignments_data["lab-1"]["allowed_templates"]),
    )
    by_id = {item.submission_id: item for item in submissions}
    report: dict[str, Any] = {
        "report_version": REPORT_VERSION,
        "environment": _environment(),
        "seed": _read_manifest_seed(corpus_dir / "manifest.json"),
        "corpus": {"submissions": len(submissions), "pairs": len(pairs)},
        "methods": {},
    }
    for method in ("token", "ast"):
        dev_results = _evaluate_pairs(pairs, by_id, assignment, method, "dev")
        threshold = _choose_threshold(dev_results)
        test_results = _evaluate_pairs(pairs, by_id, assignment, method, "test")
        error_analysis = _error_analysis(
            test_results, threshold, pairs, by_id, assignment, method
        )
        report["methods"][method] = {
            "dev_threshold": threshold,
            "dev": _metrics(dev_results, threshold),
            "test": _metrics(test_results, threshold),
            "error_analysis": error_analysis,
        }
    (corpus_dir / "evaluation.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def profile_corpus(corpus_dir: Path, repeats: int = 3) -> dict[str, Any]:
    if repeats < 3:
        raise ValueError("repeats must be at least 3")
    base = _load_submissions(corpus_dir / "submissions.jsonl")[0]
    assignments_data = json.loads((corpus_dir / "assignments.json").read_text(encoding="utf-8"))
    assignment = Assignment(
        assignment_id="lab-1",
        title=assignments_data["lab-1"]["title"],
        allowed_templates=tuple(assignments_data["lab-1"]["allowed_templates"]),
    )
    measurements: dict[str, Any] = {}
    for size in (100, 1000, 5000):
        candidates = [
            _synthetic_submission(base, index, size)
            for index in range(size)
        ]
        runs: list[dict[str, float]] = []
        for _ in range(repeats):
            tracemalloc.start()
            started = time.perf_counter()
            top_k_similar(base, candidates, {"lab-1": assignment}, top_k=5)
            elapsed = (time.perf_counter() - started) * 1000
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            runs.append({"wall_time_ms": elapsed, "peak_memory_bytes": float(peak)})
        measurements[str(size)] = {
            "runs": runs,
            "median_wall_time_ms": statistics.median(item["wall_time_ms"] for item in runs),
            "mean_wall_time_ms": statistics.mean(item["wall_time_ms"] for item in runs),
            "median_peak_memory_bytes": statistics.median(
                item["peak_memory_bytes"] for item in runs
            ),
        }
    optimization = _profile_optimization(base, assignment, repeats)
    report = {
        "report_version": REPORT_VERSION,
        "environment": _environment(),
        "seed": _read_manifest_seed(corpus_dir / "manifest.json"),
        "parameters": {
            "sizes": [100, 1000, 5000],
            "repeats": repeats,
            "top_k": 5,
            "method": "token",
            "optimization_comparison_pairs": 1000,
        },
        "measurements": measurements,
        "optimization": optimization,
    }
    (corpus_dir / "profile.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lab 2 reproducible experiments")
    subparsers = parser.add_subparsers(dest="command", required=True)
    generate = subparsers.add_parser("generate")
    generate.add_argument("output", type=Path)
    generate.add_argument("--seed", type=int, default=SEED)
    evaluate = subparsers.add_parser("evaluate")
    evaluate.add_argument("corpus", type=Path)
    profile = subparsers.add_parser("profile")
    profile.add_argument("corpus", type=Path)
    profile.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args(argv)
    if args.command == "generate":
        result = generate_corpus(args.output, args.seed)
    elif args.command == "evaluate":
        result = evaluate_corpus(args.corpus)
    else:
        result = profile_corpus(args.corpus, args.repeats)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _pair(
    left: str,
    right: str,
    relation: bool,
    left_family: str,
    right_family: str,
    split: str,
    template_only: bool,
) -> dict[str, Any]:
    return {
        "left_submission_id": left,
        "right_submission_id": right,
        "derivation_relation": relation,
        "template_only": template_only,
        "split": split,
        "family_id_left": left_family,
        "family_id_right": right_family,
    }


def _write_jsonl(path: Path, items: list[dict[str, Any]]) -> None:
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items),
        encoding="utf-8",
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _load_submissions(path: Path) -> list[Submission]:
    return [parse_submission(item) for item in _read_jsonl(path)]


def _read_manifest_seed(path: Path) -> int:
    return int(json.loads(path.read_text(encoding="utf-8"))["seed"])


def _evaluate_pairs(
    pairs: list[PairRecord],
    by_id: dict[str, Submission],
    assignment: Assignment,
    method: str,
    split: str,
) -> list[tuple[SimilarityResult, bool]]:
    evaluated: list[tuple[SimilarityResult, bool]] = []
    for pair in pairs:
        if pair.split == split:
            result = compare_submissions(
                by_id[pair.left_submission_id], by_id[pair.right_submission_id], assignment, method
            )
            evaluated.append((result, pair.derivation_relation))
    return evaluated


def _choose_threshold(results: list[tuple[SimilarityResult, bool]]) -> float:
    scores = sorted({result.score for result, _ in results if result.score is not None})
    candidates = [0.0] + scores + [1.0]
    return max(candidates, key=lambda threshold: _f1(results, threshold))


def _metrics(
    results: list[tuple[SimilarityResult, bool]], threshold: float
) -> dict[str, Any]:
    tp = fp = tn = fn = uncertain = 0
    for result, expected in results:
        if result.score is None:
            uncertain += 1
        elif result.score >= threshold:
            tp += int(expected)
            fp += int(not expected)
        else:
            fn += int(expected)
            tn += int(not expected)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    total = len(results)
    return {
        "confusion_matrix": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "uncertain_fraction": uncertain / total if total else 0.0,
        "review_required_definition": "score >= threshold",
    }


def _f1(results: list[tuple[SimilarityResult, bool]], threshold: float) -> float:
    return _metrics(results, threshold)["f1"]


def _error_analysis(
    test_results: list[tuple[SimilarityResult, bool]],
    threshold: float,
    pairs: list[PairRecord],
    by_id: dict[str, Submission],
    assignment: Assignment,
    method: str,
) -> dict[str, Any]:
    examples: list[dict[str, Any]] = []
    errors_found = 0
    for result, expected in test_results:
        if result.score is None:
            continue
        predicted = result.score >= threshold
        if predicted == expected:
            continue
        case = "false_positive" if predicted else "false_negative"
        errors_found += 1
        examples.append(
            {
                "case": case,
                "actual_error": True,
                "expected_derivation_relation": expected,
                "predicted_review_required": predicted,
                "result": result.as_dict(),
                "interpretation": _interpret_result(
                    case, result, result.score, threshold
                ),
            }
        )

    note: str | None = None
    if errors_found == 0:
        note = "no errors found (FP=0, FN=0) on synthetic corpus; showing typical cases instead"

    if len(examples) < 3 or not any(
        example["result"]["template_only"] for example in examples
    ):
        existing_pairs = {
            (item["result"]["left_submission_id"], item["result"]["right_submission_id"])
            for item in examples
        }
        candidates = [
            pair
            for pair in pairs
            if pair.split == "test"
            and (pair.left_submission_id, pair.right_submission_id) not in existing_pairs
        ]
        candidates.sort(
            key=lambda pair: (
                pair.template_only,
                pair.derivation_relation,
            ),
            reverse=True,
        )
        for pair in candidates:
            has_template_example = any(
                example["result"]["template_only"] for example in examples
            )
            if len(examples) >= 3 and has_template_example:
                break
            result = compare_submissions(
                by_id[pair.left_submission_id],
                by_id[pair.right_submission_id],
                assignment,
                method,
            )
            examples.append(
                {
                    "case": _typical_case_name(pair),
                    "actual_error": False,
                    "expected_derivation_relation": pair.derivation_relation,
                    "predicted_review_required": (
                        result.score is not None and result.score >= threshold
                    ),
                    "result": result.as_dict(),
                    "interpretation": _interpret_result(
                        _typical_case_name(pair), result, result.score, threshold
                    ),
                }
            )
            existing_pairs.add(
                (pair.left_submission_id, pair.right_submission_id)
            )

    return {
        "errors_found": errors_found,
        "examples": examples,
        "note": note,
    }


def _typical_case_name(pair: PairRecord) -> str:
    if pair.template_only:
        return "allowed_template"
    if pair.derivation_relation:
        return "derivation_example"
    return "independent_example"


def _interpret_result(
    case: str, result: SimilarityResult, score: float | None, threshold: float
) -> str:
    if case == "false_positive":
        if result.template_only:
            return (
                "Ложная тревога: общий разрешённый шаблон поднял сходство; "
                "шаблон нужно учитывать отдельно от остального кода."
            )
        return (
            f"Ложная тревога: score {score:.3f} достиг threshold {threshold:.3f}, "
            "хотя пара размечена как независимая."
        )
    if case == "false_negative":
        return (
            f"Пропуск: score {score:.3f} ниже threshold {threshold:.3f}, "
            "хотя пара размечена как производная."
        )
    if case == "allowed_template":
        return (
            f"Типовой случай разрешённого шаблона: score={score}; "
            "совпадение шаблона не является доказательством нарушения."
        )
    if case == "independent_example":
        return (
            f"Типовой независимый пример: score={score}; низкое сходство "
            "согласуется с независимыми решениями на этом синтетическом примере."
        )
    return (
        f"Типовой пример производной пары: score={score}; результат является "
        "сигналом для проверки, а не автоматическим вердиктом."
    )


def _environment() -> dict[str, str]:
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "cpu": platform.processor() or platform.machine() or "unknown",
    }


def _profile_optimization(
    base: Submission, assignment: Assignment, repeats: int
) -> dict[str, Any]:
    pair_count = 1000
    workload = [
        (
            base,
            _synthetic_submission(base, index, pair_count),
        )
        for index in range(pair_count)
    ]

    def run_before() -> list[float | None]:
        return [
            _token_score_before_optimization(left, right, assignment)
            for left, right in workload
        ]

    def run_after() -> list[float | None]:
        return [
            compare_submissions(left, right, assignment, "token").score
            for left, right in workload
        ]

    before = _profile_optimization_path(run_before, repeats)
    after = _profile_optimization_path(run_after, repeats)
    before["implementation"] = "reference path with repeated token feature extraction"
    after["implementation"] = "compare_submissions with feature reuse"
    before["score_checksum"] = sum(score or 0.0 for score in run_before())
    after["score_checksum"] = sum(score or 0.0 for score in run_after())
    return {
        "comparison_pairs": pair_count,
        "before": before,
        "after": after,
        "score_invariant": before["score_checksum"] == after["score_checksum"],
    }


def _profile_optimization_path(
    operation: Any, repeats: int
) -> dict[str, Any]:
    timings: list[float] = []
    for _ in range(repeats):
        started = time.perf_counter()
        operation()
        timings.append((time.perf_counter() - started) * 1000)

    profiler = cProfile.Profile()
    profiler.runcall(operation)
    stats = pstats.Stats(profiler)
    top_functions = sorted(
        (
            {
                "function": f"{filename}:{line}({name})",
                "calls": primitive_calls,
                "total_seconds": total_time,
                "cumulative_seconds": cumulative_time,
            }
            for (filename, line, name), (
                primitive_calls,
                _,
                total_time,
                cumulative_time,
                _,
            ) in stats.stats.items()
        ),
        key=lambda item: item["cumulative_seconds"],
        reverse=True,
    )[:10]
    return {
        "wall_time_runs_ms": timings,
        "median_wall_time_ms": statistics.median(timings),
        "cprofile_top_cumulative": top_functions,
    }


def _token_score_before_optimization(
    left: Submission, right: Submission, assignment: Assignment
) -> float | None:
    extract_code_features(left.code, assignment.allowed_templates)
    extract_code_features(right.code, assignment.allowed_templates)
    left_features = extract_code_features(left.code, assignment.allowed_templates)
    right_features = extract_code_features(right.code, assignment.allowed_templates)
    if left_features.token_error or right_features.token_error:
        return None
    union = left_features.token_trigrams | right_features.token_trigrams
    if not union:
        return None
    return len(left_features.token_trigrams & right_features.token_trigrams) / len(union)


def _synthetic_submission(base: Submission, index: int, size: int) -> Submission:
    return parse_submission(
        {
            "submission_id": f"profile-{size}-{index}",
            "assignment_id": base.assignment_id,
            "student_id": f"profile-student-{index}",
            "submitted_at": base.submitted_at.isoformat(),
            "text": base.text,
            "code": f"value = {index % 17}\nprint(value)\n",
            "ai_declaration": {"used": False, "description": ""},
        }
    )


if __name__ == "__main__":
    raise SystemExit(main())
