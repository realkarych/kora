import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Protocol

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.run_result_route import RunResultUnavailable
from kora.db.claim_source_values import prepare_claim_sources
from kora.db.claim_sources import acquire_claim_sources
from kora.db.claim_sources_v1 import SOURCE_FIELDS
from kora.db.connection import (
    WRITER_ENTRY_NATIVE_ERRORS,
    Database,
    DatabaseSnapshotRejected,
    DatabaseWriterRejected,
    Dialect,
)
from kora.db.first_claim_basis import (
    first_claim_basis_available,
    read_first_claim_basis,
)
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import attempt, attempt_dispatcher, node_instance, run, worker
from kora.db.transactions import writer_transaction
from kora.engine.agent_completion import finish_agent
from kora.engine.agent_records import AgentArtifact
from kora.engine.branch_selection import BranchInputs
from kora.engine.claim_context import ClaimTarget
from kora.engine.claim_sources import (
    DecodedClaimSources,
    decode_claim_sources,
    update_claim_sources,
)
from kora.engine.expiry_context import ExpiryContext, bounded_json
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.heartbeat_context import (
    HeartbeatContext,
    admit_heartbeat,
    heartbeat_actions,
    heartbeat_context,
    require_heartbeat_lease,
)
from kora.engine.heartbeat_preparation import heartbeat_parent
from kora.engine.locks import LockError, TransitionLocks
from kora.engine.team_execution import TeamExecution
from kora.engine.worker_claim_poll import ClaimPollLimits
from kora.ir import ErrorClass
from kora.models.team_http_worker import WorkerAgentBinding
from kora.models.worker_claims import WorkerClaim
from kora.observability.errors import raise_safe
from kora.protocols.authentication import Principal
from kora.protocols.time import Clock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.protocols.worker_claim_wire import MAX_REQUEST_DESCRIPTOR_BYTES
from kora.protocols.worker_heartbeats import WorkerHeartbeat


class AgentExecutionRefused(ValueError):
    def __init__(self) -> None:
        super().__init__("agent execution was refused")


class AgentPublisher(Protocol):
    async def publish(
        self,
        connection: AsyncConnection,
        claim: WorkerClaim,
        artifacts: tuple[AgentArtifact, AgentArtifact],
        *,
        source_binding_digest: str,
    ) -> None: ...


def _check_identity(claim: WorkerClaim, current: HeartbeatContext) -> None:
    saved, grant = current.attempt, current.grant
    if (
        claim.mode != "execute"
        or grant.mode != claim.mode
        or claim.execution_context.kind not in ("agent", "command")
        or claim.execution_context.runtime != "local"
        or saved.runtime != claim.execution_context.runtime
        or saved.status != "claimed"
        or saved.number != 1
        or saved.recovery_required
        or saved.price_table_id != claim.price_table_id
        or saved.deadline_binding != claim.deadline
        or current.run.graph_version_id != claim.execution_context.graph_version_id
        or current.run.namespace_id != claim.namespace_id
        or current.node.node_path != claim.node_path
        or grant.worker_id != claim.current_grant.worker_id
        or grant.incarnation_id != claim.current_grant.incarnation_id
        or grant.process != claim.current_grant.process
        or claim.grant_history != current.history()
        or claim.grant_history.count != 1
        or claim.execution_request is not None
    ):
        raise AgentExecutionRefused()


class AgentExecution:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        identifiers: IdentifierGenerator,
        limits: ClaimPollLimits,
        records: AgentPublisher,
        *,
        team: TeamExecution | None = None,
    ) -> None:
        self.db = db
        self.clock = clock
        self.identifiers = identifiers
        self.limits = limits
        self.records = records
        self.team = team

    async def cancelled_completion(
        self, principal: Principal, attempt_id: str, binding: WorkerAgentBinding
    ) -> bool:
        team = self.team
        if principal.kind != "service" or principal.owner != binding.worker_id:
            return False
        namespaces = tuple(item.namespace_id for item in principal.namespaces)
        if team is not None and (
            team.worker_id != binding.worker_id
            or team.incarnation_id != binding.incarnation_id
            or team.execution_domain_id != binding.execution_domain_id
            or team.namespace_id not in namespaces
        ):
            return False
        work, grant = attempt.c, attempt_dispatcher.c
        statement = (
            select(bounded_json(work.execution_request, MAX_REQUEST_DESCRIPTOR_BYTES))
            .select_from(
                attempt.join(node_instance, node_instance.c.id == work.node_instance_id)
                .join(run, run.c.id == node_instance.c.run_id)
                .join(attempt_dispatcher, grant.attempt_id == work.id)
                .join(worker, worker.c.id == work.worker_id)
            )
            .where(
                work.id == attempt_id,
                run.c.namespace_id.in_(
                    namespaces if team is None else (team.namespace_id,)
                ),
                run.c.status == "cancelled",
                node_instance.c.current_attempt_id == work.id,
                node_instance.c.status == "cancelled",
                work.status == "cancelled",
                work.desired_state == "cancel",
                work.execution_state == "stopped",
                work.current_dispatcher_open.is_(False),
                work.recovery_required.is_(False),
                work.lease_owner.is_(None),
                work.lease_until.is_(None),
                work.runtime == principal.runtime,
                worker.c.token_id == principal.token_id,
                work.worker_id == binding.worker_id,
                work.execution_domain_id == binding.execution_domain_id,
                work.lease_epoch == binding.lease_epoch,
                grant.id == binding.dispatcher_id,
                grant.worker_id == binding.worker_id,
                grant.incarnation_id == binding.incarnation_id,
                grant.lease_epoch == binding.lease_epoch,
                grant.execution_domain_id == binding.execution_domain_id,
                grant.closed_at.is_not(None),
                grant.evidence.is_not(None),
                work.grant_history_count == 1,
                work.verified_history_count == 1,
                work.verified_history_epoch == binding.lease_epoch,
                work.verified_history_digest == grant.prefix_digest,
            )
        )
        try:
            deadline = asyncio.get_running_loop().time() + self.limits.read_seconds
            async with self.db.read_snapshot(deadline=deadline) as reader:
                raw = await reader.scalar(statement)
            if raw is None:
                return False
            saved = ClaimRequestDescriptor.model_validate(raw)
            return (
                saved.digest
                == saved.storage_ref.address.payload_digest
                == "sha256:" + binding.request_digest
            )
        except (DatabaseSnapshotRejected, SQLAlchemyError, ValidationError):
            return False

    def _confirm(self) -> None:
        if self.team is None or self.team.confirmed() is not True:
            raise AgentExecutionRefused()

    async def _authorized(self, authority: ExpiryContext, claim: WorkerClaim) -> bool:
        team = self.team
        grant = claim.current_grant
        if team is not None and (
            claim.execution_context.kind != "agent"
            or team.harness != claim.resolved_config.get("harness")
            or team.runtime != claim.execution_context.runtime
            or team.worker_id != grant.worker_id
            or team.incarnation_id != grant.incarnation_id
            or team.execution_domain_id != grant.execution_domain_id
            or team.namespace_id != claim.namespace_id
        ):
            raise AgentExecutionRefused()
        permitted = await GraphAccounts().permits_claim(
            authority.connection,
            claim.namespace_id,
            authority.scope.graph_id,
            claim.run_id,
            team=team is not None,
            lock=True,
        )
        if team is None:
            if not permitted:
                raise AgentExecutionRefused()
            return True
        return (
            permitted
            and await team.available_for(
                authority.connection, claim.namespace_id, lock=True
            )
            and team.confirmed() is True
        )

    @asynccontextmanager
    async def _transaction(
        self, claim: WorkerClaim, principal: Principal, *, sealed: bool
    ) -> AsyncGenerator[tuple[ExpiryContext, HeartbeatContext, DecodedClaimSources]]:
        limits = self.limits
        deadline = asyncio.get_running_loop().time() + limits.read_seconds
        try:
            async with self.db.transaction(admission_deadline=deadline) as writer:
                if self.db.dialect is Dialect.POSTGRESQL:
                    await writer.scalar(
                        select(
                            func.set_config(
                                "lock_timeout",
                                f"{max(1, int(limits.read_seconds * 1000))}ms",
                                True,
                            )
                        )
                    )
                locks = TransitionLocks(writer)
                await locks.acquire_run(claim.run_id)
                parent = await heartbeat_parent(
                    writer, claim.attempt_id, principal, limits.history
                )
                if parent.id != claim.run_id:
                    raise AgentExecutionRefused()
                authority = ExpiryContext(
                    writer,
                    locks,
                    GraphResourceScope(
                        parent.namespace_id, parent.graph_id, parent.graph_version_id
                    ),
                    parent.id,
                    self.clock.now,
                    self.identifiers,
                    limits.expiry,
                    limits.history.attempt_row,
                )
                admit_heartbeat(limits.history, limits.worker_bytes, authority)
                body = WorkerHeartbeat(
                    lease_epoch=claim.lease_epoch, dispatcher_id=claim.dispatcher_id
                )
                await locks.acquire_scopes(
                    authority.capacity_scopes(principal.runtime), deadline=deadline
                )
                current = await heartbeat_context(
                    writer,
                    claim.attempt_id,
                    body,
                    principal,
                    self.clock.now,
                    limits.history,
                    limits.worker_bytes,
                    run_id=claim.run_id,
                )
                _check_identity(claim, current)
                if current.sealed != sealed or not await first_claim_basis_available(
                    writer
                ):
                    raise AgentExecutionRefused()
                basis = await read_first_claim_basis(writer, claim.dispatcher_id)
                target = ClaimTarget(current.attempt, current.node, current.run)
                sources = await acquire_claim_sources(
                    writer, target.binding(), limits.snapshot.sources
                )
                if (
                    basis is None
                    or sources is None
                    or sources.revision != basis.source_revision + int(sealed)
                ):
                    raise AgentExecutionRefused()
                decoded = decode_claim_sources(sources)
                require_heartbeat_lease(
                    current.attempt, body, principal, self.clock.now()
                )
                yield authority, current, decoded
        except (
            ValueError,
            LockError,
            DatabaseWriterRejected,
            RunResultUnavailable,
            *WRITER_ENTRY_NATIVE_ERRORS,
        ):
            raise_safe(AgentExecutionRefused())

    async def seal(
        self,
        claim: WorkerClaim,
        principal: Principal,
        descriptor: ClaimRequestDescriptor,
    ) -> None:
        async with self._transaction(claim, principal, sealed=False) as (
            authority,
            current,
            sources,
        ):
            if not await self._authorized(authority, claim):
                raise AgentExecutionRefused()
            now = self.clock.now()
            actions = heartbeat_actions(
                current,
                now,
                current.grant.closed_at is not None,
                current.attempt.execution_state == "stopped",
                False,
            )
            if (
                "seal_request" not in claim.permitted_actions
                or "seal_request" not in actions
                or current.attempt.current_dispatcher_open is not True
                or current.grant.evidence is not None
                or sources.values["execution_request"] is not None
                or descriptor.payload_state != "present"
                or descriptor.retention_class != "combined"
                or descriptor.digest != descriptor.storage_ref.address.payload_digest
                or not 0 < descriptor.storage_ref.total_size <= 1024**2
            ):
                raise AgentExecutionRefused()
            limits = self.limits.snapshot.sources
            allowance = limits.fields[SOURCE_FIELDS.index("execution_request")]
            prepared = prepare_claim_sources(
                {"execution_request": descriptor.model_dump(mode="json")},
                {"execution_request": allowance},
            )
            await update_claim_sources(
                authority.connection,
                authority.locks,
                sources.binding,
                prepared,
                limits,
                sources.revision,
                now,
            )
            if self.team is not None:
                writer_transaction(authority.connection).before_commit(self._confirm)

    async def require_team_dispatch(
        self, claim: WorkerClaim, principal: Principal, digest: str
    ) -> None:
        self._confirm()
        async with self._transaction(claim, principal, sealed=True) as (
            authority,
            current,
            sources,
        ):
            descriptor = ClaimRequestDescriptor.model_validate(
                sources.values["execution_request"]
            )
            saved = current.attempt
            if (
                descriptor.digest != digest
                or not await self._authorized(authority, claim)
                or saved.current_dispatcher_open is not True
                or current.grant.closed_at is not None
                or current.grant.evidence is not None
                or saved.execution_state == "stopped"
                or saved.desired_state != "run"
                or saved.cancel_cause is not None
                or current.inherited_expiry
                or saved.deadline_expired_at is not None
                or (saved.deadline is not None and saved.deadline <= self.clock.now())
                or current.node.current_attempt_id != saved.id
                or current.node.status != "queued"
                or current.run.status != "running"
            ):
                raise AgentExecutionRefused()
            writer_transaction(authority.connection).before_commit(self._confirm)

    async def complete(
        self,
        claim: WorkerClaim,
        principal: Principal,
        descriptor: ClaimRequestDescriptor,
        artifacts: tuple[AgentArtifact, AgentArtifact] | None,
        source_binding_digest: str | None,
        error: ErrorClass | None,
    ) -> None:
        async with self._transaction(claim, principal, sealed=True) as (
            authority,
            current,
            sources,
        ):
            saved = ClaimRequestDescriptor.model_validate(
                sources.values["execution_request"]
            )
            if saved != descriptor:
                raise AgentExecutionRefused()
            if not await self._authorized(authority, claim):
                artifacts = None
                source_binding_digest = None
                error = ErrorClass.INFRASTRUCTURE
            if error is None:
                if artifacts is None or source_binding_digest is None:
                    raise AgentExecutionRefused()
                await self.records.publish(
                    authority.connection,
                    claim,
                    artifacts,
                    source_binding_digest=source_binding_digest,
                )
            elif artifacts is not None or source_binding_digest is not None:
                raise AgentExecutionRefused()
            await finish_agent(
                authority,
                current,
                request_digest=descriptor.digest,
                source_binding_digest=source_binding_digest,
                error=error,
                kind=claim.execution_context.kind,
                personal_codex=self.team is None,
                graph=(
                    GraphVersionPin(
                        current.run.graph_id,
                        current.run.graph_version_id,
                        claim.execution_context.execution_contract_digest,
                    ),
                    self.limits.snapshot.graph,
                ),
                inputs=BranchInputs(artifacts[0].summary_payload, dict(claim.params))
                if artifacts is not None and artifacts[0].summary_payload is not None
                else None,
            )
            if self.team is not None and error is None:
                writer_transaction(authority.connection).before_commit(self._confirm)
