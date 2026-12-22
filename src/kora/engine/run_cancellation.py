from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from pydantic import ValidationError
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.grant_history import GrantHistoryRejected
from kora.db.graph_physical_queries import NODE_STATUSES
from kora.db.graph_value_json import GraphValueRejected
from kora.db.graph_version_reads import acquire_graph_version
from kora.db.identifiers import Clock, IdentifierGenerator, is_identifier
from kora.db.namespace_reads import granted_namespace_id
from kora.db.run_failure_summary import ATTEMPT_STATUSES
from kora.db.tables import (
    api_token,
    approval_request,
    attempt,
    attempt_claim_read_admission,
    attempt_dispatcher,
    eval_job,
    eval_observation,
    eval_plan,
    event,
    experiment,
    experiment_ticket,
    node_instance,
    run,
    wait,
)
from kora.db.tables import namespace as namespace_table
from kora.db.team_authentication import TeamAuthorityInvalid, TeamDirectory
from kora.db.tokens import REVOKED
from kora.db.transactions import writer_transaction
from kora.db.types import canonical_json, normalise_timestamp
from kora.engine.agent_completion import close_cancelled_attempt
from kora.engine.authorization import (
    NamespaceOperation,
    authorized_namespace_ids,
    permits,
)
from kora.engine.cancellation import (
    CancellationOutcome,
    cancel_pending_run,
    read_pending_state,
)
from kora.engine.claim_context import claim_target
from kora.engine.claim_timing import prepare_claim_timeout
from kora.engine.deadline_records import DeadlineRecordRejected
from kora.engine.expiry import TERMINAL_NODES, finish_cancelled_run
from kora.engine.expiry_context import ACTIVE_ATTEMPT_STATUSES, ExpiryContext
from kora.engine.expiry_reads import ExpiryRun, read_expiry_run_source
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_version_identity import (
    GraphVersionPin,
    read_graph_version_identity,
)
from kora.engine.heartbeat_context import closed_heartbeat_context
from kora.engine.lease_recovery import close_undispatched_attempt
from kora.engine.locks import Scope, ScopeKind, TransitionLocks
from kora.engine.worker_claim_poll import ClaimPollLimits
from kora.engine.worker_history import HistoryAccessRejected
from kora.protocols.authentication import Principal


class StaleCancellation(ValueError):
    def __init__(self, *, terminal: bool = False) -> None:
        super().__init__()
        self.terminal = terminal


class RunMissing(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class CancellationImpact:
    status: str
    cancellable: bool
    revision: str
    nodes: int
    attempts: int
    outstanding: int
    node_ids: tuple[str, ...]
    attempt_ids: tuple[str, ...]
    deadline: datetime | None

    @property
    def terminal(self) -> bool:
        return self.status in ("succeeded", "failed", "cancelled")


@dataclass(frozen=True, slots=True)
class RunCancellation:
    principal: Principal
    namespace: str
    run_id: str
    clock: Clock
    identifiers: IdentifierGenerator
    limits: ClaimPollLimits
    session_active: Callable[[], bool] | None = None
    browser_identity: bool = False
    personal_codex: bool = False

    async def _authorize(self, connection: AsyncConnection, lock: bool) -> str:
        user = self.principal
        namespace = await granted_namespace_id(
            connection,
            self.namespace,
            authorized_namespace_ids(user, NamespaceOperation.MANAGE_RUNS),
        )
        if namespace is None or not permits(user, namespace, NamespaceOperation.READ):
            raise TeamAuthorityInvalid()
        if user.team_grants:
            if lock:
                await connection.scalar(
                    select(namespace_table.c.id)
                    .where(namespace_table.c.id == namespace)
                    .with_for_update(read=True, key_share=True)
                )
            expires = await TeamDirectory().access_expiry(
                connection,
                user.owner,
                namespace,
                None
                if self.browser_identity and self.session_active is not None
                else user.token_id,
                "cancel",
                lock=lock,
            )
            if expires is None:
                raise TeamAuthorityInvalid()
        else:
            token = api_token.c
            statement = select(token.namespaces, token.expires_at).where(
                token.id == user.token_id,
                token.kind == "user",
                token.owner == user.owner,
            )
            if lock:
                statement = statement.with_for_update(read=True)
            with await connection.execute(statement) as result:
                row = result.one_or_none()
            if row is None:
                raise TeamAuthorityInvalid()
            current = Principal.model_validate(
                user.model_dump() | {"namespaces": row.namespaces}
            )
            if not permits(current, namespace, NamespaceOperation.MANAGE_RUNS):
                raise TeamAuthorityInvalid()
            expires = row.expires_at or datetime.max.replace(tzinfo=UTC)

        def check() -> None:
            if (
                expires == REVOKED
                or self.clock() >= expires
                or (self.session_active is not None and not self.session_active())
            ):
                raise TeamAuthorityInvalid()

        parent = run.c
        visible = await connection.scalar(
            select(parent.id).where(
                parent.id == self.run_id,
                parent.namespace_id == namespace,
                parent.idempotency_key.is_(None)
                | ~parent.idempotency_key.startswith("experiment "),
                ~select(experiment_ticket.c.id)
                .where(experiment_ticket.c.run_id == parent.id)
                .exists(),
            )
        )
        check()
        if visible is None:
            raise RunMissing()
        if lock:
            writer_transaction(connection).before_commit(check)
        return namespace

    async def _work_deadline(
        self, connection: AsyncConnection, scope: GraphResourceScope
    ) -> datetime | None:
        node, work = node_instance.c, attempt.c
        earliest = await connection.scalar(
            select(func.min(work.deadline))
            .join(node_instance, node.id == work.node_instance_id)
            .where(
                node.run_id == self.run_id,
                work.status.in_(ACTIVE_ATTEMPT_STATUSES),
                work.desired_state == "run",
            )
        )
        wrappers = select(
            node.node_path, node.started_at, node.deadline_expired_at
        ).where(
            node.run_id == self.run_id,
            node.top_level.is_(True),
            node.kind == "subgraph",
            node.status == "running",
        )
        if not await connection.scalar(select(wrappers.exists())):
            return earliest
        limits = self.limits.snapshot.graph.identity
        stored = await acquire_graph_version(
            connection,
            scope.namespace_id,
            scope.graph_id,
            scope.version_id,
            max_encoded_bytes=limits.max_encoded_bytes,
        )
        if stored is None:
            raise StaleCancellation()
        try:
            pin = GraphVersionPin(
                scope.graph_id,
                scope.version_id,
                stored.digests[1].decode(stored.encoding),
            )
            checked = read_graph_version_identity(stored, pin, limits=limits)
            graph = object_at(checked.values.ir, ["graph"])
            async with connection.stream(wrappers) as rows:
                async for path, started, expired in rows.yield_per(100):
                    if started is None:
                        raise StaleCancellation()
                    if expired is not None:
                        return expired
                    config = object_at(graph, ["nodes", path, "config"])
                    name = config.get("body")
                    if not isinstance(name, str):
                        raise StaleCancellation()
                    definition = object_at(graph, ["subgraphs", name])
                    if "limits" not in definition:
                        continue
                    timeout = object_at(definition, ["limits"]).get("timeout")
                    if timeout is not None and not isinstance(timeout, str):
                        raise StaleCancellation()
                    duration = prepare_claim_timeout(timeout)
                    if isinstance(duration, int):
                        try:
                            at = started + timedelta(microseconds=duration)
                        except OverflowError:
                            continue
                        if earliest is None or at < earliest:
                            earliest = at
        except (GraphValueRejected, DeadlineRecordRejected, UnicodeError):
            raise StaleCancellation() from None
        return earliest

    async def _state(
        self, connection: AsyncConnection, namespace: str, offset: int, limit: int
    ) -> tuple[GraphResourceScope, ExpiryRun | None, CancellationImpact]:
        parent = run.c
        with await connection.execute(
            select(parent.graph_id, parent.target_key, parent.updated_at).where(
                parent.id == self.run_id, parent.namespace_id == namespace
            )
        ) as result:
            row = result.one_or_none()
        if row is None:
            raise RunMissing()
        state = await read_pending_state(
            connection, namespace, row.graph_id, self.run_id
        )
        if state is None:
            raise RunMissing()
        scope = GraphResourceScope(namespace, row.graph_id, state.graph_version_id)
        saved = None
        deadline = None
        eligible = state.outcome() is CancellationOutcome.APPLIED
        if state.status == "running":
            saved = await read_expiry_run_source(
                connection, scope, self.run_id, self.limits.expiry
            )
            deadline = await self._work_deadline(connection, scope)
            now = self.clock()
            eligible = (
                saved is not None
                and state.started_at is not None
                and state.finished_at is None
                and not saved.due_at(now)
                and (deadline is None or deadline > now)
            )
        digest = sha256()
        digest.update(
            canonical_json(
                [
                    "cancel",
                    eligible,
                    deadline.isoformat() if deadline else None,
                    self.principal.owner,
                    namespace,
                    self.run_id,
                    scope.graph_id,
                    row.target_key,
                    row.updated_at.isoformat(),
                    state.model_dump(mode="json"),
                    saved.model_dump(mode="json") if saved else None,
                ]
            ).encode()
        )
        node = node_instance.c
        physical = attempt.c
        sources = attempt_claim_read_admission.c
        waiting = wait.c
        approval = approval_request.c
        owned = node.run_id == self.run_id
        nodes = (
            select(
                node.id,
                node.status,
                node.node_path,
                node.started_at,
                node.deadline_expired_at,
                node.current_attempt_id,
                node.attempt_count,
                node.updated_at,
            )
            .where(owned)
            .order_by(node.id)
        )
        attempts = (
            select(
                physical.id,
                physical.status,
                physical.node_instance_id,
                physical.desired_state,
                physical.cancel_cause,
                physical.deadline,
                physical.deadline_expired_at,
                physical.runtime,
                physical.execution_state,
                physical.execution_domain_id,
                physical.current_dispatcher_open,
                physical.handle.is_not(None),
                sources.source_revision,
                physical.worker_id,
                select(attempt_dispatcher.c.id)
                .where(attempt_dispatcher.c.attempt_id == physical.id)
                .exists(),
                physical.lease_owner,
                physical.lease_epoch,
                physical.grant_history_digest,
                physical.verified_history_digest,
                physical.recovery_required,
                physical.recovery_version,
            )
            .join(node_instance, node.id == physical.node_instance_id)
            .outerjoin(attempt_claim_read_admission, sources.attempt_id == physical.id)
            .where(owned)
            .order_by(physical.id)
        )
        waits = (
            select(
                waiting.id,
                waiting.node_instance_id,
                waiting.updated_at,
                approval.id,
                approval.status,
                approval.updated_at,
            )
            .join(node_instance, node.id == waiting.node_instance_id)
            .outerjoin(approval_request, approval.wait_id == waiting.id)
            .where(owned, waiting.status == "open")
            .order_by(waiting.id, approval.id)
        )
        node_ids: list[str] = []
        attempt_ids: list[str] = []
        node_count = attempt_count = outstanding = 0
        for kind, query in (("node", nodes), ("attempt", attempts), ("wait", waits)):
            digest.update(kind.encode())
            async with connection.stream(query) as stream:
                async for item in stream.yield_per(100):
                    if not is_identifier(item.id):
                        raise StaleCancellation()
                    digest.update(
                        canonical_json(
                            [
                                value.isoformat()
                                if isinstance(value, datetime)
                                else value
                                for value in item
                            ]
                        ).encode()
                    )
                    visible = offset <= node_count + attempt_count < offset + limit
                    if kind == "node":
                        if item.status not in NODE_STATUSES:
                            raise StaleCancellation()
                        if eligible and item.status not in TERMINAL_NODES:
                            node_count += 1
                            if visible:
                                node_ids.append(item.id)
                    elif kind == "attempt":
                        if (
                            item.status not in ATTEMPT_STATUSES
                            or item.desired_state not in ("run", "cancel")
                        ):
                            raise StaleCancellation()
                        if item.status in ACTIVE_ATTEMPT_STATUSES:
                            outstanding += 1
                            if eligible and item.desired_state != "cancel":
                                attempt_count += 1
                                if visible:
                                    attempt_ids.append(item.id)
        return (
            scope,
            saved,
            CancellationImpact(
                state.status,
                eligible,
                digest.hexdigest(),
                node_count,
                attempt_count,
                outstanding,
                tuple(node_ids),
                tuple(attempt_ids),
                deadline,
            ),
        )

    async def preview(
        self, reader: AsyncConnection, offset: int, limit: int
    ) -> CancellationImpact:
        namespace = await self._authorize(reader, False)
        _, _, impact = await self._state(reader, namespace, offset, limit)
        await self._authorize(reader, False)
        return impact

    async def apply(
        self, writer: AsyncConnection, revision: str, reason: str | None
    ) -> int:
        locks = TransitionLocks(writer)
        await locks.acquire_run(self.run_id)
        namespace = await self._authorize(writer, True)
        return await self._cancel(writer, locks, namespace, revision, reason)

    async def stop_experiment(self, writer: AsyncConnection, namespace: str) -> int:
        locks = TransitionLocks(writer)
        await locks.acquire_run(self.run_id)
        t = experiment_ticket.c
        row = (
            await writer.execute(
                select(experiment.c.state, t.assigned_at)
                .join(experiment_ticket, t.series_id == experiment.c.id)
                .where(
                    t.run_id == self.run_id,
                    t.actor_id == self.principal.owner,
                    t.evidence.is_(None),
                )
            )
        ).one_or_none()
        if row is None:
            raise StaleCancellation()
        state, assigned = row
        if state not in (
            "critical",
            "limit",
            "stale",
        ) and self.clock() < assigned + timedelta(minutes=10):
            raise StaleCancellation()
        return await self._cancel(
            writer,
            locks,
            namespace,
            None,
            "timeout" if state not in ("critical", "limit", "stale") else state,
        )

    async def stop_evaluation(self, writer: AsyncConnection, namespace: str) -> int:
        locks = TransitionLocks(writer)
        await locks.acquire_run(self.run_id)
        requested = await writer.scalar(
            select(eval_plan.c.stop_reason)
            .select_from(
                eval_plan.join(eval_job, eval_job.c.plan_id == eval_plan.c.id).join(
                    eval_observation, eval_observation.c.plan_id == eval_plan.c.id
                )
            )
            .where(
                eval_plan.c.operator_id == self.principal.owner,
                eval_plan.c.state == "stopping",
                eval_observation.c.run_id == self.run_id,
            )
        )
        if requested not in ("cancelled", "stale", "limit", "timeout"):
            raise StaleCancellation()
        return await self._cancel(writer, locks, namespace, None, requested)

    async def _cancel(
        self,
        writer: AsyncConnection,
        locks: TransitionLocks,
        namespace: str,
        revision: str | None,
        reason: str | None,
    ) -> int:
        scope, saved, impact = await self._state(writer, namespace, 0, 0)
        if impact.status == "cancelled":
            return impact.outstanding
        if not impact.cancellable or (
            revision is not None and revision != impact.revision
        ):
            raise StaleCancellation(terminal=impact.terminal)
        context = ExpiryContext(
            writer,
            locks,
            scope,
            self.run_id,
            self.clock,
            self.identifiers,
            self.limits.expiry,
            self.limits.snapshot.sources.attempt_row,
        )
        candidates = (
            select(attempt.c.id, attempt.c.runtime, attempt.c.status)
            .join(node_instance, node_instance.c.id == attempt.c.node_instance_id)
            .where(
                node_instance.c.run_id == self.run_id,
                (attempt.c.status == "created")
                | (
                    (attempt.c.status == "claimed")
                    & (attempt.c.execution_state == "stopped")
                    & attempt.c.current_dispatcher_open.is_(False)
                ),
            )
        )
        runtimes = await writer.scalars(
            candidates.with_only_columns(attempt.c.runtime).distinct().limit(101)
        )
        scopes = tuple(Scope(ScopeKind.RUNTIME, (runtime,)) for runtime in runtimes)
        if len(scopes) > 100:
            raise StaleCancellation()
        await locks.acquire_scopes(context.capacity_scopes(None) + scopes)
        now = normalise_timestamp(self.clock())
        await writer.execute(
            insert(event).values(
                id=self.identifiers.new(),
                namespace_id=namespace,
                run_id=self.run_id,
                kind="run.cancellation_requested",
                actor={"kind": "system", "component": "scheduler"}
                if revision is None
                else {
                    "kind": "user",
                    "owner": self.principal.owner,
                    "token_id": self.principal.token_id,
                },
                payload={"revision": impact.revision, "reason": reason},
                at=now,
                created_at=now,
                updated_at=now,
            )
        )
        if saved is None:
            result = await cancel_pending_run(
                writer,
                locks,
                self.principal,
                namespace,
                scope.graph_id,
                self.run_id,
                self.clock,
                self.identifiers,
            )
            if result.outcome is not CancellationOutcome.APPLIED:
                raise StaleCancellation()
            return 0

        def check_deadline() -> None:
            observed = self.clock()
            if saved.due_at(observed) or (
                impact.deadline is not None and observed >= impact.deadline
            ):
                raise StaleCancellation()

        check_deadline()
        writer_transaction(writer).before_commit(check_deadline)
        await finish_cancelled_run(context, saved, timeout=False)
        remaining = candidates
        while True:
            rows = (
                await writer.execute(remaining.order_by(attempt.c.id).limit(100))
            ).all()
            if not rows:
                break
            for item in rows:
                if item.status == "created":
                    target = await claim_target(
                        writer,
                        item.id,
                        self.limits.snapshot.sources,
                        run_id=self.run_id,
                    )
                    if target is not None:
                        await close_undispatched_attempt(
                            context, item.id, body=target.body
                        )
                else:
                    await self._close_stopped(context, item.id)
            remaining = candidates.where(attempt.c.id > rows[-1].id)
        return int(
            (
                await writer.execute(
                    select(func.count())
                    .select_from(attempt)
                    .join(
                        node_instance, node_instance.c.id == attempt.c.node_instance_id
                    )
                    .where(
                        node_instance.c.run_id == self.run_id,
                        attempt.c.status.in_(ACTIVE_ATTEMPT_STATUSES),
                    )
                )
            ).scalar_one()
        )

    async def _close_stopped(self, context: ExpiryContext, attempt_id: str) -> None:
        try:
            current = await closed_heartbeat_context(
                context, attempt_id, self.limits.history, self.limits.worker_bytes
            )
        except (GrantHistoryRejected, HistoryAccessRejected, ValidationError):
            return
        if current is not None:
            await close_cancelled_attempt(
                context, current, personal_codex=self.personal_codex
            )
