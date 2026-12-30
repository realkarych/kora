from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal

from pydantic import MISSING
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.evaluation_plan import (
    Conflict,
    Environment,
    independent,
    named,
)
from kora.api.evaluation_report import CostLedger, EvidenceReader, inspect_run
from kora.api.experiment_stats import Counts, summarize
from kora.api.run_inputs_route import INPUT_LIMITS
from kora.db import evaluations
from kora.db.experiments import Saved, SeriesRow, Store, Ticket
from kora.db.run_input_reads import RunInputBinding, read_params_preview
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.models.evaluations import (
    EvaluationPlan,
    Message,
    Observation,
    Target,
    fingerprint,
)
from kora.models.experiments import (
    MAX_ACTIONS,
    MAX_TOGGLES,
    ExperimentReceipt,
    ExperimentReport,
    Series,
)


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def occurrence(series: Series, slot: int) -> str:
    return f"experiment {series.plan_id} {slot}"


def version(series: Series, ticket: Ticket) -> Target:
    return series.baseline if ticket.arm == "A" else series.trial


def binding(row: SeriesRow) -> Series:
    series = Series.model_validate_json(row.document)
    if (
        series.plan_id != "ev_" + row.id
        or fingerprint(series) != row.digest
        or series.trial.prompt_digest != row.prompt_digest
        or not 0 <= row.assigned <= len(series.sources)
        or not 1 <= row.sequence <= MAX_ACTIONS
    ):
        raise Conflict()
    return series


def exact_classifier(plan: EvaluationPlan) -> bool:
    if plan.checker_digest != plan.rules.checker_digest:
        return False
    if plan.rules.check == "support_topic.exact.v1":
        return plan.outcomes is MISSING and plan.critical is MISSING
    return (
        plan.rules.check == "review.exact.v1"
        and plan.outcomes is not MISSING
        and plan.critical is not MISSING
    )


def halt(row: SeriesRow, reason: Literal["limit", "stale"]) -> SeriesRow:
    return row if row.state == "critical" else replace(row, state=reason)


async def qualifications(
    connection: AsyncConnection,
    plan: EvaluationPlan,
    maker: str,
    reviewer: str,
    *,
    lock: bool,
) -> str | None:
    store = Store(connection, plan.graph_id)
    rows = await store.qualifications(plan.namespace_id, maker, reviewer, lock=lock)
    if len(rows) != 2:
        return None
    return digest(
        "".join(
            owner + changed.isoformat() + granted.isoformat()
            for owner, changed, granted in rows
        )
    )


def require_binding(plan: EvaluationPlan, series: Series) -> None:
    if (
        not exact_classifier(plan)
        or series.outcomes != plan.outcomes
        or series.critical
        != ("billing_as_other" if plan.critical is MISSING else plan.critical)
        or series.plan_digest != fingerprint(plan)
        or series.baseline != plan.baseline
        or series.trial != plan.trial
        or series.selection_revision != plan.revision
        or series.account_revision != plan.account_revision
        or series.profile_digest != plan.profile_digest
        or series.expires_at != plan.expires_at
    ):
        raise Conflict()


async def qualified(
    connection: AsyncConnection,
    env: Environment,
    plan: EvaluationPlan,
    series: Series,
    *,
    lock: bool,
) -> None:
    require_binding(plan, series)
    directory = TeamDirectory()
    maker = await directory.candidate_access(
        connection, series.maker_id, plan.namespace_id, None, lock=lock
    )
    expiry = await directory.reviewer_expiry(
        connection, series.reviewer_id, plan.namespace_id, None, lock=lock
    )
    if (
        maker is None
        or not maker.transcripts
        or not named(env.settings, maker)
        or not independent(plan, series.maker_id)
        or expiry is None
        or expiry <= env.routes.clock.now()
        or series.reviewer_id == series.maker_id
        or not independent(plan, series.reviewer_id)
        or series.qualification_digest
        != await qualifications(
            connection, plan, series.maker_id, series.reviewer_id, lock=lock
        )
    ):
        raise Conflict()


async def assigned_run(
    connection: AsyncConnection, plan: EvaluationPlan, series: Series, ticket: Ticket
) -> evaluations.Parent:
    target = version(series, ticket)
    parent = await evaluations.parent(connection, plan.namespace_id, ticket.run_id)
    if (
        parent is None
        or parent.graph_id != plan.graph_id
        or parent.graph_version_id != target.version[3:]
        or parent.revision != plan.account_revision
        or parent.account_graph != plan.graph_id
        or parent.created_at != ticket.assigned_at
        or parent.idempotency_key != occurrence(series, ticket.slot)
        or ticket.series_id != plan.id[3:]
        or not 0 <= ticket.slot < len(series.sources)
        or ticket.arm not in ("A", "B")
        or ticket.source_digest != series.sources[ticket.slot]
    ):
        raise Conflict()
    return parent


async def source_for(
    connection: AsyncConnection, plan: EvaluationPlan, series: Series, ticket: Ticket
) -> Message:
    await assigned_run(connection, plan, series, ticket)
    target = version(series, ticket)
    raw = await read_params_preview(
        connection,
        RunInputBinding(
            plan.namespace_id, plan.graph_id, target.version[3:], ticket.run_id
        ),
        INPUT_LIMITS,
        8192,
    )
    if (
        raw is None
        or fingerprint(source := Message.model_validate_json(raw))
        != ticket.source_digest
    ):
        raise Conflict()
    return source


def receipt(entry: Saved, row: SeriesRow) -> ExperimentReceipt:
    saved = ExperimentReceipt.model_validate_json(entry.receipt)
    if (
        entry.series_id != row.id
        or saved.plan_id != "ev_" + row.id
        or saved.digest != row.digest
        or entry.digest != fingerprint(saved)
        or entry.action != saved.action
        or entry.actor_id != saved.actor_id
    ):
        raise Conflict()
    return saved


@dataclass(frozen=True, slots=True)
class Records:
    tickets: tuple[Ticket, ...]
    history: tuple[ExperimentReceipt, ...]
    labels: dict[str, ExperimentReceipt]
    toggles: int


async def records(store: Store, row: SeriesRow, series: Series) -> Records:
    tickets = await store.tickets(row.id)
    entries = await store.history(row.id)
    if len(tickets) != row.assigned or len(entries) != row.sequence:
        raise Conflict()
    labels: dict[str, ExperimentReceipt] = {}
    saved: list[ExperimentReceipt] = []
    by_item: dict[str, Ticket] = {}
    accepting = "open"
    for i, entry in enumerate(entries, 1):
        action = receipt(entry, row)
        if entry.number != i or (i == 1) != (entry.action == "authorize"):
            raise Conflict()
        if action.action == "authorize" and (
            action.actor_id != series.maker_id or action.at != series.opened_at
        ):
            raise Conflict()
        if action.action in ("pause", "resume", "stop", "deliver"):
            if not series.opened_at <= action.at < series.intake_until:
                raise Conflict()
            if accepting not in ("open", "paused") or (
                action.action != "stop"
                and (action.action == "resume") != (accepting == "paused")
            ):
                raise Conflict()
            if action.action != "deliver":
                accepting = {"pause": "paused", "resume": "open", "stop": "stopped"}[
                    action.action
                ]
        if action.action == "finalize" and (
            i != row.sequence
            or action.actor_id != series.maker_id
            or not series.cutoff <= action.at < series.expires_at
        ):
            raise Conflict()
        if action.action == "deliver":
            slot = len(by_item)
            if slot >= len(tickets):
                raise Conflict()
            ticket = tickets[slot]
            if (
                ticket.id != action.item
                or ticket.slot != slot
                or ticket.series_id != row.id
                or action.at != ticket.assigned_at
                or ticket.source_digest != series.sources[slot]
                or ticket.source_digest != action.source_digest
                or ticket.arm != action.arm
                or action.run_id != "run_" + ticket.run_id
                or action.actor_id != ticket.actor_id
                or ticket.ticket_digest != action.ticket_digest
                or action.version != version(series, ticket).version
            ):
                raise Conflict()
            by_item[ticket.id] = ticket
            if len(by_item) == len(series.sources):
                accepting = "full"
        if action.action == "label":
            if not action.item or action.item not in by_item:
                raise Conflict()
            ticket = by_item[action.item]
            last = labels.get(ticket.id)
            if (
                action.actor_id != series.reviewer_id
                or action.source_digest != ticket.source_digest
                or not ticket.assigned_at
                <= action.at
                < ticket.assigned_at + timedelta(days=1)
                or action.revision
                != (last.revision if last and last.revision else 0) + 1
                or not action.label
                or action.label.topic not in series.topics
            ):
                raise Conflict()
            labels[ticket.id] = action
        saved.append(action)
    toggles = sum(item.action in ("pause", "resume") for item in saved)
    if (
        len(by_item) != len(tickets)
        or (
            row.state in ("open", "paused", "full", "stopped")
            and row.state != accepting
        )
        or (
            row.state == "closed"
            and (not row.report or accepting not in ("open", "full"))
        )
        or toggles > MAX_TOGGLES
        or (row.report is None) != (row.report_digest is None)
        or (saved[-1].action == "finalize") != (row.report is not None)
        or saved[-1].report_digest != row.report_digest
    ):
        raise Conflict()
    return Records(tickets, tuple(saved), labels, toggles)


async def observation(
    store: Store,
    read: EvidenceReader,
    plan: EvaluationPlan,
    series: Series,
    ticket: Ticket,
    now: datetime,
    ledger: CostLedger,
) -> Observation:
    source = await source_for(store.connection, plan, series, ticket)
    result = await inspect_run(
        store.connection,
        read,
        plan,
        ticket.run_id,
        source,
        version(series, ticket),
        occurrence(series, ticket.slot),
        now,
        ledger,
    )
    if ticket.evidence and fingerprint(result) != ticket.evidence:
        raise Conflict()
    return result


def critical(
    result: Observation,
    ticket: Ticket,
    history: tuple[ExperimentReceipt, ...],
    series: Series,
) -> bool:
    if result.output is None:
        return False
    observed = result.output.topic
    expected = {
        vote.label.topic for vote in history if vote.item == ticket.id and vote.label
    }
    if series.critical == "billing_as_other":
        return observed == "other" and "billing" in expected
    return any(
        pair.expected in expected and pair.observed == observed
        for pair in series.critical
    )


async def compute(
    store: Store,
    read: EvidenceReader,
    plan: EvaluationPlan,
    row: SeriesRow,
    series: Series,
    data: Records,
) -> ExperimentReport:
    stops: list[str] = [] if row.state in ("open", "full", "closed") else [row.state]
    left, right = Counts(), Counts()
    proofs = [
        row.digest,
        *(fingerprint(item) for item in data.history if item.action != "finalize"),
    ]
    for ticket in data.tickets:
        label = data.labels.get(ticket.id)
        group = left if ticket.arm == "A" else right
        group.labeled += int(label is not None)
        previous_costs = len(group.ledger)
        try:
            result = await observation(
                store, read, plan, series, ticket, series.cutoff, group.ledger
            )
        except (Conflict, ValueError):
            if len(group.ledger) == previous_costs:
                group.ledger.append(None)
            result = Observation(run_id="run_" + ticket.run_id, outcome="changed")
        parent = await evaluations.parent(
            store.connection, plan.namespace_id, ticket.run_id
        )
        proofs.append(fingerprint(result))
        if critical(result, ticket, data.history, series):
            stops.append("critical")
        if (
            ticket.evidence is None
            or parent is None
            or parent.finished_at is None
            or not ticket.assigned_at <= parent.finished_at <= series.cutoff
            or await evaluations.unsettled(store.connection, ticket.run_id)
        ):
            group.unverified += 1
        elif result.outcome == "failed":
            group.failed += 1
        elif result.outcome == "cancelled":
            group.cancelled += 1
        elif result.output is None or not result.evidence_digest:
            group.unverified += 1
        else:
            seconds = (parent.finished_at - ticket.assigned_at).total_seconds()
            group.seconds.append(seconds)
            if seconds > series.response_seconds:
                group.late += 1
            elif label is None:
                group.unknown += 1
            elif result.output == label.label:
                group.correct += 1
            else:
                group.incorrect += 1
    a, b = left.result(row.id, series.cutoff), right.result(row.id, series.cutoff)
    if plan.rules.require_price and any(
        x.cost.completeness != "complete" or x.cost.usd_estimate is None for x in (a, b)
    ):
        stops.append("price_incomplete")
    return summarize(
        a,
        b,
        len(series.sources),
        series.cutoff,
        series.role,
        digest("".join(proofs)),
        stops,
    )


async def retire_previous(
    store: Store, row: SeriesRow, env: Environment, *, commit: bool
) -> bool:
    series = binding(row)
    data = await records(store, row, series)
    connection = store.connection
    if store.graph_id != env.settings.graph_id:
        raise Conflict()
    _, plan = await env.plan(connection, row.id)
    require_binding(plan, series)
    if row.report is not None:
        if (
            fingerprint(ExperimentReport.model_validate_json(row.report))
            != row.report_digest
        ):
            raise Conflict()
    elif (
        env.routes.clock.now() < series.expires_at
        and (await env.current(connection)).revision <= series.selection_revision
        and not await GraphAccounts().has_newer_revision(
            connection,
            plan.namespace_id,
            plan.graph_id,
            series.account_revision,
            lock=commit,
        )
        and await qualifications(
            connection, plan, series.maker_id, series.reviewer_id, lock=commit
        )
        == series.qualification_digest
    ):
        return False
    for ticket in data.tickets:
        run = await assigned_run(connection, plan, series, ticket)
        if (
            run.status not in ("succeeded", "failed", "cancelled")
            or run.finished_at is None
            or run.finished_at < ticket.assigned_at
            or await evaluations.unsettled(connection, ticket.run_id)
        ):
            return False
    if commit and row.report is None:
        await store.update(halt(row, "stale"))
    return True


async def release_gate(
    connection: AsyncConnection,
    env: Environment,
    read: EvidenceReader,
    plan: EvaluationPlan,
    paired_digest: str,
    *,
    lock: bool,
) -> tuple[str, str | None, str | None]:
    store = Store(connection, plan.graph_id)
    latest = await store.series()
    if (
        latest
        and latest.id != plan.id[3:]
        and not await retire_previous(store, latest, env, commit=lock)
    ):
        return digest(paired_digest + latest.digest), "experiment_active", None
    row = await store.series(identity=plan.id[3:]) or await store.series(
        prompt=plan.trial.prompt_digest
    )
    if row is None:
        return paired_digest, None, None
    combined = digest(paired_digest + row.digest + (row.report_digest or ""))
    series = binding(row)
    if row.id != plan.id[3:] or paired_digest != series.report_digest:
        return combined, "experiment_stale", None
    if (
        not row.report
        or not row.report_digest
        or env.routes.clock.now() < series.cutoff
    ):
        return (
            combined,
            "experiment_pending" if row.state != "critical" else "critical",
            None,
        )
    try:
        await qualified(connection, env, plan, series, lock=lock)
        data = await records(store, row, series)
        current = await compute(store, read, plan, row, series, data)
        if (
            data.history[-1].action != "finalize"
            or data.history[-1].report_digest != row.report_digest
            or fingerprint(current) != row.report_digest
            or current != ExperimentReport.model_validate_json(row.report)
        ):
            raise Conflict()
    except (Conflict, ValueError):
        return combined, "experiment_stale", None
    if not current.release_allowed:
        return combined, "experiment_blocked", None
    return (
        combined,
        None,
        "recommended" if current.recommend_b else "descriptive_uncertainty",
    )
