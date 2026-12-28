from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from typing import Annotated, Literal, TypeAlias

from pydantic import Field

from kora.engine.deterministic_eval import Check
from kora.engine.judge import (
    Blocked,
    JudgeProfile,
    JudgeRequest,
    Judgment,
    Label,
    Live,
    Origin,
    ReviewModel,
    Rubric,
)
from kora.protocols.identity import Count, Sha256

LABELS: tuple[Label, ...] = ("supports", "does_not_support", "insufficient_evidence")


class HumanRating(ReviewModel):
    request_digest: Sha256
    label: Label


class CalibrationPolicy(ReviewModel):
    min_per_label: Annotated[int, Field(gt=0)]
    min_agreement: Annotated[Fraction, Field(ge=0, le=1)]
    max_false_passes: Count
    max_false_fails: Count


@dataclass(frozen=True)
class Cell:
    human: Label
    judge: Label
    count: int


@dataclass(frozen=True)
class Calibration:
    rubric: Rubric
    profile: JudgeProfile
    live_adapter: str | None
    policy: CalibrationPolicy
    matrix: tuple[Cell, ...]
    disagreements: tuple[str, ...]

    @property
    def agreement(self) -> Fraction:
        total = sum(cell.count for cell in self.matrix)
        return Fraction(total - len(self.disagreements), total)

    @property
    def false_passes(self) -> int:
        return sum(
            cell.count
            for cell in self.matrix
            if cell.judge == "supports" and cell.human != "supports"
        )

    @property
    def false_fails(self) -> int:
        return sum(
            cell.count
            for cell in self.matrix
            if cell.judge == "does_not_support" and cell.human == "supports"
        )

    @property
    def false_pass_rate(self) -> Fraction | None:
        negatives = sum(cell.count for cell in self.matrix if cell.human != "supports")
        return Fraction(self.false_passes, negatives) if negatives else None

    @property
    def false_fail_rate(self) -> Fraction | None:
        positives = sum(cell.count for cell in self.matrix if cell.human == "supports")
        return Fraction(self.false_fails, positives) if positives else None

    @property
    def calibrated(self) -> bool:
        return (
            all(
                sum(cell.count for cell in self.matrix if cell.human == label)
                >= self.policy.min_per_label
                for label in LABELS
            )
            and self.agreement >= self.policy.min_agreement
            and self.false_passes <= self.policy.max_false_passes
            and self.false_fails <= self.policy.max_false_fails
        )

    def accepts(self, result: Judgment) -> bool:
        return self.calibrated and (
            self.rubric,
            self.profile,
            self.live_adapter,
        ) == _identity(result)


def _identity(result: Judgment) -> tuple[Rubric, JudgeProfile, str | None]:
    usage = result.execution
    return (
        result.request.rubric,
        result.profile,
        usage.adapter if isinstance(usage, Live) else None,
    )


def calibrate(
    policy: CalibrationPolicy,
    results: tuple[Judgment, ...],
    references: tuple[HumanRating, ...],
) -> Calibration:
    human: dict[str, Label] = {item.request_digest: item.label for item in references}
    if (
        not results
        or len(human) != len(references)
        or len({row.request.run_id for row in results}) != len(results)
        or human.keys() != {row.request_digest for row in results}
    ):
        raise ValueError("expected one blind rating per distinct run")
    identity = _identity(results[0])
    pairs: list[tuple[str, Label, Label]] = []
    for row in results:
        if _identity(row) != identity:
            raise ValueError("mixed judge configuration")
        if isinstance(row.execution, Live) and not row.execution.within_limits:
            raise ValueError("judge usage outside limits")
        pairs.append((row.request.run_id, human[row.request_digest], row.verdict.label))
    return calibrate_labels(policy, *identity, tuple(pairs))


def calibrate_labels(
    policy: CalibrationPolicy,
    rubric: Rubric,
    profile: JudgeProfile,
    adapter: str | None,
    pairs: tuple[tuple[str, Label, Label], ...],
) -> Calibration:
    if not pairs or len({run for run, _, _ in pairs}) != len(pairs):
        raise ValueError("expected one blind rating per distinct run")
    counts = Counter((human, actual) for _, human, actual in pairs)
    disagreements = [run for run, human, actual in pairs if human != actual]
    matrix = tuple(
        Cell(expected, actual, counts[expected, actual])
        for expected in LABELS
        for actual in LABELS
    )
    return Calibration(
        rubric, profile, adapter, policy, matrix, tuple(sorted(disagreements))
    )


Assessment: TypeAlias = (
    Literal["fail", "incomplete", "uncalibrated", "needs_human_review", "usage_blocked"]
    | Label
    | Blocked
)


def assess(
    hard_check: Check,
    current: JudgeRequest | Blocked,
    result: Judgment | None,
    calibration: Calibration | None,
) -> Assessment:
    if current == "unavailable":
        return "unavailable"
    if hard_check == "fail":
        return "fail"
    if hard_check == "error":
        return "checker_error"
    if isinstance(current, str):
        return current
    if hard_check != "pass" or result is None:
        return "incomplete"
    if current.digest != result.request_digest:
        return "unavailable"
    if isinstance(result.execution, Live) and not result.execution.within_limits:
        return "usage_blocked"
    if calibration is None or not calibration.accepts(result):
        return "uncalibrated"
    return calibrated_assessment(result.request.rubric, result.verdict.label)


def calibrated_assessment(
    rubric: Rubric, label: Label
) -> Label | Literal["needs_human_review"]:
    if rubric.criterion.impact == "human_review" and label == "does_not_support":
        return "needs_human_review"
    return label


@dataclass(frozen=True)
class Coverage:
    eligible: int
    selected: int
    scored: int
    unknown: int
    not_selected: int


@dataclass(frozen=True)
class ReviewSlot:
    origin: Origin
    assessment: Assessment | Literal["not_selected"]


def automatic_coverage(slots: tuple[ReviewSlot, ...]) -> Coverage:
    eligible = [row.assessment for row in slots if row.origin == "production"]
    skipped = eligible.count("not_selected")
    selected = len(eligible) - skipped
    scored_outcomes = (
        "supports",
        "does_not_support",
        "needs_human_review",
        "fail",
        "deterministic_failure",
    )
    scored = sum(value in scored_outcomes for value in eligible)
    return Coverage(len(eligible), selected, scored, selected - scored, skipped)
