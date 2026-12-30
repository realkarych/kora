from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256

from pydantic import MISSING
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.improvement_evidence import observations, signals
from kora.api.review_checks import fixture
from kora.api.review_contract import (
    Contract,
    Legacy,
    contract,
    read_contract,
    review_source,
    review_task,
)
from kora.api.run_cost_route import cost_tree
from kora.api.run_event_route import DEBUG_KINDS, decode_run_event, event_debug_fields
from kora.db import run_reviews as store
from kora.db.run_cost import read_attempt_costs
from kora.db.run_event_reads import read_event_details, read_run_event_page
from kora.engine.approval_cost_totals import money_text
from kora.engine.eval_causes import (
    CauseGroup,
    CauseReview,
    FollowUp,
    PinnedRelease,
    after_release,
    recurring_causes,
)
from kora.engine.improvement_proposals import (
    allowed_edits,
    editable_agent,
    improvement_id,
)
from kora.engine.run_analytics import (
    JournalOrderError,
    RunJournal,
    analyze_history,
    timing,
)
from kora.ir.topology import Graph
from kora.models.improvement import Finding
from kora.models.run_events import RunEvent
from kora.models.run_review import (
    Assessment,
    Cause,
    Interval,
    Pending,
    ReleaseEffect,
    ReviewEntry,
    ReviewInputError,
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
        (store.judge_key(entry.judgment.delivery_id) if entry.judgment else entry.key)
        != row.key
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
    rule: Contract | None
    checker: str | None
    sources: tuple[str, ...]
    assessed_runs: frozenset[str]
    verification_runs: frozenset[str]
    control_tasks: frozenset[str]


def _cause_id(group: CauseGroup) -> str:
    return sha256(
        b"\n".join(row.model_dump_json().encode() for row in group.observations)
    ).hexdigest()


def _comparison_runs(entries: list[ReviewEntry]) -> set[str]:
    return {
        run
        for entry in entries
        if entry.action in ("benchmark", "matrix_run", "handoff")
        for run in entry.sources
    }


def cause_groups(
    name: str, entries: list[ReviewEntry], rule: Contract | None, graph: Graph | None
) -> dict[str, Group]:
    task = review_task(rule, name)
    evidence = {
        (signal.attempt_id, signal.evidence): entry
        for entry, signal in signals(entries)
    }
    compared = _comparison_runs(entries)
    assessed = frozenset(row.run_id for row in entries if row.assessment)
    groups: dict[str, Group] = {}
    for group in recurring_causes(observations(task, entries), min_tasks=1):
        digest = _cause_id(group)
        decision = next(
            (
                item
                for item in entries
                if item.cause_id == digest and item.action in ("confirm", "reject")
            ),
            None,
        )
        reason = group.key.reason
        edits = (
            allowed_edits(rule, group.key.step, reason)
            if rule is not None
            and (graph is None or editable_agent(graph, group.key.step))
            else ()
        )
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
            task_class=task,
            version_id=group.key.version_id,
            interventions=group.interventions,
            reworked_runs=tuple(sorted(group.reworked_runs)),
            allowed_changes=edits,
            finding=None
            if edits
            else Finding(
                owner="graph_owner",
                refusal_reason="unsupported_task_class"
                if rule is None
                else "no_bounded_change",
            ),
            reason=reason,
            step=group.key.step,
            tasks=group.tasks,
            runs=tuple(sorted({item.run_id for item in group.observations})),
            attempts=group.attempts,
            status="hypothesis" if review.status == "pending" else review.status,
            proposed_change="require_wait_for_update"
            if edits and reason == "fixed_delay"
            else "revise_quote_prompt"
            if edits and reason == "weak_quote"
            else None,
        )
        contributing = [
            evidence[row.attempt_id, digest_id]
            for row in group.observations
            for digest_id in row.evidence
        ]
        checkers = {row.assessment.checker for row in contributing if row.assessment}
        if len(checkers) > 1:
            raise ValueError("inconsistent assessment checkers")
        sources = tuple(sorted({run for row in contributing for run in row.sources}))
        identity = improvement_id(task, group.key.version_id, group.key.step, reason)
        verification_runs = compared.copy()
        control_tasks: set[str] = set()
        for item in entries:
            proposal = item.graph_draft.proposal if item.graph_draft else item.proposal
            if proposal and proposal.improvement_id == identity:
                verification_runs.update(item.sources)
                control_tasks.update(proposal.control_tasks)
        groups[digest] = Group(
            view,
            review,
            rule,
            next(iter(checkers), None),
            sources,
            assessed,
            frozenset(verification_runs),
            frozenset(control_tasks),
        )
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
    observed: list[tuple[list[ReviewEntry], datetime]] = []
    compared: set[str] = set()
    pinned_rule: Contract | None = None
    for identity, at in sample.runs:
        source = await review_source(reader, ns, identity)
        if not source.eligible(now):
            continue
        if not observed:
            pinned_rule = await contract(reader, ns, source)
        records = [
            unpack(saved, source)
            for saved in await store.entries(reader, identity, now)
            if saved.document
        ]
        observed.append((records, at))
        compared.update(_comparison_runs(records))
        deadlines.extend(row.expires_at for row in records if row.expires_at)
    for digest, group in groups.items():
        checks: list[FollowUp] = []
        for records, at in observed:
            for entry, result in signals(records):
                if (
                    pinned_rule != group.rule
                    or result.step != group.view.step
                    or (
                        isinstance(result, Assessment)
                        and group.checker is not None
                        and result.checker != group.checker
                    )
                    or entry.run_id in compared
                    or entry.run_id in group.verification_runs
                    or result.task_id in group.control_tasks
                ):
                    continue
                recurred: bool | None = None
                if result.reason == group.view.reason:
                    recurred = True
                elif (
                    isinstance(result, Assessment)
                    and result.check == "pass"
                    and (
                        group.view.reason != "weak_quote" or result.judge == "supports"
                    )
                    and group.view.reason
                    in (
                        "weak_quote",
                        "wrong_action",
                        "fixed_delay",
                        "short_timeout",
                        "invalid_output",
                    )
                ):
                    recurred = False
                checks.append(
                    FollowUp(
                        origin="production",
                        task_class=group.view.task_class,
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
            previous_version=effect.previous_version_id,
            rollback_recommended=effect.rollback_recommended,
            pinned_version=release.version_id,
            pinned_at=release.pinned_at,
            status=effect.status,
            checked=len(effect.checked),
            recurred=len(effect.recurred),
            unknown=len(effect.unknown),
        )
        view = Cause.model_validate({**group.view.model_dump(), "follow_up": summary})
        groups[digest] = replace(group, view=view)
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
            else await review_source(reader, ns, identity)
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
    try:
        analyzed = analyze_history(
            version, journals, allowed_run_ids=frozenset(j.run_id for j in journals)
        )
    except JournalOrderError:
        raise ReviewInputError(
            ("run_id",),
            "Review timing is unavailable because saved events are out of order. "
            "Inspect the run history for this version with the operator.",
        ) from None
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
    records.sort(key=lambda row: (row.at, row.action == "reject"), reverse=True)
    rule, graph = (
        await read_contract(reader, ns, selected)
        if transcripts and selected.eligible(now)
        else (None, None)
    )
    available = rule if operator else None
    checker = MISSING
    if available is not None:
        try:
            checker = (await fixture(reader, ns, selected, available)).checker
        except ReviewInputError:
            available = None
    groups = cause_groups(selected.graph.name, records, rule, graph)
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
        can_review=available is not None,
        checker=checker if available != selected.graph.name else MISSING,
        outcomes=available.outcomes
        if available and available != selected.graph.name
        else (),
        judge_enabled=judge_enabled and available is Legacy.CI,
    )
    return view, groups
