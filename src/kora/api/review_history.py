from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.review_contract import Legacy, contract
from kora.api.run_cost_route import cost_tree
from kora.api.run_event_route import DEBUG_KINDS, decode_run_event, event_debug_fields
from kora.db import run_reviews as store
from kora.db.run_cost import read_attempt_costs
from kora.db.run_event_reads import read_event_details, read_run_event_page
from kora.engine.approval_cost_totals import money_text
from kora.engine.eval_causes import (
    CauseGroup,
    CauseObservation,
    CauseReview,
    FollowUp,
    PinnedRelease,
    after_release,
    recurring_causes,
)
from kora.engine.eval_costs import Effort
from kora.engine.run_analytics import RunJournal, analyze_history, timing
from kora.ir.review import ReviewRule
from kora.models.run_events import RunEvent
from kora.models.run_review import (
    Cause,
    Interval,
    Pending,
    Reason,
    ReleaseEffect,
    ReviewEntry,
    RunReview,
    StepStats,
    TransitionStats,
)


async def events(
    reader: AsyncConnection, ns: str, identity: str
) -> tuple[tuple[RunEvent, ...], bool]:
    rows: list[RunEvent] = []
    after = ceiling = None
    for _ in range(4):
        page = await read_run_event_page(reader, ns, identity, ceiling, after, 100)
        items = [decode_run_event(row, "run_" + identity) for row in page[:100]]
        details = await read_event_details(
            reader,
            ns,
            identity,
            tuple(item.id[6:] for item in items if item.kind in DEBUG_KINDS),
        )
        rows.extend(
            event_debug_fields(item, details.get(item.id[6:])) for item in items
        )
        if len(page) <= 100:
            return tuple(rows), False
        ceiling = rows[0].id[6:]
        after = rows[-1].id[6:]
    return tuple(rows), True


def unpack(row: store.SavedReview, item: store.ReviewSource) -> ReviewEntry:
    if row.document is None:
        raise ValueError("unfinished assessment")
    entry = ReviewEntry.model_validate_json(row.document)
    if (
        entry.key != row.key
        or entry.run_id != "run_" + item.id
        or entry.version_id != "gv_" + item.graph.version_id
        or entry.expires_at != row.expires_at
        or entry.run_id not in entry.sources
    ):
        raise ValueError("invalid stored review")
    return entry


@dataclass(frozen=True)
class Group:
    view: Cause
    review: CauseReview
    checker: str
    sources: tuple[str, ...]


def _cause_id(group: CauseGroup) -> str:
    return sha256(
        b"\n".join(row.model_dump_json().encode() for row in group.observations)
    ).hexdigest()


def _groups(task: str, entries: list[ReviewEntry]) -> dict[str, Group]:
    seen: set[str] = set()
    observations: list[CauseObservation] = []
    evidence: dict[str, ReviewEntry] = {}
    for entry in entries:
        assessment = entry.assessment
        if not assessment or not assessment.attempt_id or assessment.attempt_id in seen:
            continue
        seen.add(assessment.attempt_id)
        if not assessment.reason or assessment.check in ("incomplete", "error"):
            continue
        evidence[assessment.attempt_id] = entry
        observations.append(
            CauseObservation(
                origin="production",
                task_class=task,
                task_id=assessment.task_id,
                version_id=entry.version_id,
                step=assessment.step,
                reason=assessment.reason,
                run_id=entry.run_id,
                attempt_id=assessment.attempt_id,
                outcome="succeeded",
                intervention_ids=(),
                evidence=(assessment.evidence,),
                effort=Effort(
                    human_minutes=None,
                    execution_usd=None,
                    verification_usd=None,
                    judge_usd=None,
                    improvement_usd=None,
                    experiment_usd=None,
                ),
            )
        )
    groups: dict[str, Group] = {}
    for group in recurring_causes(tuple(observations), min_tasks=1):
        digest = _cause_id(group)
        decision = next(
            (
                item
                for item in entries
                if item.cause_id == digest and item.action in ("confirm", "reject")
            ),
            None,
        )
        reason = TypeAdapter(Reason).validate_python(group.key.reason)
        review = CauseReview(
            group,
            "confirmed"
            if decision and decision.action == "confirm"
            else "rejected"
            if decision
            else "pending",
            decision.actor_digest if decision else None,
        )
        view = Cause(
            cause_id=digest,
            reason=reason,
            step=group.key.step,
            tasks=group.tasks,
            runs=tuple(sorted({item.run_id for item in group.observations})),
            attempts=group.attempts,
            status="hypothesis" if review.status == "pending" else review.status,
            proposed_change="require_wait_for_update"
            if reason == "fixed_delay"
            else "revise_quote_prompt"
            if reason == "weak_quote"
            else None,
        )
        contributing = [evidence[row.attempt_id] for row in group.observations]
        checkers = {row.assessment.checker for row in contributing if row.assessment}
        if len(checkers) != 1:
            raise ValueError("inconsistent assessment checkers")
        sources = tuple(sorted({run for row in contributing for run in row.sources}))
        groups[digest] = Group(view, review, checkers.pop(), sources)
    return groups


async def follow_up(
    reader: AsyncConnection,
    ns: str,
    item: store.ReviewSource,
    now: datetime,
    groups: dict[str, Group],
) -> list[datetime]:
    if not groups:
        return []
    sample = await store.pinned_sample(reader, ns, item)
    if sample is None:
        return []
    deadlines: list[datetime] = []
    release = PinnedRelease(version_id="gv_" + sample.version, pinned_at=sample.pinned)
    observed: list[tuple[ReviewEntry, datetime]] = []
    for identity, at in sample.runs:
        source = await store.source(reader, ns, identity)
        if not source.eligible(now):
            continue
        for saved in await store.entries(reader, identity, now):
            if not saved.document:
                continue
            entry = unpack(saved, source)
            if entry.assessment:
                observed.append((entry, at))
                if entry.expires_at:
                    deadlines.append(entry.expires_at)
                break
    for digest, group in groups.items():
        checks: list[FollowUp] = []
        for entry, at in observed:
            result = entry.assessment
            if (
                result is None
                or result.step != group.view.step
                or result.checker != group.checker
            ):
                continue
            recurred: bool | None = None
            if result.reason == group.view.reason:
                recurred = True
            elif result.check == "pass" and (
                group.view.reason != "weak_quote" or result.judge == "supports"
            ):
                recurred = False
            checks.append(
                FollowUp(
                    origin="production",
                    task_class=group.review.group.key.task_class,
                    task_id=result.task_id,
                    version_id=entry.version_id,
                    step=result.step,
                    reason=group.view.reason,
                    observed_at=at,
                    recurred=recurred,
                )
            )
        effect = after_release(group.review.group, release, tuple(checks))
        summary = ReleaseEffect(
            pinned_version=release.version_id,
            pinned_at=release.pinned_at,
            status=effect.status,
            checked=len(effect.checked),
            recurred=len(effect.recurred),
            unknown=len(effect.unknown),
        )
        groups[digest] = replace(
            group,
            view=Cause.model_validate(
                {**group.view.model_dump(), "follow_up": summary}
            ),
        )
    return deadlines


async def history(
    reader: AsyncConnection,
    ns: str,
    selected: store.ReviewSource,
    now: datetime,
    *,
    transcripts: bool,
    operator: bool,
    judge_enabled: bool,
) -> tuple[RunReview, dict[str, Group]]:
    journals: list[RunJournal] = []
    records: list[ReviewEntry] = []
    first: datetime | None = None
    version = "gv_" + selected.graph.version_id
    run = "run_" + selected.id
    for identity in await store.recent(reader, ns, selected):
        item = (
            selected
            if identity == selected.id
            else await store.source(reader, ns, identity)
        )
        if identity != selected.id and (
            item.origin != selected.origin or item.origin != "production"
        ):
            continue
        rows, partial = await events(reader, ns, identity)
        if identity == selected.id:
            first = next(
                (event.at for event in rows if event.kind == "run.created"), None
            )
        ledger = cost_tree(
            "run_" + identity, now, await read_attempt_costs(reader, ns, identity)
        )
        journals.append(
            RunJournal(
                "run_" + identity,
                version,
                item.origin if item.origin != "unknown" else "check",
                rows,
                ledger=ledger,
                partial=partial,
            )
        )
        if transcripts and item.eligible(now):
            for row in await store.entries(reader, identity, now):
                if row.document:
                    records.append(unpack(row, item))
    analyzed = analyze_history(
        version, journals, allowed_run_ids=frozenset(j.run_id for j in journals)
    )
    current = analyzed.runs[run]
    total = timing(current.steps.values())
    intervals: list[Interval] = []
    if first:
        for path, step in current.steps.items():
            for attempt in step.attempts:
                for start, end in attempt.work or ():
                    intervals.append(
                        Interval(
                            path=path,
                            activity="work",
                            start_seconds=(start - first).total_seconds(),
                            seconds=(end - start).total_seconds(),
                        )
                    )
            for wait in step.waits:
                intervals.append(
                    Interval(
                        path=path,
                        activity=wait.kind,
                        start_seconds=(wait.start - first).total_seconds(),
                        seconds=(wait.end - wait.start).total_seconds(),
                    )
                )
    records.sort(key=lambda row: row.at, reverse=True)
    rule = (
        await contract(reader, ns, selected)
        if transcripts and selected.eligible(now)
        else None
    )
    task = rule.task if isinstance(rule, ReviewRule) else rule or selected.graph.name
    groups = _groups(task, records)
    deadlines = await follow_up(reader, ns, selected, now, groups)
    deadlines.extend(row.expires_at for row in records if row.expires_at)
    if transcripts and selected.eligible(now) and selected.expires_at:
        deadlines.append(selected.expires_at)
    view = RunReview(
        evidence_expires_at=min(deadlines, default=None),
        run_id=run,
        version_id=version,
        graph=selected.graph.name,
        origin=selected.origin,
        status=selected.status,
        partial=current.partial,
        elapsed_seconds=current.elapsed.total_seconds()
        if current.elapsed is not None
        else None,
        active_seconds=total.active_elapsed.total_seconds(),
        work_seconds=total.work.total_seconds(),
        human_minutes=current.human_minutes,
        pending=tuple(
            Pending(path=step.node_path, kind=step.pending_wait)
            for step in current.steps.values()
            if step.pending_wait and not current.outcome
        ),
        intervals=tuple(sorted(intervals, key=lambda interval: interval.start_seconds)),
        sample=tuple(analyzed.runs),
        steps=tuple(
            StepStats(
                path=path,
                run_ids=node.run_ids,
                retries=node.retries,
                attempts=node.attempts,
                partial=node.partial_runs,
                work_seconds=node.work.total_seconds(),
                wait_seconds={
                    key: value.total_seconds() for key, value in node.waiting.items()
                },
            )
            for path, node in analyzed.steps.items()
        ),
        transitions=tuple(
            TransitionStats(
                source=edge[0],
                target=edge[1],
                runs=stats.run_ids,
                selection_share=float(stats.selection_share)
                if stats.selection_share is not None
                else None,
            )
            for edge, stats in analyzed.transitions.items()
        ),
        known_usd=money_text(analyzed.spend.known_usd),
        usd_estimate=money_text(analyzed.spend.total_usd),
        entries=tuple(entry for entry in records if entry.run_id == run),
        causes=tuple(group.view for group in groups.values()),
        can_review=operator and rule is not None,
        outcomes=rule.outcomes
        if operator and rule and rule != selected.graph.name
        else (),
        judge_enabled=operator and judge_enabled and rule is Legacy.CI,
    )
    return view, groups
