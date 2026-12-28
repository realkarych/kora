from collections import defaultdict
from hashlib import sha256

from kora.engine.eval_causes import CauseObservation, CauseSource
from kora.engine.eval_costs import Effort
from kora.models.improvement import Remark, ReviewRemark
from kora.models.run_events import RunEvent
from kora.models.run_review import Assessment, ReviewEntry

UNKNOWN_EFFORT = Effort(
    human_minutes=None,
    execution_usd=None,
    verification_usd=None,
    judge_usd=None,
    improvement_usd=None,
    experiment_usd=None,
)


def record_remark(
    entry: ReviewEntry, operation: Remark, journal: tuple[RunEvent, ...]
) -> ReviewEntry:
    matches = [
        event
        for event in journal
        if event.attempt_id == operation.attempt_id
        and event.run_id == entry.run_id
        and event.kind in ("attempt.succeeded", "attempt.failed")
    ]
    if len(matches) != 1 or not matches[0].node_path:
        raise ValueError("expected one recorded terminal attempt")
    failed = matches[0].kind == "attempt.failed"
    if failed and operation.intervention_id:
        raise ValueError("manual rework requires a successful attempt")
    remark = ReviewRemark(
        task_id=operation.task_id,
        step=matches[0].node_path,
        attempt_id=operation.attempt_id,
        reason=CauseSource.normalize(operation.reason),
        outcome="failed"
        if failed
        else "succeeded_with_rework"
        if operation.intervention_id
        else "succeeded",
        intervention_id=operation.intervention_id,
        evidence=sha256(
            (entry.actor_digest + matches[0].id + operation.model_dump_json()).encode()
        ).hexdigest(),
    )
    return ReviewEntry.model_validate({**entry.model_dump(), "remark": remark})


def signals(
    entries: list[ReviewEntry],
) -> list[tuple[ReviewEntry, Assessment | ReviewRemark]]:
    seen: set[str] = set()
    result: list[tuple[ReviewEntry, Assessment | ReviewRemark]] = []
    for entry in entries:
        if entry.remark:
            result.append((entry, entry.remark))
        assessment = entry.assessment
        if assessment and assessment.attempt_id and assessment.attempt_id not in seen:
            seen.add(assessment.attempt_id)
            result.append((entry, assessment))
    return result


def observations(task: str, entries: list[ReviewEntry]) -> tuple[CauseObservation, ...]:
    evidence: dict[tuple[str, str], set[str]] = defaultdict(set)
    by_attempt: dict[str, tuple[ReviewEntry, Assessment | ReviewRemark]] = {}
    interventions: dict[str, set[str]] = defaultdict(set)
    failures: set[str] = set()
    for entry, row in signals(entries):
        attempt = row.attempt_id
        if not attempt or not row.reason:
            continue
        if isinstance(row, Assessment) and row.check in ("incomplete", "error"):
            continue
        if isinstance(row, ReviewRemark):
            if row.intervention_id:
                interventions[attempt].add(row.intervention_id)
            if row.outcome == "failed":
                failures.add(attempt)
        by_attempt[attempt] = (entry, row)
        evidence[attempt, row.reason].add(row.evidence)
    result: list[CauseObservation] = []
    for (attempt, reason), digests in evidence.items():
        entry, row = by_attempt[attempt]
        result.append(
            CauseObservation(
                origin="production",
                task_class=task,
                task_id=row.task_id,
                version_id=entry.version_id,
                step=row.step,
                reason=reason,
                run_id=entry.run_id,
                attempt_id=attempt,
                outcome="failed"
                if attempt in failures
                else "succeeded_with_rework"
                if interventions[attempt]
                else "succeeded",
                intervention_ids=tuple(sorted(interventions[attempt])),
                evidence=tuple(sorted(digests)),
                effort=UNKNOWN_EFFORT,
            )
        )
    return tuple(result)
