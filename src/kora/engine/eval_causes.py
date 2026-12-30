import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from kora.engine.eval_benchmark import Comparison, Slot
from kora.engine.eval_cases import EvalRecord, Reference, ReviewedCase
from kora.engine.eval_costs import Costs, Effort, summarize_costs
from kora.engine.improvement_proposals import choose_edit
from kora.protocols.identity import Instant, Sha256
from kora.protocols.improvement import ChangeKind, GraphEdit


class CauseSource(EvalRecord):
    origin: Literal["production", "evaluation", "judge", "improvement", "graph_pr"]
    task_class: Reference
    task_id: Reference
    version_id: Reference
    step: Reference
    reason: Reference

    @field_validator("reason", mode="before")
    @classmethod
    def normalize(cls, value: object) -> str:
        if not isinstance(value, str) or len(value) > 128 or not value.isascii():
            raise ValueError("invalid reason code")
        code = value.strip().lower()
        if re.search(r"(?:^|[ ._-])(?:api[._-]?key|secret|token|password) +", code):
            raise ValueError("expected a non-sensitive reason code")
        return re.sub(r"[ _-]+", "_", code)


class CauseObservation(CauseSource):
    run_id: Reference
    attempt_id: Reference
    outcome: Literal["failed", "succeeded", "succeeded_with_rework"]
    intervention_ids: Annotated[tuple[Reference, ...], Field(max_length=128)]
    evidence: Annotated[tuple[Sha256, ...], Field(min_length=1, max_length=64)]
    effort: Effort

    @model_validator(mode="after")
    def check_rework(self) -> Self:
        if self.outcome == "succeeded_with_rework" and not self.intervention_ids:
            raise ValueError("manual rework requires a recorded intervention")
        return self


@dataclass(frozen=True, order=True)
class CauseKey:
    task_class: str
    version_id: str
    step: str
    reason: str


@dataclass(frozen=True)
class CauseGroup:
    key: CauseKey
    observations: tuple[CauseObservation, ...]
    tasks: int
    runs: int
    attempts: int
    interventions: int
    reworked_runs: frozenset[str]
    evidence: frozenset[str]
    costs: Costs

    def qualifies(self, min_tasks: int, severe_reason: str | None) -> bool:
        if min_tasks < 2:
            raise ValueError("recurrence requires at least two distinct tasks")
        if severe_reason is not None:
            return self.tasks == 1 and bool(severe_reason.strip())
        return self.tasks >= min_tasks


def recurring_causes(
    observations: tuple[CauseObservation, ...], *, min_tasks: int = 2
) -> tuple[CauseGroup, ...]:
    if min_tasks < 1:
        raise ValueError("minimum task count must be positive")
    groups: dict[CauseKey, dict[str, CauseObservation]] = defaultdict(dict)
    runs: dict[str, tuple[str, str, str]] = {}
    attempts: dict[str, tuple[str, str, str, Effort]] = {}
    for item in observations:
        row = CauseObservation.model_validate(item)
        if row.origin != "production":
            continue
        run = (row.task_class, row.task_id, row.version_id)
        attempt = (row.run_id, row.step, row.outcome, row.effort)
        if runs.setdefault(row.run_id, run) != run:
            raise ValueError("inconsistent run identity")
        if attempts.setdefault(row.attempt_id, attempt) != attempt:
            raise ValueError("inconsistent attempt identity")
        key = CauseKey(row.task_class, row.version_id, row.step, row.reason)
        if groups[key].setdefault(row.attempt_id, row) != row:
            raise ValueError("conflicting observations for the same attempt")
    result: list[CauseGroup] = []
    for key, by_attempt in sorted(groups.items()):
        rows = tuple(by_attempt[aid] for aid in sorted(by_attempt))
        tasks = len({o.task_id for o in rows})
        if tasks < min_tasks:
            continue
        result.append(
            CauseGroup(
                key=key,
                observations=rows,
                tasks=tasks,
                runs=len({o.run_id for o in rows}),
                attempts=len(rows),
                interventions=len({i for o in rows for i in o.intervention_ids}),
                reworked_runs=frozenset(
                    o.run_id for o in rows if o.outcome == "succeeded_with_rework"
                ),
                evidence=frozenset(digest for o in rows for digest in o.evidence),
                costs=summarize_costs(tuple(o.effort for o in rows)),
            )
        )
    return tuple(result)


@dataclass(frozen=True)
class CauseReview:
    group: CauseGroup
    status: Literal["pending", "rejected", "confirmed"] = "pending"
    reviewer_id: str | None = None

    def for_graph_change(
        self,
        example: ReviewedCase,
        controls: tuple[ReviewedCase, ...],
        checker_sha256: str,
        *,
        kind: ChangeKind | None = None,
    ) -> "GraphChangeEvidence":
        if self.status != "confirmed" or not self.reviewer_id:
            raise ValueError("a human must confirm the cause before graph review")
        return GraphChangeEvidence(
            kind=kind,
            status=self.status,
            confirmed_by=self.reviewer_id,
            controls=controls,
            checker_sha256=checker_sha256,
            observations=self.group.observations,
            example=example,
        )


class GraphChangeEvidence(EvalRecord):
    kind: ChangeKind | None = None
    status: Literal["confirmed"]
    confirmed_by: Reference
    controls: Annotated[tuple[ReviewedCase, ...], Field(min_length=1, max_length=255)]
    checker_sha256: Sha256
    observations: tuple[CauseObservation, ...]
    example: ReviewedCase

    @model_validator(mode="after")
    def bind_example(self) -> Self:
        groups = recurring_causes(self.observations, min_tasks=1)
        if len(groups) != 1 or groups[0].observations != self.observations:
            raise ValueError("expected one production cause")
        if not any(
            row.task_class == self.example.task_class
            and row.version_id == self.example.version_id
            and row.task_id == self.example.task_id
            and row.run_id == self.example.run_id
            for row in self.observations
        ):
            raise ValueError("example must come from the confirmed group")
        cases = (self.example, *self.controls)
        if (
            len({case.task_id for case in cases}) != len(cases)
            or len({case.run_id for case in cases}) != len(cases)
            or len({case.case_id for case in cases}) != len(cases)
            or len({case.conditions.fixture_sha256 for case in cases}) != len(cases)
            or any(
                case.task_class != self.example.task_class
                or case.review != self.example.review
                or case.version_id != self.example.version_id
                or case.partition != self.example.partition
                or not case.reproducible
                for case in cases
            )
            or any(
                control.task_id == row.task_id or control.run_id == row.run_id
                for control in self.controls
                for row in self.observations
            )
        ):
            raise ValueError("expected independent reproducible controls")
        self.checked_edit()
        return self

    def checked_edit(self) -> GraphEdit:
        rule = self.example.review
        if rule and rule.digest != self.checker_sha256:
            raise ValueError("review checker changed")
        cause = self.observations[0]
        return choose_edit(
            rule or self.example.task_class, cause.step, cause.reason, self.kind
        )

    @property
    def change(self) -> str:
        return self.checked_edit().rule

    def ready_for_review(self, report: Comparison, candidate_id: str) -> bool:
        plan = report.plan
        if (
            report.stop_reason
            or any(
                result.missing
                or result.costs.usd.missing
                or result.costs.human_minutes.missing
                for result in report.results
            )
            or self.example.version_id != plan.current.version_id
            or plan.checker_sha256 != self.checker_sha256
            or plan.cases != (self.example, *self.controls)
            or not any(
                c.variant_id == candidate_id and c.version_id != plan.current.version_id
                for c in plan.candidates
            )
        ):
            return False
        changes = report.changes(candidate_id)
        candidate = next(
            r for r in report.results if r.variant.variant_id == candidate_id
        )
        return (
            not changes.incomplete
            and changes.fixed
            == frozenset(
                Slot(self.example.case_id, repeat)
                for repeat in range(1, plan.repeats + 1)
            )
            and candidate.pass_power_k == 1
        )


class FollowUp(CauseSource):
    observed_at: Instant
    recurred: bool | None


class PinnedRelease(EvalRecord):
    version_id: Reference
    pinned_at: Instant


@dataclass(frozen=True)
class Effect:
    previous_version_id: str
    pinned_version_id: str
    checked: frozenset[str]
    recurred: frozenset[str]
    unknown: frozenset[str]

    @property
    def rollback_recommended(self) -> bool:
        return bool(self.recurred)

    @property
    def status(
        self,
    ) -> Literal["recurred", "incomplete", "no_observations", "not_seen"]:
        if self.recurred:
            return "recurred"
        if self.unknown:
            return "incomplete"
        return "not_seen" if self.checked else "no_observations"


def after_release(
    group: CauseGroup, release: PinnedRelease, observations: tuple[FollowUp, ...]
) -> Effect:
    release = PinnedRelease.model_validate(release)
    key = group.key
    if release.version_id == key.version_id:
        raise ValueError("expected a new pinned version")
    previous = {row.task_id for row in group.observations}
    checked: set[str] = set()
    recurred: set[str] = set()
    unknown: set[str] = set()
    for item in observations:
        row = FollowUp.model_validate(item)
        if (
            row.origin != "production"
            or row.task_id in previous
            or row.version_id != release.version_id
            or row.observed_at < release.pinned_at
            or row.task_class != key.task_class
            or row.step != key.step
            or row.reason != key.reason
        ):
            continue
        if row.recurred is None:
            unknown.add(row.task_id)
        else:
            checked.add(row.task_id)
            if row.recurred:
                recurred.add(row.task_id)
    unknown -= recurred
    return Effect(
        key.version_id,
        release.version_id,
        frozenset(checked - unknown),
        frozenset(recurred),
        frozenset(unknown),
    )
