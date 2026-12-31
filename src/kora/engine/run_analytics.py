from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Literal, Protocol

from kora.engine.approval_cost_totals import add_money, weakest
from kora.engine.pilot_effort import human_minutes
from kora.ir.cost import Completeness, RunCost
from kora.ir.node import EventReason

Origin = Literal[
    "production", "evaluation", "judge", "improvement", "experiment", "check"
]
WaitKind = Literal["worker", "ci", "review", "next_action", "dependency"]
Edge = tuple[str, str]
Interval = tuple[datetime, datetime]
RunOutcome = Literal["succeeded", "failed", "cancelled"]
StepOutcome = Literal[RunOutcome, "skipped", "upstream_failed"]
AttemptOutcome = Literal[RunOutcome, "lost"]
RUN_END: Mapping[str, RunOutcome] = {
    "run.succeeded": "succeeded",
    "run.failed": "failed",
    "run.cancelled": "cancelled",
}
STEP_END: Mapping[str, StepOutcome] = {
    "node.succeeded": "succeeded",
    "node.failed": "failed",
    "node.cancelled": "cancelled",
    "node.skipped": "skipped",
    "node.upstream_failed": "upstream_failed",
}
ATTEMPT_END: Mapping[str, AttemptOutcome] = {
    "attempt.succeeded": "succeeded",
    "attempt.failed": "failed",
    "attempt.cancelled": "cancelled",
    "attempt.lost": "lost",
}


class JournalEvent(Protocol):
    id: str
    run_id: str
    kind: str
    at: datetime
    node_instance_id: str | None
    node_path: str | None
    attempt_id: str | None
    selected_targets: tuple[str, ...] | None

    @property
    def failure_reason(self) -> EventReason | None: ...


class AttemptLedger(Protocol):
    node_path: str
    node_instance_id: str
    attempt_id: str
    cost: RunCost


class NodeLedger(Protocol):
    @property
    def attempts(self) -> tuple[AttemptLedger, ...]: ...


class RunLedger(Protocol):
    run_id: str
    cost: RunCost

    @property
    def nodes(self) -> tuple[NodeLedger, ...]: ...


@dataclass(frozen=True)
class Wait:
    node_path: str
    kind: WaitKind
    start: datetime
    end: datetime


@dataclass(frozen=True)
class HumanAction:
    node_path: str
    kind: Literal["review", "intervention", "rework"]
    minutes: int | None = None


@dataclass(frozen=True)
class RunJournal:
    run_id: str
    graph_version_id: str
    origin: Origin
    events: tuple[JournalEvent, ...]
    task_id: str | None = None
    ledger: RunLedger | None = None
    waits: tuple[Wait, ...] = ()
    actions: tuple[HumanAction, ...] = ()
    transitions: tuple[Edge, ...] = ()
    partial: bool = False


@dataclass(frozen=True)
class Spend:
    completeness: Completeness
    known_usd: Decimal | None
    total_usd: Decimal | None

    @property
    def fully_priced(self) -> bool:
        return self.total_usd is not None


def _spend(cost: RunCost | None) -> Spend:
    if cost is None:
        return Spend("unavailable", None, None)
    known = cost.known_usd_estimate
    total = cost.usd_estimate
    return Spend(
        cost.completeness,
        Decimal(known) if known is not None else None,
        Decimal(total) if total is not None else None,
    )


def _sum_spend(rows: Iterable[Spend]) -> Spend:
    coverage: Completeness = "complete"
    known = None
    priced = True
    for row in rows:
        coverage = weakest(coverage, row.completeness)
        priced &= row.fully_priced
        known = add_money(known, row.known_usd)
    if known is None and priced:
        return Spend("unavailable", None, None)
    return Spend(coverage, known, known if priced else None)


@dataclass(frozen=True)
class Timing:
    work: timedelta
    active_elapsed: timedelta
    waiting: Mapping[WaitKind, timedelta]
    waiting_without_work: timedelta


@dataclass(frozen=True)
class Attempt:
    attempt_id: str
    outcome: AttemptOutcome | None
    reason: EventReason | None
    queue: Interval | None
    work: tuple[Interval, ...] | None
    spend: Spend


@dataclass(frozen=True)
class Step:
    node_path: str
    outcome: StepOutcome | None
    reason: EventReason | None
    attempts: tuple[Attempt, ...]
    waits: tuple[Wait, ...]
    approval_responses: int
    actions: tuple[HumanAction, ...]
    pending_wait: WaitKind | None
    partial: bool


def _duration(intervals: Iterable[Interval]) -> timedelta:
    total = timedelta()
    previous = None
    for start, end in sorted(intervals):
        if previous is not None:
            start = max(start, previous)
        if start < end:
            total += end - start
            previous = end
    return total


def timing(steps: Iterable[Step]) -> Timing:
    """Combine step intervals on the clock of one run."""
    active: list[Interval] = []
    waits: dict[WaitKind, list[Interval]] = {
        "worker": [],
        "ci": [],
        "review": [],
        "next_action": [],
        "dependency": [],
    }
    for step in steps:
        for attempt in step.attempts:
            active.extend(attempt.work or ())
        for wait in step.waits:
            waits[wait.kind].append((wait.start, wait.end))
    elapsed = _duration(active)
    occupied = _duration(active + [span for spans in waits.values() for span in spans])
    return Timing(
        sum((end - start for start, end in active), timedelta()),
        elapsed,
        {kind: _duration(spans) for kind, spans in waits.items()},
        occupied - elapsed,
    )


@dataclass(frozen=True)
class Run:
    run_id: str
    task_id: str | None
    origin: Origin
    outcome: RunOutcome | None
    reason: EventReason | None
    elapsed: timedelta | None
    partial: bool
    steps: Mapping[str, Step]
    transitions: tuple[Edge, ...]
    selections: Mapping[str, tuple[str, ...]]
    spend: Spend

    @property
    def human_minutes(self) -> int | None:
        for step in self.steps.values():
            if step.approval_responses and not any(
                action.kind == "review" for action in step.actions
            ):
                return None
        return human_minutes(
            action.minutes for step in self.steps.values() for action in step.actions
        )

    @property
    def success_with_rework(self) -> bool:
        return self.outcome == "succeeded" and any(
            action.kind == "rework"
            for step in self.steps.values()
            for action in step.actions
        )


@dataclass(frozen=True)
class StepTotals:
    run_ids: tuple[str, ...]
    outcomes: Mapping[StepOutcome | Literal["unknown"], int]
    partial_runs: int
    attempts: int
    retries: int
    attempt_outcomes: Mapping[AttemptOutcome | Literal["unknown"], int]
    work: timedelta
    waiting: Mapping[WaitKind, timedelta]
    approval_responses: int
    interventions: int
    reworks: int
    spend: Spend


@dataclass(frozen=True)
class TransitionTotals:
    run_ids: tuple[str, ...]
    selection_share: Fraction | None


@dataclass(frozen=True)
class History:
    graph_version_id: str
    runs: Mapping[str, Run]
    steps: Mapping[str, StepTotals]
    transitions: Mapping[Edge, TransitionTotals]
    spend: Spend
    spend_by_origin: Mapping[Origin, Spend]

    @property
    def tasks(self) -> int:
        return len({r.task_id for r in self.runs.values() if r.task_id is not None})

    @property
    def attempts(self) -> int:
        return sum(step.attempts for step in self.steps.values())

    @property
    def automatic_feedback_run_ids(self) -> tuple[str, ...]:
        return tuple(
            run.run_id
            for run in self.runs.values()
            if run.origin == "production" and run.outcome is not None
        )


def _one(events: Iterable[JournalEvent], *kinds: str) -> JournalEvent | None:
    matches = [event for event in events if event.kind in kinds]
    if len(matches) > 1:
        raise ValueError("conflicting journal transitions")
    return matches[0] if matches else None


class JournalOrderError(ValueError):
    pass


def _span(first: JournalEvent | None, last: JournalEvent | None) -> Interval | None:
    if first is None or last is None:
        return None
    if first.id >= last.id or first.at > last.at:
        raise JournalOrderError("inverted journal interval")
    return first.at, last.at


def _work(span: Interval, waits: list[Wait]) -> tuple[Interval, ...]:
    start, end = span
    active: list[Interval] = []
    for wait in waits:
        if wait.start >= end:
            break
        if start < wait.start:
            active.append((start, wait.start))
        start = max(start, wait.end)
    if start < end:
        active.append((start, end))
    return tuple(active)


def _step(
    path: str,
    events: list[JournalEvent],
    ledger: dict[str, AttemptLedger],
    waits: list[Wait],
    actions: list[HumanAction],
    incomplete: bool,
) -> Step:
    terminal = _one(events, *STEP_END)
    request = _one(events, "approval.requested")
    response = _one(
        events, "approval.responded", "approval.expired", "approval.invalidated"
    )
    cancelled_review = (
        terminal if terminal and terminal.kind == "node.cancelled" else None
    )
    review = _span(request, response or cancelled_review)
    if review is not None:
        waits.append(Wait(path, "review", *review))
    partial = (
        incomplete
        or terminal is None
        or (review is None and (request is not None or response is not None))
    )
    pending: WaitKind | None = None
    if request and not response and terminal is None:
        pending = "review"
    if any(event.kind == "node.waiting" for event in events) and not waits:
        partial = True
    waits.sort(key=lambda wait: wait.start)
    by_attempt: dict[str, list[JournalEvent]] = defaultdict(list)
    for event in events:
        if event.attempt_id is not None:
            by_attempt[event.attempt_id].append(event)
        elif event.kind.startswith("attempt.") or event.kind == "node.queued":
            partial = True
    for identity in ledger:
        by_attempt.setdefault(identity, [])
    attempts: list[Attempt] = []
    last_finish: JournalEvent | None = None
    for identity, batch in by_attempt.items():
        queued = _one(batch, "node.queued")
        claim = _one(batch, "attempt.claimed")
        finish = _one(batch, *ATTEMPT_END)
        _span(last_finish, queued or claim)
        last_finish = finish
        cancelled = finish is not None and finish.kind == "attempt.cancelled"
        never_claimed = cancelled and not incomplete and claim is None
        queue = _span(queued, finish if never_claimed else claim)
        if queued and not claim and not finish and terminal is None:
            pending = "worker"
        active = _span(claim, finish)
        partial |= queue is None or (active is None and not cancelled)
        saved = ledger.get(identity)
        attempts.append(
            Attempt(
                identity,
                ATTEMPT_END[finish.kind] if finish else None,
                finish.failure_reason if finish else None,
                queue,
                _work(active, waits) if active else None,
                _spend(saved.cost if saved else None),
            )
        )
    for attempt in attempts:
        if attempt.queue:
            waits.append(Wait(path, "worker", *attempt.queue))
    waits.sort(key=lambda wait: wait.start)
    for left, right in zip(waits, waits[1:], strict=False):
        if left.end > right.start:
            raise ValueError("overlapping waits on one step")
    return Step(
        path,
        STEP_END[terminal.kind] if terminal else None,
        terminal.failure_reason if terminal else None,
        tuple(attempts),
        tuple(waits),
        int(response is not None and response.kind == "approval.responded"),
        tuple(actions),
        pending,
        partial,
    )


def _run(journal: RunJournal) -> Run:
    identities: dict[str, JournalEvent] = {}
    nodes: dict[str, str] = {}
    paths: dict[str, str] = {}
    owners: dict[str, str] = {}
    events: dict[str, list[JournalEvent]] = defaultdict(list)
    ledger: dict[str, dict[str, AttemptLedger]] = defaultdict(dict)
    waits: dict[str, list[Wait]] = defaultdict(list)
    actions: dict[str, list[HumanAction]] = defaultdict(list)
    edges = set(journal.transitions)
    selections: dict[str, tuple[str, ...]] = {}
    partial = journal.partial

    def bind(path: str, node: str | None, attempt: str | None) -> None:
        if node is not None and (
            nodes.setdefault(path, node) != node or paths.setdefault(node, path) != path
        ):
            raise ValueError("inconsistent node identity")
        if attempt is not None and owners.setdefault(attempt, path) != path:
            raise ValueError("inconsistent attempt owner")

    for event in journal.events:
        if event.run_id != journal.run_id or event.at.utcoffset() is None:
            raise ValueError("invalid journal scope or clock")
        if identities.setdefault(event.id, event) != event:
            raise ValueError("conflicting journal event identity")
    for event in sorted(identities.values(), key=lambda item: item.id):
        path = event.node_path
        if event.kind.startswith("run."):
            if path or event.node_instance_id or event.attempt_id:
                raise ValueError("invalid run event scope")
            continue
        if path is None:
            partial = True
            continue
        bind(path, event.node_instance_id, event.attempt_id)
        events[path].append(event)
        if event.kind == "branch.selected":
            if event.selected_targets is None:
                partial = True
                continue
            if path in selections:
                raise ValueError("duplicate branch decision")
            prefix = path.rpartition(".")[0]
            selections[path] = tuple(
                f"{prefix}.{target}" if prefix and target != "$fail_attempt" else target
                for target in event.selected_targets
            )
            edges.update((path, target) for target in selections[path])
    if journal.ledger is not None:
        if journal.ledger.run_id != journal.run_id:
            raise ValueError("incorrect ledger scope")
        for node in journal.ledger.nodes:
            for item in node.attempts:
                bind(item.node_path, item.node_instance_id, item.attempt_id)
                rows = ledger[item.node_path]
                if item.attempt_id in rows:
                    raise ValueError("duplicate attempt cost")
                rows[item.attempt_id] = item
    for wait in journal.waits:
        if (
            wait.start.utcoffset() is None
            or wait.end.utcoffset() is None
            or wait.start > wait.end
        ):
            raise ValueError("invalid wait interval")
        waits[wait.node_path].append(wait)
    for action in journal.actions:
        human_minutes((action.minutes,))
        actions[action.node_path].append(action)
    steps = {
        path: _step(
            path,
            events[path],
            ledger[path],
            waits[path],
            actions[path],
            journal.partial,
        )
        for path in sorted(
            events.keys() | ledger.keys() | waits.keys() | actions.keys()
        )
    }
    created = _one(identities.values(), "run.created")
    started = _one(identities.values(), "run.started")
    terminal = _one(identities.values(), *RUN_END)
    if started is None and (steps or (terminal and terminal.kind != "run.cancelled")):
        partial = True
    if terminal and terminal.kind == "run.succeeded" and not steps:
        partial = True
    _span(created, started)
    _span(started, terminal)
    elapsed = _span(created, terminal)
    spend = _spend(journal.ledger.cost if journal.ledger else None)
    if any(identity not in ledger[path] for identity, path in owners.items()):
        spend = _sum_spend(a.spend for step in steps.values() for a in step.attempts)
    return Run(
        journal.run_id,
        journal.task_id,
        journal.origin,
        RUN_END[terminal.kind] if terminal else None,
        terminal.failure_reason if terminal else None,
        elapsed[1] - elapsed[0] if elapsed else None,
        partial or elapsed is None or any(step.partial for step in steps.values()),
        steps,
        tuple(sorted(edges)),
        selections,
        spend,
    )


def _totals(steps: dict[str, Step]) -> StepTotals:
    attempts = [a for step in steps.values() for a in step.attempts]
    times = [timing((step,)) for step in steps.values()]
    actions = Counter(action.kind for step in steps.values() for action in step.actions)
    return StepTotals(
        tuple(steps),
        Counter(step.outcome or "unknown" for step in steps.values()),
        sum(step.partial for step in steps.values()),
        len(attempts),
        sum(max(len(step.attempts) - 1, 0) for step in steps.values()),
        Counter(a.outcome or "unknown" for a in attempts),
        sum((time.work for time in times), timedelta()),
        {
            kind: sum((time.waiting[kind] for time in times), timedelta())
            for kind in times[0].waiting
        },
        sum(step.approval_responses for step in steps.values()),
        actions["intervention"],
        actions["rework"],
        _sum_spend(a.spend for a in attempts),
    )


def analyze_history(
    graph_version_id: str,
    journals: Iterable[RunJournal],
    *,
    allowed_run_ids: frozenset[str],
) -> History:
    """Analyze one pinned version within the caller's current read scope."""
    runs: dict[str, Run] = {}
    steps: dict[str, dict[str, Step]] = defaultdict(dict)
    edges: dict[Edge, list[str]] = defaultdict(list)
    decisions: Counter[str] = Counter()
    selected: Counter[Edge] = Counter()
    charges: dict[Origin, list[Spend]] = defaultdict(list)
    attempt_ids: set[str] = set()
    for journal in journals:
        if journal.run_id not in allowed_run_ids:
            continue
        if journal.graph_version_id != graph_version_id:
            raise ValueError("mixed graph versions")
        run = _run(journal)
        if run.run_id in runs:
            if runs[run.run_id] != run:
                raise ValueError("conflicting run observations")
            continue
        for step in run.steps.values():
            for attempt in step.attempts:
                if attempt.attempt_id in attempt_ids:
                    raise ValueError("attempt belongs to multiple runs")
                attempt_ids.add(attempt.attempt_id)
        runs[run.run_id] = run
        charges[run.origin].append(run.spend)
        for source, targets in run.selections.items():
            decisions[source] += 1
            selected.update((source, target) for target in set(targets))
        for path, step in run.steps.items():
            steps[path][run.run_id] = step
        for edge in run.transitions:
            edges[edge].append(run.run_id)
    return History(
        graph_version_id,
        runs,
        {path: _totals(group) for path, group in steps.items()},
        {
            edge: TransitionTotals(
                tuple(ids),
                Fraction(selected[edge], decisions[edge[0]])
                if selected[edge]
                else None,
            )
            for edge, ids in edges.items()
        },
        _sum_spend(run.spend for run in runs.values()),
        {origin: _sum_spend(rows) for origin, rows in charges.items()},
    )
