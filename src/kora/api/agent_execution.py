import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Protocol

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.run_result_route import RunResultUnavailable
from kora.db.attempt_patches import save_patch
from kora.db.attempt_trace import trace_allowed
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
from kora.db.run_revisions import pin_revision, read_revision
from kora.db.transactions import writer_transaction
from kora.engine.agent_completion import (
    cancelled_completion_matches,
    finish_agent,
    verify_trace_authority,
)
from kora.engine.agent_records import AgentArtifact, BranchSourcesPublished
from kora.engine.attempt_claims import claim_policy_current
from kora.engine.attempt_trace import TraceReceipt, publish_trace
from kora.engine.branch_selection import BranchInputs
from kora.engine.claim_context import ClaimTarget, claim_body
from kora.engine.claim_sources import (
    DecodedClaimSources,
    decode_claim_sources,
    update_claim_sources,
)
from kora.engine.expiry_context import ExpiryContext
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
from kora.engine.repair_review import RepairNeeded, RepairReview
from kora.engine.report_inputs import BranchValue
from kora.engine.team_execution import TeamExecution
from kora.engine.worker_claim_poll import ClaimPollLimits
from kora.ir import ErrorClass
from kora.ir.agent_workspace import (
    PERSONAL_HARNESSES,
    commit_id,
    pinned_workspace,
    repository_request,
)
from kora.ir.json import JsonObject
from kora.ir.node import ExecutionFailureReason
from kora.ir.personal_dag import MAX_ATTEMPTS
from kora.ir.validation_diagnosis import ValidationDiagnosis
from kora.models.team_http_worker import WorkerAgentBinding, WorkerPatch
from kora.models.worker_claims import WorkerClaim
from kora.observability.errors import raise_safe
from kora.protocols.attempt_trace import (
    TRACE_VERSION,
    AttemptTrace,
    TraceIndex,
    TraceVersion,
    decode_trace,
)
from kora.protocols.authentication import Principal
from kora.protocols.history import chain_step, record_bytes
from kora.protocols.storage_models import ContentRef
from kora.protocols.time import Clock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.protocols.worker_heartbeats import WorkerHeartbeat

TRACE_CHECK_SECONDS = 2.0
SETTLEMENT_RESERVE_SECONDS = 3.0


class AgentExecutionRefused(ValueError):
    def __init__(self) -> None:
        super().__init__("agent execution was refused")


class _TraceOmitted(RuntimeError):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class PreparedPatch:
    receipt: WorkerPatch
    payload: bytes | None


class AgentPublisher(Protocol):
    async def stage_trace(
        self, claim: WorkerClaim, request: ClaimRequestDescriptor, payload: bytes
    ) -> ContentRef: ...

    async def stage_branch_value(
        self, namespace: str, producer: str, artifact: AgentArtifact
    ) -> BranchValue: ...

    async def publish(
        self,
        connection: AsyncConnection,
        claim: WorkerClaim,
        artifacts: tuple[AgentArtifact, AgentArtifact],
        *,
        source_binding_digest: str,
    ) -> None: ...


def _check_runtime(
    claim: WorkerClaim, current: HeartbeatContext, team: TeamExecution | None
) -> None:
    saved, grant = current.attempt, current.grant
    if saved.runtime == "docker":
        history = claim.grant_history
        if (
            team is None
            or team.runtime != saved.runtime
            or team.namespace_id != current.run.namespace_id
            or claim.execution_context.kind != "agent"
            or grant.lease_epoch != 1
            or grant.process is None
            or not grant.process.leads_group
            or None in grant.process.identity_key()
            or history.digest
            != chain_step(history.seed(), record_bytes(claim.current_grant))
        ):
            raise AgentExecutionRefused()
    elif saved.runtime != "local":
        raise AgentExecutionRefused()


def _check_identity(
    claim: WorkerClaim, current: HeartbeatContext, team: TeamExecution | None
) -> None:
    _check_runtime(claim, current, team)
    saved, grant = current.attempt, current.grant
    if (
        claim.mode != "execute"
        or grant.mode != claim.mode
        or claim.execution_context.kind not in ("agent", "command")
        or saved.runtime != claim.execution_context.runtime
        or saved.status != "claimed"
        or not 1
        <= saved.number
        <= (MAX_ATTEMPTS if team is None or team.local_team else 1)
        or saved.recovery_required
        or saved.price_table_id != claim.price_table_id
        or saved.deadline_binding != claim.deadline
        or current.run.graph_version_id != claim.execution_context.graph_version_id
        or current.run.namespace_id != claim.namespace_id
        or current.node.node_path != claim.node_path
    ):
        raise AgentExecutionRefused()
    if (
        grant.worker_id != claim.current_grant.worker_id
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
        namespaces: tuple[str, ...] = tuple(
            item.namespace_id for item in principal.namespaces
        )
        if team is not None:
            if (
                team.worker_id != binding.worker_id
                or team.incarnation_id != binding.incarnation_id
                or team.execution_domain_id != binding.execution_domain_id
                or team.namespace_id is None
                or team.namespace_id not in namespaces
            ):
                return False
            namespaces = (team.namespace_id,)
        try:
            deadline = asyncio.get_running_loop().time() + self.limits.read_seconds
            async with self.db.read_snapshot(deadline=deadline) as reader:
                return await cancelled_completion_matches(
                    reader,
                    principal,
                    attempt_id,
                    namespaces,
                    worker_id=binding.worker_id,
                    incarnation_id=binding.incarnation_id,
                    execution_domain_id=binding.execution_domain_id,
                    lease_epoch=binding.lease_epoch,
                    dispatcher_id=binding.dispatcher_id,
                    request_digest=binding.request_digest,
                    personal=team is None or team.local_team,
                )
        except (DatabaseSnapshotRejected, SQLAlchemyError, ValidationError):
            return False

    def _confirm(self) -> None:
        if self.team is None or self.team.confirmed() is not True:
            raise AgentExecutionRefused()

    async def _authorized(self, authority: ExpiryContext, claim: WorkerClaim) -> bool:
        return await self._permitted(
            authority.connection, authority.scope.graph_id, claim, lock=True
        )

    async def _permitted(
        self,
        connection: AsyncConnection,
        graph_id: str,
        claim: WorkerClaim,
        *,
        lock: bool,
    ) -> bool:
        team = self.team
        grant = claim.current_grant
        if team is not None and (
            (
                claim.execution_context.kind == "agent"
                and team.harness != claim.resolved_config.get("harness")
            )
            or (claim.execution_context.kind != "agent" and not team.local_team)
            or team.runtime != claim.execution_context.runtime
            or team.worker_id != grant.worker_id
            or team.incarnation_id != grant.incarnation_id
            or team.execution_domain_id != grant.execution_domain_id
            or team.namespace_id != claim.namespace_id
        ):
            raise AgentExecutionRefused()
        permitted = await GraphAccounts().permits_claim(
            connection,
            claim.namespace_id,
            graph_id,
            claim.run_id,
            team=team is not None,
            recorded=team.recorded_claim if team else None,
            lock=lock,
        )
        if team is None:
            if not permitted:
                raise AgentExecutionRefused()
            return True
        return (
            permitted
            and await team.available_for(connection, claim.namespace_id, lock=lock)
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
                _check_identity(claim, current, self.team)
                if current.sealed != sealed or not await first_claim_basis_available(
                    writer
                ):
                    raise AgentExecutionRefused()
                basis = await read_first_claim_basis(writer, claim.dispatcher_id)
                target = ClaimTarget(current.attempt, current.node, current.run)
                if not current.node.top_level:
                    if self.team is not None and not self.team.local_team:
                        raise AgentExecutionRefused()
                    iteration = await claim_body(writer, current.node)
                    if iteration is None:
                        raise AgentExecutionRefused()
                    target = replace(target, body=iteration)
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

    def _supports_trace(self, claim: WorkerClaim) -> bool:
        harness = claim.resolved_config.get("harness")
        return harness in (
            PERSONAL_HARNESSES
            if self.team is None
            or self.team.local_team
            or self.team.runtime == "docker"
            else ("codex", "pi")
        )

    async def propose_revision(
        self, claim: WorkerClaim, principal: Principal, revision: str
    ) -> str:
        project = pinned_workspace(claim.resolved_config)
        if (
            not self.team
            or not self.team.local_team
            or project is None
            or not any(g.permits(project) for g in self.team.repository_grants)
        ):
            raise AgentExecutionRefused()
        async with self._transaction(claim, principal, sealed=False) as (
            authority,
            current,
            _,
        ):
            if not await self._authorized(
                authority, claim
            ) or "seal_request" not in heartbeat_actions(
                current,
                self.clock.now(),
                current.grant.closed_at is not None,
                current.attempt.execution_state == "stopped",
                False,
            ):
                raise AgentExecutionRefused()
            return await pin_revision(
                authority.connection,
                claim.run_id,
                project.repo,
                project.rev,
                revision,
                self.clock.now(),
            )

    async def seal(
        self,
        claim: WorkerClaim,
        principal: Principal,
        descriptor: ClaimRequestDescriptor,
        *,
        trace_version: TraceVersion | None = None,
        supports_patches: bool = False,
    ) -> ClaimRequestDescriptor:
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
            if (
                descriptor.attempt_trace_version is not None
                or descriptor.patch_mode is not None
            ):
                raise AgentExecutionRefused()
            if (
                supports_patches
                and (self.team is None or self.team.local_team)
                and claim.execution_context.kind == "agent"
                and repository_request(claim.resolved_config) is not None
                and (
                    self.team is None
                    or claim.publishes_change
                    or await trace_allowed(
                        authority.connection, claim.namespace_id, claim.run_id
                    )
                )
            ):
                descriptor = ClaimRequestDescriptor.model_validate(
                    {
                        **descriptor.model_dump(),
                        "patch_mode": "store"
                        if self.team is None or self.team.store_patches
                        else "metadata",
                    }
                )
            if (
                trace_version == TRACE_VERSION
                and claim.execution_context.kind == "agent"
                and self._supports_trace(claim)
                and await trace_allowed(
                    authority.connection, claim.namespace_id, claim.run_id
                )
            ):
                try:
                    descriptor = ClaimRequestDescriptor.model_validate(
                        {
                            **descriptor.model_dump(),
                            "attempt_trace_version": TRACE_VERSION,
                        }
                    )
                except ValidationError:
                    pass
            limits = self.limits.snapshot.sources
            values: JsonObject = {
                "execution_request": descriptor.model_dump(mode="json")
            }
            if current.attempt.runtime == "docker" or (
                self.team is not None and self.team.local_team
            ):
                revision = claim.execution_policy.get("namespace_revision")
                if (
                    sources.values["execution_policy"] is not None
                    or type(revision) is not int
                    or not await claim_policy_current(
                        authority.connection, claim.namespace_id, revision
                    )
                ):
                    raise AgentExecutionRefused()
                values["execution_policy"] = dict(claim.execution_policy)
            prepared = prepare_claim_sources(
                values,
                {name: limits.fields[SOURCE_FIELDS.index(name)] for name in values},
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

        return descriptor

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
                or descriptor.patch_mode == "store"
                and (self.team is None or not self.team.store_patches)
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

    async def _stage_trace(
        self,
        claim: WorkerClaim,
        principal: Principal,
        descriptor: ClaimRequestDescriptor,
        trace: AttemptTrace | None,
        error: ErrorClass | None,
    ) -> tuple[TraceReceipt, TraceIndex] | None:
        if (
            trace is None
            or descriptor.attempt_trace_version != TRACE_VERSION
            or claim.execution_context.kind != "agent"
            or not self._supports_trace(claim)
        ):
            return None
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + min(TRACE_CHECK_SECONDS, self.limits.read_seconds)
        try:
            async with asyncio.timeout_at(deadline) as timer:
                checked = decode_trace(trace.payload, digest=trace.digest)
                if not checked.turns:
                    return None
                async with self.db.read_snapshot(deadline=deadline) as reader:
                    current = await heartbeat_context(
                        reader,
                        claim.attempt_id,
                        WorkerHeartbeat(
                            lease_epoch=claim.lease_epoch,
                            dispatcher_id=claim.dispatcher_id,
                        ),
                        principal,
                        self.clock.now,
                        self.limits.history,
                        self.limits.worker_bytes,
                    )
                    _check_identity(claim, current, self.team)
                    if (
                        current.run.id != claim.run_id
                        or not await trace_allowed(
                            reader, claim.namespace_id, claim.run_id
                        )
                        or not await self._permitted(
                            reader, current.run.graph_id, claim, lock=False
                        )
                    ):
                        return None
                    await verify_trace_authority(
                        reader,
                        current,
                        descriptor,
                        claim.current_grant,
                        error,
                        self.clock.now(),
                        personal=self.team is None,
                        local_team=self.team is not None and self.team.local_team,
                        image=self.team.docker_image_digest if self.team else None,
                    )
                if self.team is not None:
                    self._confirm()
                lease = current.attempt.lease_until
                if lease is None:
                    return None
                cutoff = min(lease, current.attempt.deadline or lease)
                now = loop.time()
                remaining = (cutoff - self.clock.now()).total_seconds()
                if remaining < SETTLEMENT_RESERVE_SECONDS:
                    return None
                if self.team is None:
                    timer.reschedule(
                        min(
                            started + self.limits.read_seconds,
                            now + remaining - SETTLEMENT_RESERVE_SECONDS,
                        )
                    )
                content = await self.records.stage_trace(
                    claim, descriptor, checked.payload
                )
                receipt = TraceReceipt.staged(
                    claim.namespace_id,
                    claim.run_id,
                    claim.attempt_id,
                    claim.dispatcher_id,
                    descriptor.digest,
                    content,
                    checked,
                )
                return receipt, checked.index
        except (
            DatabaseSnapshotRejected,
            SQLAlchemyError,
            RunResultUnavailable,
            OSError,
            ValueError,
            RecursionError,
        ):
            return None

    def prepare_patch(
        self,
        claim: WorkerClaim,
        descriptor: ClaimRequestDescriptor,
        patch: WorkerPatch | None,
    ) -> PreparedPatch | None:
        mode = descriptor.patch_mode
        if mode is None and patch is None:
            return None
        project = repository_request(claim.resolved_config)
        if (
            mode is None
            or patch is None
            or self.team is not None
            and not self.team.local_team
            or claim.execution_context.kind != "agent"
            or project is None
            or (claim.resolved_rev or project.rev) != patch.base_rev
            or claim.publishes_change != (patch.change is not None)
            or claim.attempt_id != patch.attempt_id
            or mode == "store"
            and self.team is not None
            and not self.team.store_patches
        ):
            raise AgentExecutionRefused()
        return PreparedPatch(patch, patch.checked_payload(mode))

    async def complete(
        self,
        claim: WorkerClaim,
        principal: Principal,
        descriptor: ClaimRequestDescriptor,
        artifacts: tuple[AgentArtifact, AgentArtifact] | None,
        source_binding_digest: str | None,
        error: ErrorClass | None,
        *,
        reason: ExecutionFailureReason | None = None,
        diagnosis: ValidationDiagnosis | None = None,
        trace: AttemptTrace | None = None,
        patch: PreparedPatch | None = None,
    ) -> None:
        if (patch is not None) != (descriptor.patch_mode is not None and error is None):
            raise AgentExecutionRefused()
        staged = await self._stage_trace(claim, principal, descriptor, trace, error)
        source = artifacts[0].draft_source if artifacts is not None else None
        pending: frozenset[str] = (
            source.branch_pending if source is not None else frozenset()
        )
        repair = None
        if self.team is not None and self.team.repair is not None:
            plan = self.team.repair
            if claim.execution_context.graph_version_id == plan.version_id:
                if self.team.local_team or self.team.recorded_supervisor is not None:
                    raise AgentExecutionRefused()
                repair = RepairReview(plan)
        for _ in range(
            len(pending) + 1 + int(staged is not None) + int(repair is not None)
        ):
            try:
                if repair is not None:
                    repair.opened = False
                await self._complete_once(
                    claim,
                    principal,
                    descriptor,
                    artifacts,
                    source_binding_digest,
                    error,
                    reason=reason,
                    diagnosis=diagnosis,
                    staged=staged,
                    patch=patch,
                    repair=repair,
                )
                if repair is not None:
                    await repair.attach()
                return
            except RepairNeeded as pending_check:
                if repair is None or repair.proposal_digest is not None:
                    raise_safe(AgentExecutionRefused())
                repair = await repair.checked(claim.run_id, pending_check)
            except _TraceOmitted:
                staged = None
            except BranchSourcesPublished as changed:
                if (
                    (self.team is not None and not self.team.local_team)
                    or source is None
                    or artifacts is None
                    or not changed.sources
                    or not changed.sources.keys() <= pending
                ):
                    raise_safe(AgentExecutionRefused())
                additions: list[BranchValue] = []
                try:
                    for name, item in changed.sources.items():
                        additions.append(
                            await self.records.stage_branch_value(
                                claim.namespace_id, name, item
                            )
                        )
                except RunResultUnavailable:
                    raise_safe(AgentExecutionRefused())
                pending = pending.difference(changed.sources)
                source = replace(
                    source,
                    branch_pending=pending,
                    branch_values=(*source.branch_values, *additions),
                )
                artifacts = (replace(artifacts[0], draft_source=source), artifacts[1])
        raise AgentExecutionRefused()

    async def _complete_once(
        self,
        claim: WorkerClaim,
        principal: Principal,
        descriptor: ClaimRequestDescriptor,
        artifacts: tuple[AgentArtifact, AgentArtifact] | None,
        source_binding_digest: str | None,
        error: ErrorClass | None,
        *,
        reason: ExecutionFailureReason | None = None,
        diagnosis: ValidationDiagnosis | None = None,
        staged: tuple[TraceReceipt, TraceIndex] | None = None,
        patch: PreparedPatch | None = None,
        repair: RepairReview | None = None,
    ) -> None:
        inputs = None
        if (
            artifacts is not None
            and artifacts[0].type_name == "StructuredOutput"
            and artifacts[0].payload is not None
        ):
            source = artifacts[0].draft_source
            inputs = BranchInputs(
                artifacts[0].payload,
                dict(claim.params),
                source.branch_values if source is not None else (),
            )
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
                diagnosis = None
                staged = None
                if reason is not ExecutionFailureReason.WORKER_SHUTDOWN:
                    reason = None
            if error is None:
                if artifacts is None or source_binding_digest is None:
                    raise AgentExecutionRefused()
                workspace = pinned_workspace(claim.resolved_config)
                if workspace is not None:
                    revision = await read_revision(
                        authority.connection,
                        claim.run_id,
                        workspace.repo,
                        workspace.rev,
                    )
                    if revision is None and commit_id(workspace.rev):
                        revision = workspace.rev
                    if revision is None or revision != (
                        claim.resolved_rev or workspace.rev
                    ):
                        raise AgentExecutionRefused()
                if claim.publishes_change and (
                    patch is None
                    or artifacts[0].change is None
                    or artifacts[0].change.validation_result.get("patch_sha256")
                    != patch.receipt.sha256
                ):
                    raise AgentExecutionRefused()
                await self.records.publish(
                    authority.connection,
                    claim,
                    artifacts,
                    source_binding_digest=source_binding_digest,
                )
            elif artifacts is not None or source_binding_digest is not None:
                raise AgentExecutionRefused()
            if staged is not None:
                try:
                    if not await trace_allowed(
                        authority.connection, claim.namespace_id, claim.run_id
                    ):
                        staged = None
                    else:
                        await verify_trace_authority(
                            authority.connection,
                            current,
                            saved,
                            claim.current_grant,
                            error,
                            self.clock.now(),
                            personal=self.team is None,
                            local_team=self.team is not None and self.team.local_team,
                            image=self.team.docker_image_digest if self.team else None,
                        )
                except SQLAlchemyError:
                    raise _TraceOmitted() from None
                except ValueError:
                    staged = None
            local_team = self.team is not None and self.team.local_team
            await finish_agent(
                authority,
                current,
                request_digest=descriptor.digest,
                source_binding_digest=source_binding_digest,
                error=error,
                reason=reason,
                diagnosis=diagnosis,
                kind=claim.execution_context.kind,
                personal_codex=self.team is None,
                local_team=local_team,
                checked_reviews=self.team is not None and self.team.checked_reviews,
                repair=repair,
                publication=self.team.publication if self.team else None,
                personal_sources=(sources, self.limits.snapshot.sources)
                if self.team is None or local_team
                else None,
                graph=(
                    GraphVersionPin(
                        current.run.graph_id,
                        current.run.graph_version_id,
                        claim.execution_context.execution_contract_digest,
                    ),
                    self.limits.snapshot.graph,
                ),
                has_change=claim.publishes_change and artifacts is not None,
                structured_name=artifacts[0].output_name
                if artifacts and (self.team is None or local_team)
                else None,
                inputs=inputs if artifacts is not None else None,
            )
            if error is None and patch is not None:
                if (
                    self.team is not None
                    and not claim.publishes_change
                    and not await trace_allowed(
                        authority.connection, claim.namespace_id, claim.run_id
                    )
                ):
                    raise AgentExecutionRefused()
                await save_patch(
                    authority.connection,
                    claim.attempt_id,
                    base_rev=patch.receipt.base_rev,
                    size_bytes=patch.receipt.size_bytes,
                    sha256=patch.receipt.sha256,
                    payload=patch.payload,
                    now=self.clock.now(),
                )
            if staged is not None:
                receipt, index = staged
                try:
                    await publish_trace(
                        authority.connection,
                        claim.attempt_id,
                        index,
                        receipt.model_dump_json(),
                        self.clock.now(),
                    )
                except (SQLAlchemyError, ValueError):
                    raise _TraceOmitted() from None

            if staged is not None or (patch is not None and error is None):

                def confirm_evidence() -> None:
                    now = self.clock.now()
                    if (
                        self.team is not None
                        and self.team.confirmed() is not True
                        or current.attempt.lease_until is None
                        or current.attempt.lease_until <= now
                        or current.attempt.deadline is not None
                        and current.attempt.deadline <= now
                    ):
                        if staged is not None:
                            raise _TraceOmitted()
                        raise AgentExecutionRefused()

                writer_transaction(authority.connection).before_commit(confirm_evidence)
            elif self.team is not None and (error is None or diagnosis is not None):
                writer_transaction(authority.connection).before_commit(self._confirm)
