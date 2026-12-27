import asyncio
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import partial

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.evaluation_plan import Conflict, Environment, checked_plan
from kora.api.evaluation_report import (
    EvidenceReader,
    cell,
    input_matches,
    key,
    observations,
    observe,
)
from kora.api.graph_protection import WorkingVersionMissing
from kora.api.run_trigger_limits import START_PREPARATION, START_READ_SECONDS
from kora.api.run_trigger_route import prepare_facts
from kora.db import evaluations as storage
from kora.db.connection import DatabaseSnapshotRejected, DatabaseWriterRejected
from kora.db.reads import namespace_outstanding_usage
from kora.db.run_event_reads import read_result_status
from kora.db.team_authentication import TeamAuthorityInvalid
from kora.db.transactions import writer_transaction
from kora.engine.cron import current_operator
from kora.engine.graph_accounts import GraphAccountRejected
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_snapshot import acquire_graph_snapshot
from kora.engine.locks import LockError, TransitionLocks
from kora.engine.run_cancellation import RunCancellation, StaleCancellation
from kora.engine.start_acceptance import (
    AcceptanceOutcome,
    StartWrite,
    accept_locked_start,
)
from kora.engine.start_capacity import manual_start_scopes
from kora.engine.start_facts import ManualStartFacts, SelectedStartVersion
from kora.engine.start_records import (
    PreparedManualStartRequest,
    prepare_manual_start_request,
)
from kora.engine.start_replay import StartReadFailed, read_manual_start_candidate
from kora.engine.worker_claim_poll import ClaimPollLimits
from kora.models.evaluations import EvaluationPlan, Message, Target, fingerprint
from kora.protocols.authentication import Principal, TeamNamespaceGrant


def expired(env: Environment, row: storage.PlanRecord, plan: EvaluationPlan) -> bool:
    now = env.routes.clock.now()
    return (
        row.started_at is None
        or now >= row.started_at + timedelta(seconds=plan.rules.seconds)
        or now >= plan.expires_at
    )


async def require_job(
    env: Environment,
    connection: AsyncConnection,
    row: storage.PlanRecord,
    plan: EvaluationPlan,
    *,
    lock: bool,
) -> Principal:
    if row.state != "running" or not row.reviewer_id or expired(env, row, plan):
        raise Conflict()
    if row.operator_id is None or row.credential_id is None:
        raise Conflict()
    record = await env.current(connection)
    await env.require(connection, record, plan, row.reviewer_id, lock=lock)
    operator = await current_operator(
        connection,
        plan.namespace_id,
        row.operator_id,
        row.credential_id,
        env.routes.clock.now,
        team=True,
        lock=lock,
    )
    if operator is None:
        raise Conflict()
    return operator


async def within_limits(
    connection: AsyncConnection, plan: EvaluationPlan, run_id: str
) -> bool:
    completion_reserve = 12
    return await storage.first_attempt_only(
        connection, run_id
    ) and await storage.event_count(connection, run_id, plan.events_per_run) <= (
        plan.events_per_run - completion_reserve
    )


@dataclass(frozen=True, slots=True)
class EvaluationRunner:
    env: Environment
    read: EvidenceReader
    limits: ClaimPollLimits

    async def permits(self, connection: AsyncConnection, run_id: str) -> bool:
        graph = self.env.settings.graph_id
        row = await storage.claim(connection, graph, run_id)
        if row is None:
            return False
        try:
            job, plan = await checked_plan(connection, graph, row.plan_id)
            if (
                not 0 <= row.slot < plan.max_runs
                or not await within_limits(connection, plan, run_id)
                or not await input_matches(connection, plan, row.slot, run_id)
                or key(plan, row.slot) != row.idempotency_key
                or cell(plan, row.slot)[1].version != "gv_" + row.graph_version_id
            ):
                return False
            await require_job(self.env, connection, job, plan, lock=False)
            return True
        except (Conflict, ValueError, TeamAuthorityInvalid):
            return False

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
            StartReadFailed,
            StaleCancellation,
            TeamAuthorityInvalid,
            TimeoutError,
            ValueError,
        ):
            return False

    async def step(self) -> bool:
        env = self.env
        graph = env.settings.graph_id
        database = env.services.database
        async with database.read_snapshot() as reader:
            identity = await storage.Store(reader, graph).active_plan()
            if identity is None:
                return False
        ids = env.services.identifiers
        namespace = env.settings.namespace_id
        run_id = ids.new()
        async with database.transaction() as writer:
            locks = TransitionLocks(writer)
            await locks.acquire_run(run_id)
            await locks.acquire_scopes(manual_start_scopes(namespace, graph))
            store = storage.Store(writer, graph)
            if await store.active_plan() != identity:
                return False
            job, plan = await checked_plan(writer, graph, identity)
            rows = await observations(writer, plan)
            active = rows[-1] if rows and rows[-1].evidence is None else None
            if job.operator_id is None or job.credential_id is None:
                raise Conflict()
            stop = job.stop_reason
            operator = None
            if not stop:
                try:
                    operator = await require_job(env, writer, job, plan, lock=True)
                except (
                    Conflict,
                    GraphAccountRejected,
                    TeamAuthorityInvalid,
                    WorkingVersionMissing,
                ):
                    stop = "timeout" if expired(env, job, plan) else "stale"
            now = env.routes.clock.now()
            cancel = None
            if active is not None:
                current = active.run_id
                status = await read_result_status(writer, namespace, current)
                if status in ("pending", "running"):
                    if not stop and not await within_limits(writer, plan, current):
                        stop = "limit"
                    if not stop:
                        try:
                            if await input_matches(writer, plan, active.slot, current):
                                return False
                        except ValueError:
                            pass
                        stop = "stale"
                    cancel = current
                elif await storage.unsettled(writer, current):
                    return False
                else:
                    result = await observe(writer, self.read, plan, active, now, [])
                    await storage.seal(writer, current, fingerprint(result))
                    if result.outcome == "limit":
                        stop = "limit"
            if cancel is not None:
                await store.transition(identity, "stopping", stop=stop)
            elif stop or len(rows) == plan.max_runs:
                await store.transition(identity, "finished", at=now, stop=stop)
                return True
            elif operator is not None:
                if await namespace_outstanding_usage(writer, namespace):
                    return active is not None
                return await self.launch(
                    writer, locks, job, plan, len(rows), operator, run_id
                )
        if cancel is not None:
            principal = Principal(
                owner=job.operator_id,
                token_id=job.credential_id,
                kind="user",
                namespaces=(),
                approve=False,
                platform=False,
                runtime=None,
                team_grants=(
                    TeamNamespaceGrant(
                        namespace_id=namespace,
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
                principal,
                plan.namespace,
                cancel,
                env.routes.clock.now,
                ids,
                self.limits,
            )
            async with database.transaction() as writer:
                await action.stop_evaluation(writer, namespace)
            return True
        return False

    async def launch(
        self,
        writer: AsyncConnection,
        locks: TransitionLocks,
        job: storage.PlanRecord,
        plan: EvaluationPlan,
        slot: int,
        actor: Principal,
        run_id: str,
    ) -> bool:
        env = self.env
        case, target, _ = cell(plan, slot)
        occurrence = key(plan, slot)
        request, facts = await self.prepare(
            writer, plan, actor, target, case.params, occurrence
        )

        def check() -> None:
            if expired(env, job, plan) or not env.team.confirmed():
                raise Conflict()

        check()
        writer_transaction(writer).before_commit(check)
        write = StartWrite(
            actor,
            request,
            occurrence,
            facts,
            run_id,
            env.routes.clock.now(),
            evaluation=(plan.id[3:], slot),
        )
        accepted = await accept_locked_start(
            writer, locks, write, env.services.identifiers
        )
        if accepted.outcome != AcceptanceOutcome.ACCEPTED:
            raise Conflict()
        await storage.save_slot(writer, plan.id[3:], slot, run_id)
        return True

    async def prepare(
        self,
        writer: AsyncConnection,
        plan: EvaluationPlan,
        actor: Principal,
        target: Target,
        source: Message,
        occurrence: str,
    ) -> tuple[PreparedManualStartRequest, ManualStartFacts]:
        env = self.env
        version = target.version[3:]
        scope = GraphResourceScope(plan.namespace_id, plan.graph_id, version)
        request = prepare_manual_start_request(
            plan.namespace_id,
            plan.graph_id,
            source.model_dump(),
            graph_version_id=version,
        )
        candidate = await read_manual_start_candidate(
            writer, actor, request, occurrence
        )
        if candidate.version_id != version:
            raise Conflict()
        async with env.services.preparer.reserve() as reservation:
            if reservation is None:
                raise TimeoutError()
            snapshot = await acquire_graph_snapshot(
                writer, scope, START_PREPARATION.snapshot
            )
            selected = SelectedStartVersion(
                plan.namespace_id, plan.graph_id, version, snapshot, candidate
            )
            facts = await reservation.run(
                partial(
                    prepare_facts,
                    selected,
                    request,
                    replace(env.services.selection, repository_grants=()),
                    occurrence,
                    env.team,
                )
            )
        if (
            not isinstance(facts, ManualStartFacts)
            or facts.pin.execution_contract_digest != target.contract_digest
        ):
            raise Conflict()

        return request, facts
