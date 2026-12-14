"""Human review decisions, kept separate from automated analysis reports."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from uuid import uuid4


class TeacherOutcome(str, Enum):
    NO_ISSUE = "no_issue"
    NEEDS_CLARIFICATION = "needs_clarification"
    POLICY_VIOLATION = "policy_violation"


@dataclass(frozen=True)
class TeacherDecision:
    report_id: str
    teacher_id: str
    outcome: TeacherOutcome
    rationale: str = ""
    decision_id: str = field(default_factory=lambda: str(uuid4()))
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        if not self.report_id.strip():
            raise ValueError("report_id must not be empty")
        if not self.teacher_id.strip():
            raise ValueError("teacher_id must not be empty")
        if not self.decision_id.strip():
            raise ValueError("decision_id must not be empty")
        if not isinstance(self.outcome, TeacherOutcome):
            raise ValueError("outcome must be a TeacherOutcome")
        if not isinstance(self.rationale, str):
            raise ValueError("rationale must be a string")
        if (
            self.outcome == TeacherOutcome.POLICY_VIOLATION
            and not self.rationale.strip()
        ):
            raise ValueError("policy_violation requires a non-empty rationale")

    def as_dict(self) -> dict[str, str]:
        return {
            "decision_id": self.decision_id,
            "report_id": self.report_id,
            "teacher_id": self.teacher_id,
            "outcome": self.outcome.value,
            "rationale": self.rationale,
            "created_at": self.created_at.isoformat(),
        }
