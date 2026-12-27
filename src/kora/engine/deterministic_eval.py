from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from typing import Generic, Literal, TypeAlias, TypeVar

Input = TypeVar("Input")
Check: TypeAlias = Literal["pass", "fail", "incomplete", "error"]


@dataclass(frozen=True)
class DeterministicEvaluator(Generic[Input]):
    version: str
    evaluate: Callable[[Input], Check]


@dataclass(frozen=True)
class Control(Generic[Input]):
    name: str
    sample: Input
    expected: Check


@dataclass(frozen=True)
class CheckResult:
    name: str
    expected: Check
    actual: Check


@dataclass(frozen=True)
class CheckerAudit:
    checker_version: str
    results: tuple[CheckResult, ...]

    @property
    def mismatches(self) -> tuple[CheckResult, ...]:
        return tuple(row for row in self.results if row.actual != row.expected)

    @property
    def false_passes(self) -> tuple[str, ...]:
        return tuple(row.name for row in self.mismatches if row.actual == "pass")

    @property
    def false_pass_rate(self) -> Fraction | None:
        negatives = sum(row.expected != "pass" for row in self.results)
        return Fraction(len(self.false_passes), negatives) if negatives else None


def audit_checker(
    evaluator: DeterministicEvaluator[Input], controls: tuple[Control[Input], ...]
) -> CheckerAudit:
    if not controls or len({case.name for case in controls}) != len(controls):
        raise ValueError("expected distinct checker controls")
    return CheckerAudit(
        evaluator.version,
        tuple(
            CheckResult(case.name, case.expected, evaluator.evaluate(case.sample))
            for case in controls
        ),
    )


Change: TypeAlias = Literal[
    "fixed", "regressed", "still_passing", "still_failing", "incomplete"
]


@dataclass(frozen=True)
class Comparison:
    baseline_passed: int
    candidate_passed: int
    changes: tuple[Change, ...]

    @property
    def blocked_by_regression(self) -> bool:
        return "regressed" in self.changes


def _change(before: Check, after: Check) -> Change:
    if before in ("incomplete", "error") or after in ("incomplete", "error"):
        return "incomplete"
    if before == "pass":
        return "still_passing" if after == "pass" else "regressed"
    return "fixed" if after == "pass" else "still_failing"


def compare_checks(
    samples: tuple[Input, ...],
    baseline: Callable[[Input], Check],
    candidate: Callable[[Input], Check],
) -> Comparison:
    if not samples:
        raise ValueError("expected paired samples")
    pairs: tuple[tuple[Check, Check], ...] = tuple(
        (baseline(sample), candidate(sample)) for sample in samples
    )
    return Comparison(
        sum(before == "pass" for before, _ in pairs),
        sum(after == "pass" for _, after in pairs),
        tuple(_change(before, after) for before, after in pairs),
    )
