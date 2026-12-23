import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.evaluation_plan import Conflict, Environment, target
from kora.api.evaluation_runner import within_limits
from kora.api.evaluations import EvaluationRoutes
from kora.api.experiment_report import (
    binding,
    critical,
    digest,
    exact_classifier,
    halt,
    observation,
    occurrence,
    qualified,
    records,
    source_for,
)
from kora.api.graph_protection import WorkingVersionMissing
from kora.api.run_trigger_limits import START_READ_SECONDS
from kora.db import evaluations
from kora.db.connection import DatabaseSnapshotRejected, DatabaseWriterRejected
from kora.db.experiments import SeriesRow, Store, Ticket
from kora.db.graph_value_json import ObjectReader
from kora.db.reads import namespace_outstanding_usage
from kora.db.team_authentication import TeamAuthorityInvalid, TeamDirectory
from kora.db.transactions import writer_transaction
from kora.engine.cron import current_operator
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.locks import LockError, TransitionLocks
from kora.engine.run_cancellation import RunCancellation, StaleCancellation
from kora.engine.start_acceptance import (
    AcceptanceOutcome,
    StartWrite,
    accept_locked_start,
)
from kora.engine.start_capacity import (
    CapacityOutcome,
    check_manual_start_capacity,
    manual_start_scopes,
)
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.evaluations import EvaluationPlan, Message, fingerprint
from kora.models.experiments import ExperimentCommand, Series
from kora.protocols.authentication import Principal, TeamNamespaceGrant


def deadline(ticket: Ticket) -> datetime:
    return ticket.assigned_at + timedelta(minutes=10)


def check_time(env: Environment, connection: AsyncConnection, until: datetime) -> None:
    def check() -> None:
        if not env.team.confirmed() or env.routes.clock.now() >= until:
            raise Conflict()

    check()
    writer_transaction(connection).before_commit(check)


async def coverage(
    env: Environment,
    writer: AsyncConnection,
    plan: EvaluationPlan,
    cohort: tuple[Message, ...],
) -> None:
    if not exact_classifier(plan):
        raise Conflict()
    for side, status in ((plan.baseline, "active"), (plan.trial, "trial")):
        checked, ir = await target(
            writer,
            env.services,
            env.ns,
            GraphResourceScope(plan.namespace_id, plan.graph_id, side.version[3:]),
            status,
        )
        node = ObjectReader(ir).object()
        for name in ("graph", "nodes", "classify", "config"):
            if not isinstance(child := node.get(name), dict):
                raise Conflict()
            node = child
        prompt = node.get("prompt")
        if (
            checked != side
            or not isinstance(prompt, str)
            or digest(prompt) != side.prompt_digest
        ):
            raise Conflict()
        if any(
            digest(
                prompt
                + "\n\nInput data (JSON)\n"
                + canonical_bytes(item.model_dump()).decode()
            )
            not in env.team.recorded_prompts
            for item in cohort
        ):
            raise Conflict()


@dataclass(frozen=True, slots=True)
class ExperimentRunner:
    evaluations: EvaluationRoutes

    @property
    def env(self) -> Environment:
        return self.evaluations.env

    async def verify(
        self, store: Store, row: SeriesRow, *, lock: bool
    ) -> tuple[Series, EvaluationPlan]:
        series = binding(row)
        connection = store.connection
        record = await self.env.current(connection)
        authority = await TeamDirectory().candidate_access(
            connection, series.maker_id, record.namespace_id, None, lock=lock
        )
        if authority is None:
            raise Conflict()
        report = await self.evaluations.paired(
            connection, record, row.id, series.maker_id, authority, lock=lock
        )
        if not report.eligible or report.report_digest != series.report_digest:
            raise Conflict()
        await qualified(connection, self.env, report.plan, series, lock=lock)
        return series, report.plan

    async def permits(self, connection: AsyncConnection, run_id: str) -> bool:
        env = self.env
        store = Store(connection, env.settings.graph_id)
        try:
            ticket = await store.assignment(run_id)
            if ticket is None or ticket.evidence is not None:
                return False
            row = await store.series(identity=ticket.series_id)
            if (
                not row
                or row.state not in ("open", "paused", "full", "stopped")
                or row.report is not None
            ):
                return False
            series, plan = await self.verify(store, row, lock=False)
            data = await records(store, row, series)
            if (
                not data.tickets
                or ticket != data.tickets[-1]
                or not await within_limits(connection, plan, run_id)
            ):
                return False
            await source_for(connection, plan, series, ticket)
            actor = await current_operator(
                connection,
                plan.namespace_id,
                ticket.actor_id,
                ticket.credential_id,
                env.routes.clock.now,
                team=True,
                lock=False,
            )
            return (
                actor is not None
                and ticket.assigned_at <= env.routes.clock.now() < deadline(ticket)
            )
        except (Conflict, ValueError, WorkingVersionMissing, TeamAuthorityInvalid):
            return False

    async def deliver(
        self,
        store: Store,
        locks: TransitionLocks,
        actor: Principal,
        row: SeriesRow,
        series: Series,
        plan: EvaluationPlan,
        command: ExperimentCommand,
        run_id: str,
    ) -> Ticket:
        source, code = command.source, command.ticket
        env = self.env
        writer = store.connection
        slot = row.assigned
        if (
            not exact_classifier(plan)
            or row.state != "open"
            or slot >= len(series.sources)
            or not source
            or not code
            or fingerprint(source) != series.sources[slot]
            or await store.used(digest(code))
            or await namespace_outstanding_usage(writer, plan.namespace_id)
            or await evaluations.Store(writer, plan.graph_id).active_plan() is not None
        ):
            raise Conflict()
        check_time(env, writer, series.intake_until)
        key = occurrence(series, slot)
        variants: list[StartWrite] = []
        for side in (plan.baseline, plan.trial):
            request, facts = await self.evaluations.runner.prepare(
                writer, plan, actor, side, source, key
            )
            capacity = await check_manual_start_capacity(
                writer,
                locks,
                actor,
                plan.namespace_id,
                plan.graph_id,
                run_id,
                facts.overlap,
                graph_retention=facts.retention,
                team=env.team,
            )
            if capacity.outcome != CapacityOutcome.ROOM:
                raise Conflict()
            variants.append(
                StartWrite(
                    actor,
                    request,
                    key,
                    facts,
                    run_id,
                    env.routes.clock.now(),
                    experiment=(row.id, slot),
                )
            )
        at = env.routes.clock.now()
        if at >= series.intake_until:
            raise Conflict()
        entropy = env.randomness(1)
        if len(entropy) != 1:
            raise Conflict()
        arm = entropy[0] & 1
        accepted = await accept_locked_start(
            writer, locks, replace(variants[arm], at=at), env.services.identifiers
        )
        if accepted.outcome != AcceptanceOutcome.ACCEPTED:
            raise Conflict()
        ticket = Ticket(
            env.services.identifiers.new(),
            row.id,
            slot,
            run_id,
            actor.owner,
            actor.token_id,
            digest(code),
            fingerprint(source),
            "B" if arm else "A",
            at,
            None,
        )
        await store.assign(ticket)
        return ticket

    async def settle(
        self,
        store: Store,
        row: SeriesRow,
        series: Series,
        plan: EvaluationPlan,
        *,
        resume: bool = False,
    ) -> SeriesRow:
        data = await records(store, row, series)
        if not data.tickets or (ticket := data.tickets[-1]).evidence is not None:
            return row
        connection = store.connection
        current = await evaluations.parent(connection, plan.namespace_id, ticket.run_id)
        if not current:
            return halt(row, "stale")
        if current.status in ("pending", "running"):
            if not await within_limits(connection, plan, ticket.run_id):
                return halt(row, "limit")
            if (
                await current_operator(
                    connection,
                    plan.namespace_id,
                    ticket.actor_id,
                    ticket.credential_id,
                    self.env.routes.clock.now,
                    team=True,
                    lock=True,
                )
                is None
            ):
                return halt(row, "stale")
            if resume:
                await source_for(connection, plan, series, ticket)
                check_time(self.env, connection, deadline(ticket))
            return row
        if await evaluations.unsettled(connection, ticket.run_id):
            if resume:
                raise Conflict()
            return row
        result = await observation(
            store,
            self.evaluations.runner.read,
            plan,
            series,
            ticket,
            self.env.routes.clock.now(),
            [],
        )
        await store.seal(ticket, fingerprint(result))
        if critical(result, ticket, data.history):
            return replace(row, state="critical")
        if result.outcome == "limit":
            return halt(row, "limit")
        if result.outcome not in ("pass", "failed", "cancelled"):
            return halt(row, "stale")
        return row

    async def tick(self) -> bool:
        try:
            async with asyncio.timeout(START_READ_SECONDS):
                return await self.step()
        except (
            Conflict,
            DatabaseSnapshotRejected,
            DatabaseWriterRejected,
            LockError,
            SQLAlchemyError,
            StaleCancellation,
            TeamAuthorityInvalid,
            TimeoutError,
            ValueError,
        ):
            return False

    async def step(self) -> bool:
        env = self.env
        ns, graph = env.settings.namespace_id, env.settings.graph_id
        db = env.services.database
        async with db.read_snapshot() as reader:
            store = Store(reader, graph)
            row = await store.series()
            if row is None or row.report or not row.assigned:
                return False
            tickets = await store.tickets(row.id)
            if len(tickets) != row.assigned:
                return False
            ticket = tickets[-1]
            if ticket.evidence is not None:
                return False
            parent = await evaluations.parent(reader, ns, ticket.run_id)
            if (
                parent
                and parent.status in ("pending", "running")
                and env.routes.clock.now() < deadline(ticket)
                and row.state not in ("limit", "critical", "stale")
            ):
                if await self.permits(reader, ticket.run_id):
                    return False
        async with db.transaction() as writer:
            await TransitionLocks(writer).acquire_scopes(manual_start_scopes(ns, graph))
            store = Store(writer, graph)
            if (
                await store.series() != row
                or await store.assignment(ticket.run_id) != ticket
            ):
                return False
            try:
                series, plan = await self.verify(store, row, lock=True)
                updated = await self.settle(store, row, series, plan)
            except (Conflict, ValueError, WorkingVersionMissing, TeamAuthorityInvalid):
                if not env.team.confirmed():
                    raise Conflict() from None
                updated = halt(row, "stale")
            if row != updated:
                await store.update(updated)
            if await store.assignment(ticket.run_id) != ticket:
                return True
            parent = await evaluations.parent(writer, ns, ticket.run_id)
            if (
                not parent
                or parent.status not in ("pending", "running")
                or (
                    updated.state not in ("critical", "stale", "limit")
                    and env.routes.clock.now() < deadline(ticket)
                )
            ):
                return row != updated
        actor = Principal(
            owner=ticket.actor_id,
            token_id=ticket.credential_id,
            kind="user",
            namespaces=(),
            approve=False,
            platform=False,
            runtime=None,
            team_grants=(
                TeamNamespaceGrant(
                    namespace_id=ns,
                    operator=True,
                    viewer=False,
                    editor=False,
                    transcripts=False,
                    admin=False,
                    approve=False,
                ),
            ),
        )
        action = RunCancellation(
            actor,
            env.ns,
            ticket.run_id,
            env.routes.clock.now,
            env.services.identifiers,
            self.evaluations.runner.limits,
        )
        async with db.transaction() as writer:
            await action.stop_experiment(writer, ns)
        return True
