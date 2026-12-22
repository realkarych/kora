from dataclasses import dataclass, field
from datetime import datetime
from math import comb, sqrt
from statistics import NormalDist

from kora.api.run_cost_route import cost_tree
from kora.db.run_cost import SavedAttemptCost
from kora.models.experiments import ArmResult, ExperimentReport, Pair, Role


@dataclass(slots=True)
class Counts:
    correct: int = 0
    incorrect: int = 0
    unknown: int = 0
    labeled: int = 0
    cancelled: int = 0
    failed: int = 0
    late: int = 0
    unverified: int = 0
    seconds: list[float] = field(default_factory=list[float])
    ledger: list[SavedAttemptCost] = field(default_factory=list[SavedAttemptCost])

    def result(self, identity: str, cutoff: datetime) -> ArmResult:
        n = (
            self.correct
            + self.incorrect
            + self.unknown
            + self.late
            + self.failed
            + self.cancelled
            + self.unverified
        )
        cost = cost_tree("run_" + identity, cutoff, tuple(self.ledger)).cost
        priced = (
            cost.completeness == "complete"
            and cost.usd_estimate is not None
            and not self.unverified
        )
        return ArmResult(
            assigned=n,
            correct=self.correct,
            incorrect=self.incorrect,
            unknown=self.unknown,
            labeled=self.labeled,
            cancelled=self.cancelled,
            failed=self.failed,
            late=self.late,
            unverified=self.unverified,
            rate_bounds=(self.correct / n, (self.correct + self.unknown) / n)
            if n and not self.unverified
            else None,
            mean_response_seconds=sum(self.seconds) / len(self.seconds)
            if self.seconds
            else None,
            cost=cost,
            usd_per_correct=float(cost.usd_estimate) / self.correct
            if priced and self.correct and cost.usd_estimate is not None
            else None,
        )


def imbalance(left: int, right: int) -> float | None:
    n = left + right
    if not n:
        return None
    return min(1.0, 2 * sum(comb(n, i) for i in range(min(left, right) + 1)) / 2**n)


def interval(a: ArmResult, b: ArmResult) -> Pair | None:
    if (
        not a.assigned
        or not b.assigned
        or a.unknown
        or b.unknown
        or a.unverified
        or b.unverified
    ):
        return None
    p = (a.correct + 1) / (a.assigned + 2)
    q = (b.correct + 1) / (b.assigned + 2)
    margin = NormalDist().inv_cdf(0.975) * sqrt(
        p * (1 - p) / (a.assigned + 2) + q * (1 - q) / (b.assigned + 2)
    )
    return q - p - margin, q - p + margin


def summarize(
    a: ArmResult,
    b: ArmResult,
    planned: int,
    cutoff: datetime,
    role: Role,
    evidence: str,
    stops: list[str],
) -> ExperimentReport:
    observed = bounds = None
    if a.rate_bounds and b.rate_bounds:
        bounds = (
            b.rate_bounds[0] - a.rate_bounds[1],
            b.rate_bounds[1] - a.rate_bounds[0],
        )
        if not a.unknown and not b.unknown:
            observed = bounds[0]
    probability = imbalance(a.assigned, b.assigned)
    confidence = interval(a, b)
    missing = planned - a.assigned - b.assigned
    blockers = list(stops)
    if a.unverified or b.unverified:
        blockers.append("unverified")
    descriptive = role == "descriptive" and not blockers
    if missing:
        blockers.append("short_intake")
    if not a.assigned or not b.assigned:
        blockers.append("empty_arm")
    if a.labeled < a.assigned or b.labeled < b.assigned:
        blockers.append("incomplete_labels")
    if probability is None or probability < 0.05:
        blockers.append("imbalance")
    if confidence is None or confidence[0] <= 0:
        blockers.append("inconclusive")
    return ExperimentReport(
        cutoff=cutoff,
        planned=planned,
        unassigned=missing,
        baseline=a,
        trial=b,
        difference_bounds=bounds,
        difference=observed,
        interval95=confidence,
        imbalance_p=probability,
        blockers=tuple(dict.fromkeys(blockers)),
        recommend_b=not blockers,
        release_allowed=descriptive or not blockers,
        evidence_digest=evidence,
    )
