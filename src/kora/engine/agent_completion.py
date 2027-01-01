from datetime import datetime

from pydantic import MISSING, TypeAdapter, ValidationError
from sqlalchemy import Update, and_, func, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.claim_sources import ClaimSourceReadLimits
from kora.db.cost_reads import bounded_text
from kora.db.dependency_reads import BodyIteration, current_body
from kora.db.grant_history import GrantHistoryRejected, HistoryReadLimits
from kora.db.graph_version_reads import acquire_graph_version
from kora.db.run_event_reads import run_event_scope
from kora.db.tables import (
    artifact_lineage,
    artifact_version,
    attempt,
    attempt_dispatcher,
    node_instance,
    run,
    worker,
)
from kora.db.types import normalise_timestamp
from kora.engine.approval_cost import ApprovalCostUnavailable
from kora.engine.approval_cost_totals import ApprovalCostOverflow
from kora.engine.attempt_admission import queue_personal_retry
from kora.engine.branch_selection import (
    BranchFailure,
    BranchInputs,
    choose_targets,
    prior_branch_failure,
)
from kora.engine.checked_review import advance_review
from kora.engine.claim_context import claim_body
from kora.engine.claim_snapshot import PreparedClaimSnapshot, claim_inputs_current
from kora.engine.claim_sources import DecodedClaimSources
from kora.engine.completion import decide_attempt_completion
from kora.engine.completion_models import (
    WORKER_ERROR_CLASSES,
    AttemptCompletionFacts,
    AttemptTerminalDecision,
    CheckedDeadlineState,
    ClosureFacts,
    RecordedReportFacts,
)
from kora.engine.custom_publishers import PublicationPlan
from kora.engine.dependency_rules import DependencyOutcome
from kora.engine.dependency_settlement import (
    DependencySettlementFailed,
    DependencySettlementState,
    read_dependencies,
    settle_dependencies,
)
from kora.engine.expiry import observe_attempt_expiry
from kora.engine.expiry_context import (
    ExpiryContext,
    ExpiryFailed,
    ExpiryState,
    bounded_json,
)
from kora.engine.fan_out import cancelled_item, create_items, finish_item
from kora.engine.graph_cel_facts import checked_saved_facts
from kora.engine.graph_execution_contract import ExecutionContractReadLimits
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_version_identity import (
    GraphVersionPin,
    read_graph_version_identity,
)
from kora.engine.heartbeat_context import HeartbeatContext, closed_heartbeat_context
from kora.engine.heartbeat_evidence import (
    HeartbeatEvidenceRejected,
    accept_heartbeat_evidence,
)
from kora.engine.inbox import open_review
from kora.engine.locks import LockError
from kora.engine.outcome_records import prepare_outcome_record, receipt_document
from kora.engine.readiness import version_readiness
from kora.engine.repair_review import RepairReview
from kora.engine.retry_history import (
    authorized_retry,
    personal_retry_policy,
    retry_allowed,
)
from kora.engine.run_settlement import (
    RunSettlementFailed,
    RunSettlementState,
    settle_run,
)
from kora.engine.worker_history import HistoryAccessRejected
from kora.ir import ErrorClass
from kora.ir.checked_review import KINDS
from kora.ir.document import GraphDocument
from kora.ir.inbox import inbox_step
from kora.ir.json import JsonObject
from kora.ir.node import EventReason, ExecutionFailureReason
from kora.ir.personal_dag import (
    MAX_ATTEMPTS,
    personal_node,
    supported_dag,
)
from kora.ir.validation_diagnosis import ValidationDiagnosis
from kora.observability.errors import raise_safe
from kora.protocols.authentication import Principal
from kora.protocols.evidence import (
    ClosureEvidence,
    EvidenceScope,
    NormalCompletionQuiescence,
    PublicationOutcome,
    TerminationReceipt,
)
from kora.protocols.identity import GrantBinding, Sha256
from kora.protocols.report import AttemptError, TerminalReport
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.protocols.worker_claim_wire import MAX_REQUEST_DESCRIPTOR_BYTES

_SOURCE_DIGEST = TypeAdapter(Sha256)


class AgentCompletionRefused(ValueError):
    def __init__(self) -> None:
        super().__init__("agent completion is unavailable")


async def cancelled_completion_matches(
    reader: AsyncConnection,
    principal: Principal,
    attempt_id: str,
    namespaces: tuple[str, ...],
    *,
    worker_id: str,
    incarnation_id: str,
    execution_domain_id: str,
    lease_epoch: int,
    dispatcher_id: str,
    request_digest: str,
    personal: bool = False,
) -> bool:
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
            run.c.namespace_id.in_(namespaces),
            (run.c.status == "cancelled")
            | and_(node_instance.c.top_level.is_(False), work.cancel_cause == "cancel")
            if personal
            else run.c.status == "cancelled",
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
            work.worker_id == worker_id,
            work.execution_domain_id == execution_domain_id,
            work.lease_epoch == lease_epoch,
            grant.id == dispatcher_id,
            grant.worker_id == worker_id,
            grant.incarnation_id == incarnation_id,
            grant.lease_epoch == lease_epoch,
            grant.execution_domain_id == execution_domain_id,
            grant.closed_at.is_not(None),
            grant.evidence.is_not(None),
            work.grant_history_count == 1,
            work.verified_history_count == 1,
            work.verified_history_epoch == lease_epoch,
            work.verified_history_digest == grant.prefix_digest,
        )
    )
    raw = await reader.scalar(statement)
    if raw is None:
        return False
    saved = ClaimRequestDescriptor.model_validate(raw)
    return (
        saved.digest
        == saved.storage_ref.address.payload_digest
        == "sha256:" + request_digest
    )


def _checked_grant(
    current: HeartbeatContext,
    now: datetime,
    body: BodyIteration | None = None,
    *,
    cancelled: bool = False,
    personal: bool = False,
) -> GrantBinding:
    saved, grant, node = current.attempt, current.grant, current.node
    history = current.history()
    binding = grant.verified_execution_binding(history)
    if cancelled:
        if (
            saved.desired_state != "cancel"
            or saved.cancel_cause not in ("cancel", "timeout")
            or (
                node.status != "cancelled"
                and not (
                    node.status == "failed"
                    and saved.cancel_cause == "timeout"
                    and saved.deadline_expired_at is not None
                )
            )
            or not saved.recovery_required
        ):
            raise AgentCompletionRefused()
    elif (
        saved.desired_state != "run"
        or saved.cancel_cause is not None
        or saved.recovery_required
        or (saved.deadline is not None and saved.deadline <= now)
        or saved.deadline_expired_at is not None
        or current.inherited_expiry
        or node.status != "queued"
        or current.run.status != "running"
    ):
        raise AgentCompletionRefused()
    if (
        saved.status != "claimed"
        or not 1 <= saved.number <= (MAX_ATTEMPTS if personal else 1)
        or saved.runtime not in ("local", "docker")
        or saved.worker_id != grant.worker_id
        or saved.lease_owner != grant.worker_id
        or saved.lease_epoch != grant.lease_epoch
        or saved.lease_until is None
        or saved.lease_until <= now
        or saved.execution_domain_id != grant.execution_domain_id
        or saved.node_instance_id != node.id
        or node.top_level != (body is None)
        or node.current_attempt_id != saved.id
        or node.run_id != current.run.id
        or binding is None
        or (
            saved.verified_history_epoch,
            saved.verified_history_count,
            saved.verified_history_digest,
        )
        != (history.upper_epoch, history.count, history.digest)
    ):
        raise AgentCompletionRefused()
    return binding


def _verified_evidence(
    current: HeartbeatContext,
    error: ErrorClass | None,
    kind: str,
    *,
    request_digest: str | None,
    personal_codex: bool,
    cancelled: bool = False,
) -> ClosureEvidence:
    saved, grant = current.attempt, current.grant
    recovery = None if saved.recovery is None else saved.recovery.worker
    if (
        recovery is None
        or saved.execution_state != "stopped"
        or saved.current_dispatcher_open is not False
        or grant.closed_at is None
        or grant.evidence is None
        or (saved.runtime == "docker" and personal_codex)
        or (recovery.termination is not None and recovery.normal_completion is not None)
        or (
            error is not None
            and (type(error) is not ErrorClass or error not in WORKER_ERROR_CLASSES)
        )
    ):
        raise AgentCompletionRefused()
    runtime = recovery.normal_completion or recovery.termination
    if runtime is None:
        raise AgentCompletionRefused()
    if saved.runtime == "docker":
        if (
            request_digest is None
            or runtime.scope != EvidenceScope.CONTAINER_CGROUP_V2
            or runtime.container is None
            or runtime.container.labels.request_digest != request_digest
            or (
                cancelled
                and (not isinstance(runtime, TerminationReceipt) or error is not None)
            )
            or (
                not cancelled
                and error is None
                and (
                    not isinstance(runtime, NormalCompletionQuiescence)
                    or (runtime.container.oom_killed and saved.desired_state == "run")
                )
            )
        ):
            raise AgentCompletionRefused()
    elif cancelled:
        if (
            not isinstance(runtime, TerminationReceipt)
            or error is not None
            or runtime.scope
            not in (
                EvidenceScope.NO_RUNNER_STARTED,
                EvidenceScope.LEADER_GROUP,
                EvidenceScope.LEADER_GROUP_ENV_SWEEP,
                EvidenceScope.SUBREAPER_LEADER_GROUP_ENV_SWEEP,
            )
        ):
            raise AgentCompletionRefused()
    elif runtime.scope == EvidenceScope.NO_RUNNER_STARTED:
        if not isinstance(runtime, TerminationReceipt) or error not in (
            (ErrorClass.HARNESS_ERROR,)
            if kind == "agent"
            else (ErrorClass.COMMAND_FAILED, ErrorClass.ARTIFACT_INVALID)
        ):
            raise AgentCompletionRefused()
    elif runtime.scope not in (
        EvidenceScope.LEADER_GROUP,
        EvidenceScope.LEADER_GROUP_ENV_SWEEP,
        EvidenceScope.SUBREAPER_LEADER_GROUP_ENV_SWEEP,
    ) or (error is None and not isinstance(runtime, NormalCompletionQuiescence)):
        raise AgentCompletionRefused()
    evidence = ClosureEvidence(
        runtime=runtime,
        dispatchers=(grant.evidence,),
        publication=PublicationOutcome(
            state="not_applicable", operation_id=None, code=None, ref=None
        ),
    )
    accept_heartbeat_evidence(
        recovery,
        grant,
        evidence,
        (grant,),
        saved.grant_history_count,
        personal_codex=personal_codex,
        runtime=saved.runtime,
    )
    return evidence


def _report(
    current: HeartbeatContext,
    error: ErrorClass | None,
    kind: str,
    *,
    request_digest: str | None,
    personal_codex: bool,
    cancelled: bool = False,
) -> TerminalReport:
    evidence = _verified_evidence(
        current,
        error,
        kind,
        request_digest=request_digest,
        personal_codex=personal_codex,
        cancelled=cancelled,
    )
    return TerminalReport(
        outcome="cancelled"
        if cancelled
        else "succeeded"
        if error is None
        else "failed",
        error_class=error,
        error=None
        if error is None
        else AttemptError(code=error.value, message=None, details=None),
        lost_reason=None,
        evidence=evidence,
    )


async def _outputs(
    authority: ExpiryContext,
    current: HeartbeatContext,
    source: str | None,
    kind: str,
    structured_name: str | None = None,
    has_change: bool = False,
) -> None:
    item = artifact_version.c
    selection = item.node_instance_id == current.node.id
    if source is None:
        if await authority.connection.scalar(
            select(select(item.id).where(selection).exists())
        ):
            raise AgentCompletionRefused()
        return
    _SOURCE_DIGEST.validate_python(source)
    valid = and_(
        item.run_id == authority.run_id,
        item.attempt_id == current.attempt.id,
        item.worker_id == current.grant.worker_id,
        item.status == "published",
        item.payload_state == "present",
        item.validation_result["outcome"].as_string() == "valid",
        item.validation_result["source_binding_digest"].as_string() == source,
    )
    first, second, receipt = (
        ("summary", "session", "AgentSession")
        if kind == "agent"
        else ("report", "result", "CommandResult")
    )
    statement = select(
        func.count(),
        func.count().filter(
            valid, item.output_name == "change", item.type_name == "VcsRef"
        ),
        func.count().filter(
            valid,
            item.output_name == (structured_name or first),
            item.type_name == "StructuredOutput",
        ),
        func.count().filter(
            valid, item.output_name == second, item.type_name == receipt
        ),
    ).where(selection)
    if (await authority.connection.execute(statement)).one() != (
        2 + int(has_change),
        int(has_change),
        1,
        1,
    ):
        raise AgentCompletionRefused()


async def _advance_successor(
    authority: ExpiryContext,
    agent: str,
    pin: GraphVersionPin,
    limits: ExecutionContractReadLimits,
    success: bool,
    attempt_id: str,
    inputs: BranchInputs | None,
    team: bool,
    checked_reviews: bool,
    local_team: bool,
    repair: RepairReview | None,
    publication: PublicationPlan | None,
) -> bool | BranchFailure:
    scope = authority.scope
    stored = await acquire_graph_version(
        authority.connection,
        scope.namespace_id,
        scope.graph_id,
        scope.version_id,
        max_encoded_bytes=limits.identity.max_encoded_bytes,
    )
    if stored is None:
        raise AgentCompletionRefused()
    checked = read_graph_version_identity(stored, pin, limits=limits.identity)
    readiness = version_readiness(
        scope, pin, checked.canonical_ir, limits.identity.max_encoded_bytes
    )
    nodes = {item.path: item for item in readiness.nodes}
    subgraphs = tuple(item.path for item in readiness.nodes if item.kind == "subgraph")
    if subgraphs:
        if team and not local_team:
            raise AgentCompletionRefused()
        step = nodes.get(agent)
        if step is None or (step.batch is None and step.mapped is None):
            await authority.mark(authority.clock())
            return True
    if len(nodes) == 1:
        return False
    if agent not in nodes or nodes[agent].kind not in ("agent", "command"):
        raise AgentCompletionRefused()
    review = (
        inbox_step(object_at(checked.values.ir, ["graph", "nodes"])) if team else None
    )
    if team and not local_team and len(readiness.nodes) == len(KINDS):
        if not checked_reviews or agent != "classify":
            raise AgentCompletionRefused()
        return await advance_review(
            authority,
            checked,
            readiness,
            limits.projection,
            attempt_id,
            success,
            inputs,
        )
    if (
        team
        and (not local_team or review is not None)
        and (review is None or readiness.nodes[0].path != agent or len(nodes) != 2)
    ):
        raise AgentCompletionRefused()
    node = node_instance.c
    current = node.subgraph_attempt == 1
    if subgraphs:
        current |= (
            node.node_path.in_(subgraphs)
            & (node.kind == "subgraph")
            & node.subgraph_attempt.between(2, MAX_ATTEMPTS)
        )
    rows = (
        await authority.connection.execute(
            select(
                node.id,
                bounded_text(authority.connection, node.node_path, 64),
                bounded_text(authority.connection, node.status, 32),
            )
            .where(
                node.run_id == authority.run_id,
                node.top_level.is_(True),
                current,
            )
            .limit(len(nodes) + 1)
        )
    ).all()
    state = {row.node_path: row for row in rows}
    if len(rows) != len(nodes) or state.keys() != nodes.keys():
        raise AgentCompletionRefused()
    source = nodes[agent]
    if source.batch is not None and success:
        if inputs is None:
            raise AgentCompletionRefused()
        await create_items(
            authority,
            state[str(source.batch["wrapper"])].id,
            source.batch,
            inputs.summary,
        )
    closed: set[str] = set()
    if source.mapped is not None:
        batch = nodes[f"{source.mapped}__batch"].batch
        if batch is None:
            raise AgentCompletionRefused()
        closed = await finish_item(
            authority,
            agent,
            attempt_id,
            success,
            nodes[source.mapped].collect_skips,
            defer_state=batch.get("commit_on") == "run_success",
        )
    if subgraphs:
        await authority.mark(authority.clock())
        return True
    pending = False
    failure = None
    facts = None
    for target in readiness.nodes:
        if target.path in closed:
            continue
        row = state[target.path]
        if row.status != "pending":
            pending |= row.status in ("ready", "queued", "running", "waiting")
            continue
        decision = await read_dependencies(
            authority.connection,
            authority.run_id,
            target,
            tuple(nodes[key] for key in target.predecessors),
        )
        if decision.outcome is DependencyOutcome.REFUSED:
            raise AgentCompletionRefused()
        if decision.outcome is DependencyOutcome.WAITING:
            pending = True
            continue
        if decision.outcome is not DependencyOutcome.SATISFIED:
            settled = await settle_dependencies(
                authority, pin, readiness, row.id, target.path
            )
            if settled is not DependencySettlementState.SETTLED:
                raise AgentCompletionRefused()
            continue
        if target.kind == "branch":
            if inputs is None or (team and not local_team):
                raise AgentCompletionRefused()
            if facts is None:
                facts = checked_saved_facts(
                    checked.canonical_ir,
                    checked.values.execution_contract,
                    limits.projection.cel,
                )
            selection = await choose_targets(
                authority,
                facts[1],
                facts[2],
                limits.projection,
                inputs,
                attempt_id,
                target.path,
                row.id,
            )
            if isinstance(selection, BranchFailure) and failure is None:
                failure = selection
        elif target.kind == "human_input":
            if review is None or not success:
                raise AgentCompletionRefused()
            if repair is not None:
                return await repair.open(authority, review, row.id, attempt_id, inputs)
            if (
                publication is not None
                and publication.grant.graph_version_id == scope.version_id
            ):
                review = publication.review_step(review)
            await open_review(authority, checked, review, row.id)
            pending = True
        else:
            pending = True
    if pending:
        await authority.mark(authority.clock())
        return True
    if success and failure is None:
        for target in readiness.nodes:
            row = state[target.path]
            if target.kind == "branch" and row.status == "failed":
                failure = await prior_branch_failure(authority, row.id, target.path)
                break
    return failure or False


async def advance_interrupted_failure(
    context: ExpiryContext,
    current: HeartbeatContext,
    pin: GraphVersionPin,
    limits: ExecutionContractReadLimits,
) -> None:
    if current.node.top_level:
        await _advance_successor(
            context,
            current.node.node_path,
            pin,
            limits,
            False,
            current.attempt.id,
            None,
            False,
            False,
            False,
            None,
            None,
        )


async def _request_digest(
    authority: ExpiryContext, current: HeartbeatContext, cancelled: bool
) -> str | None:
    connection, saved = authority.connection, current.attempt
    recovery = None if saved.recovery is None else saved.recovery.worker
    if (
        recovery is not None
        and recovery.termination is not None
        and recovery.termination.scope == EvidenceScope.NO_RUNNER_STARTED
        and (
            recovery.last_observation is not None
            or not await connection.scalar(
                select(attempt.c.id).where(
                    attempt.c.id == saved.id, attempt.c.handle.is_(None)
                )
            )
        )
    ):
        raise AgentCompletionRefused()
    if cancelled and not current.sealed:
        if (
            recovery is None
            or recovery.termination is None
            or recovery.termination.scope != EvidenceScope.NO_RUNNER_STARTED
            or not await connection.scalar(
                select(attempt.c.id).where(
                    attempt.c.id == saved.id,
                    attempt.c.execution_request.is_(None),
                    attempt.c.resolved_config_digest.is_(None),
                )
            )
        ):
            raise AgentCompletionRefused()
        return None
    return await sealed_request_digest(authority.connection, saved.id)


async def sealed_descriptor(
    connection: AsyncConnection, attempt_id: str
) -> ClaimRequestDescriptor:
    request = ClaimRequestDescriptor.model_validate(
        await connection.scalar(
            select(
                bounded_json(attempt.c.execution_request, MAX_REQUEST_DESCRIPTOR_BYTES)
            ).where(attempt.c.id == attempt_id)
        )
    )
    if (
        request.storage_ref.address.payload_digest != request.digest
        or request.payload_state != "present"
    ):
        raise AgentCompletionRefused()
    return request


async def sealed_request_digest(connection: AsyncConnection, attempt_id: str) -> str:
    return (await sealed_descriptor(connection, attempt_id)).digest


async def verify_trace_authority(
    connection: AsyncConnection,
    current: HeartbeatContext,
    descriptor: ClaimRequestDescriptor,
    grant: GrantBinding,
    error: ErrorClass | None,
    now: datetime,
    *,
    personal: bool,
    image: str | None,
    local_team: bool = False,
) -> None:
    body = (
        None if current.node.top_level else await claim_body(connection, current.node)
    )
    if (
        current.sealed is not True
        or _checked_grant(current, now, body, personal=personal or local_team) != grant
        or descriptor.retention_class != "combined"
        or descriptor != await sealed_descriptor(connection, current.attempt.id)
        or current.grant.evidence is None
        or current.grant.evidence.provenance != "registry_acknowledgement"
    ):
        raise AgentCompletionRefused()
    proof = _verified_evidence(
        current,
        error,
        "agent",
        request_digest=descriptor.digest,
        personal_codex=personal,
    ).runtime
    if proof is None or proof.scope == EvidenceScope.NO_RUNNER_STARTED:
        raise AgentCompletionRefused()
    if current.attempt.runtime == "docker" and (
        proof.container is None
        or proof.container.image_digest != image
        or proof.container.oom_killed
        or not isinstance(proof, NormalCompletionQuiescence)
    ):
        raise AgentCompletionRefused()


async def _closed_attempt(
    authority: ExpiryContext, current: HeartbeatContext, now: datetime, cancelled: bool
) -> Update:
    connection, saved, grant = authority.connection, current.attempt, current.grant
    dispatcher = attempt_dispatcher.c
    dispatchers = (
        await connection.execute(
            select(dispatcher.id, dispatcher.closed_at)
            .where(dispatcher.attempt_id == saved.id)
            .limit(2)
        )
    ).all()
    if dispatchers != [(grant.id, grant.closed_at)]:
        raise AgentCompletionRefused()
    return update(attempt).where(
        attempt.c.id == saved.id,
        attempt.c.status == "claimed",
        attempt.c.lease_epoch == grant.lease_epoch,
        attempt.c.lease_owner == grant.worker_id,
        attempt.c.lease_until > now,
        attempt.c.execution_state == "stopped",
        attempt.c.current_dispatcher_open.is_(False),
        attempt.c.desired_state == saved.desired_state,
        attempt.c.cancel_cause == saved.cancel_cause,
        attempt.c.recovery_required.is_(cancelled),
        attempt.c.outcome.is_(None),
    )


async def record_attempt_completion(
    authority: ExpiryContext,
    current: HeartbeatContext,
    request_digest: str | None,
    source_binding_digest: str | None,
    error: ErrorClass | None,
    kind: str,
    personal_codex: bool,
    *,
    subgraph_claim: PreparedClaimSnapshot | None = None,
    personal_body: BodyIteration | None = None,
    local_team: bool = False,
    retrying: bool = False,
    structured_name: str | None = None,
    has_change: bool = False,
    reason: ExecutionFailureReason | None = None,
    diagnosis: ValidationDiagnosis | None = None,
) -> None:
    connection = authority.connection
    saved, node, grant = current.attempt, current.node, current.grant
    authority.locks.require_connection(connection)
    authority.require_capacity(saved.runtime)
    cancelled = subgraph_claim is not None and saved.desired_state == "cancel"
    if (
        current.run.id != authority.run_id
        or current.run.namespace_id != authority.scope.namespace_id
        or current.run.graph_id != authority.scope.graph_id
        or current.run.graph_version_id != authority.scope.version_id
        or (error is None and not cancelled) != (source_binding_digest is not None)
    ):
        raise AgentCompletionRefused()
    if (
        not cancelled
        and await observe_attempt_expiry(authority, saved.id) is not ExpiryState.ACTIVE
    ):
        raise AgentCompletionRefused()
    if await _request_digest(authority, current, cancelled) != request_digest:
        raise AgentCompletionRefused()
    await _outputs(
        authority, current, source_binding_digest, kind, structured_name, has_change
    )
    now = normalise_timestamp(authority.clock())
    body = personal_body
    if body is not None and (
        not (personal_codex or local_team)
        or subgraph_claim is not None
        or not body.owns(node.node_path)
        or not await connection.scalar(select(current_body(authority.run_id, body)))
    ):
        raise AgentCompletionRefused()
    if subgraph_claim is not None:
        owner = subgraph_claim.sources.binding
        body = owner.body
        if (
            not subgraph_claim.has_subgraph
            or subgraph_claim.team is not None
            or personal_codex
            or owner.node_id != node.id
            or owner.attempt_id != saved.id
            or owner.node_path != node.node_path
            or owner.run.run_id != authority.run_id
            or not await claim_inputs_current(
                connection, subgraph_claim, cleanup=cancelled, number=saved.number
            )
        ):
            raise AgentCompletionRefused()
        if (
            body is not None
            and error is None
            and not cancelled
            and subgraph_claim.consumed
        ):
            invariant = {
                entry.version_id
                for entry in subgraph_claim.material.published_inputs
                if entry.invariant and body.number > 1
            }
            outputs = await connection.scalars(
                select(artifact_version.c.id).where(
                    artifact_version.c.attempt_id == saved.id,
                    artifact_version.c.node_instance_id == node.id,
                )
            )
            await connection.execute(
                insert(artifact_lineage),
                [
                    dict(
                        artifact_version_id=version,
                        input_name=key,
                        consumed_artifact_version_id=source,
                        relation="reused_invariant"
                        if source in invariant
                        else "consumed",
                        created_at=now,
                        updated_at=now,
                    )
                    for version in outputs
                    for key, source in subgraph_claim.consumed
                ],
            )
        now = normalise_timestamp(authority.clock())
    binding = _checked_grant(
        current, now, body, cancelled=cancelled, personal=personal_codex or local_team
    )
    report = _report(
        current,
        error,
        kind,
        request_digest=request_digest,
        personal_codex=personal_codex,
        cancelled=cancelled,
    )
    outcome = prepare_outcome_record(
        authority.scope.namespace_id, saved.id, binding, report, saved.desired_state
    )
    closure = await _closed_attempt(authority, current, now, cancelled)
    finishing = await connection.scalar(
        closure.values(
            status="finishing",
            outcome=receipt_document(outcome.receipt),
            outcome_payload=outcome.payload,
            outcome_payload_state=outcome.payload_state,
            updated_at=now,
        ).returning(attempt.c.id)
    )
    if finishing is None:
        raise AgentCompletionRefused()
    own_timeout = (
        cancelled and node.status == "failed" and saved.deadline_expired_at is not None
    )
    decision = decide_attempt_completion(
        AttemptCompletionFacts(
            status="finishing",
            is_current_attempt=True,
            desired_cancel=cancelled,
            stop_requested=cancelled,
            cancel_cause=("timeout" if saved.cancel_cause == "timeout" else "cancel")
            if cancelled
            else None,
            operator_attested_closure=False,
            closure=ClosureFacts(True, True, "not_applicable"),
            report=RecordedReportFacts(report.outcome, error, True, True, False),
            outputs="complete_valid" if error is None else "invalid_or_incomplete",
            deadlines=CheckedDeadlineState(own_timeout, own_timeout or not cancelled),
        )
    )
    if not isinstance(decision, AttemptTerminalDecision) or decision.status != (
        "failed" if own_timeout else report.outcome
    ):
        raise AgentCompletionRefused()
    if diagnosis is not None and (
        cancelled
        or decision.status != "failed"
        or decision.error_class
        not in (ErrorClass.ARTIFACT_INVALID, ErrorClass.HARNESS_ERROR)
    ):
        raise AgentCompletionRefused()
    code = None if decision.error_class is None else decision.error_class.value
    terminal = (
        update(attempt)
        .where(attempt.c.id == saved.id)
        .values(
            status=decision.status,
            recovery_required=False,
            error_class=code,
            lease_owner=None,
            lease_until=None,
            finished_at=now,
            updated_at=now,
        )
    )
    if diagnosis is not None and await run_event_scope(
        connection, current.run.namespace_id, current.run.id
    ):
        terminal = terminal.values(
            error={"validation": diagnosis.model_dump(mode="json")}
        )
    await connection.execute(terminal)
    applied = await connection.scalar(
        update(node_instance)
        .where(
            node_instance.c.id == node.id,
            node_instance.c.run_id == authority.run_id,
            node_instance.c.kind == kind,
            node_instance.c.status == node.status,
            node_instance.c.current_attempt_id == saved.id,
        )
        .values(status=decision.status, started_at=saved.started_at, updated_at=now)
        .returning(node_instance.c.id)
    )
    if applied is None:
        raise AgentCompletionRefused()
    payload: JsonObject = {
        "number": saved.number,
        "worker_id": grant.worker_id,
        "error_class": code,
    }
    if reason is not None:
        if type(reason) is not ExecutionFailureReason or decision.status != "failed":
            raise AgentCompletionRefused()
        payload["reason"] = reason.value
    await authority.event(
        f"attempt.{decision.status}",
        payload,
        now,
        node.id,
        saved.id,
    )
    if cancelled or retrying:
        await authority.mark(now)
        return
    await authority.event(
        f"node.{decision.status}",
        {"node_path": node.node_path, "reason": reason.value if reason else code},
        now,
        node.id,
        saved.id,
    )


async def close_stopped_attempt(
    context: ExpiryContext,
    attempt_id: str,
    history: HistoryReadLimits,
    worker_bytes: int,
    *,
    personal_codex: bool,
    local_team: bool = False,
    rejected_body: BodyIteration | None = None,
) -> None:
    try:
        current = await closed_heartbeat_context(
            context, attempt_id, history, worker_bytes
        )
    except (GrantHistoryRejected, HistoryAccessRejected, ValidationError):
        return
    if current is not None:
        await close_cancelled_attempt(
            context,
            current,
            personal_codex=personal_codex,
            local_team=local_team,
            rejected_body=rejected_body,
        )


async def close_cancelled_attempt(
    authority: ExpiryContext,
    current: HeartbeatContext,
    *,
    personal_codex: bool,
    local_team: bool = False,
    rejected_body: BodyIteration | None = None,
) -> None:
    connection = authority.connection
    saved, node, grant = current.attempt, current.node, current.grant
    authority.locks.require_connection(connection)
    authority.require_capacity(saved.runtime)
    if (
        current.run.id != authority.run_id
        or current.run.namespace_id != authority.scope.namespace_id
        or current.run.graph_id != authority.scope.graph_id
        or current.run.graph_version_id != authority.scope.version_id
        or (
            current.run.status != ("running" if rejected_body else "cancelled")
            and not (
                personal_codex
                and rejected_body is None
                and current.run.status in ("failed", "running")
                and saved.cancel_cause == "cancel"
                and await cancelled_item(authority, saved.id)
            )
        )
        or (
            rejected_body is not None
            and (node.top_level or saved.cancel_cause != "cancel")
        )
        or saved.cancel_cause not in ("cancel", "timeout")
        or (not node.top_level and not (personal_codex or local_team))
        or saved.recovery is None
        or saved.recovery.worker is None
    ):
        return
    recovery = saved.recovery.worker
    runtime = recovery.normal_completion or recovery.termination
    if runtime is None or grant.closed_at is None or saved.grant_history_count != 1:
        return
    kind = await connection.scalar(
        select(node_instance.c.kind).where(node_instance.c.id == node.id)
    )
    if kind not in ("agent", "command"):
        return
    try:
        digest = await _request_digest(authority, current, True)
        body = None
        if not node.top_level:
            body = await claim_body(connection, node)
            if body is None or (rejected_body is not None and body != rejected_body):
                return
        _checked_grant(
            current,
            authority.clock(),
            body,
            cancelled=True,
            personal=personal_codex or local_team,
        )
        _verified_evidence(
            current,
            None,
            kind,
            request_digest=digest,
            personal_codex=personal_codex,
            cancelled=isinstance(runtime, TerminationReceipt),
        )
        await _outputs(authority, current, None, kind)
        now = normalise_timestamp(authority.clock())
        closure = await _closed_attempt(authority, current, now, True)
    except (AgentCompletionRefused, HeartbeatEvidenceRejected, ValidationError):
        return
    closed = await connection.scalar(
        closure.values(
            status="cancelled",
            recovery_required=False,
            lease_owner=None,
            lease_until=None,
            finished_at=now,
            updated_at=now,
        ).returning(attempt.c.id)
    )
    if closed is not None:
        await authority.event(
            "attempt.cancelled",
            {"number": saved.number, "worker_id": grant.worker_id, "error_class": None},
            now,
            node.id,
            saved.id,
        )
        await authority.mark(now)


async def _personal_retry(
    authority: ExpiryContext,
    current: HeartbeatContext,
    graph: tuple[GraphVersionPin, ExecutionContractReadLimits],
    error: ErrorClass | None,
    *,
    personal_codex: bool,
) -> bool:
    pin, limits = graph
    stored = await acquire_graph_version(
        authority.connection,
        authority.scope.namespace_id,
        pin.graph_id,
        pin.version_id,
        max_encoded_bytes=limits.identity.max_encoded_bytes,
    )
    if stored is None:
        raise AgentCompletionRefused()
    version = read_graph_version_identity(stored, pin, limits=limits.identity)
    document = GraphDocument.model_validate(version.values.ir)
    root = document.graph
    node = personal_node(root, current.node.node_path)
    if node is None:
        raise AgentCompletionRefused()
    number = current.attempt.number
    retry = node.retry
    policy = personal_retry_policy(retry)
    if retry is not MISSING and (
        not supported_dag(root) or retry.max_attempts is MISSING
    ):
        raise AgentCompletionRefused()
    if number > policy.max_attempts:
        if not personal_codex or number > MAX_ATTEMPTS:
            raise AgentCompletionRefused()
        if not await authority.connection.scalar(
            select(attempt.c.id).where(
                attempt.c.node_instance_id == current.node.id,
                attempt.c.number == number - 1,
                attempt.c.error_class == ErrorClass.INFRASTRUCTURE.value,
                authorized_retry(authority.scope.namespace_id, current.node.id),
            )
        ):
            raise AgentCompletionRefused()
        return False
    return error is not None and retry_allowed(policy, number, error)


async def finish_agent(
    authority: ExpiryContext,
    current: HeartbeatContext,
    *,
    request_digest: str,
    source_binding_digest: str | None,
    error: ErrorClass | None,
    reason: ExecutionFailureReason | None = None,
    diagnosis: ValidationDiagnosis | None = None,
    kind: str = "agent",
    graph: tuple[GraphVersionPin, ExecutionContractReadLimits] | None = None,
    inputs: BranchInputs | None = None,
    structured_name: str | None = None,
    has_change: bool = False,
    personal_codex: bool = True,
    local_team: bool = False,
    checked_reviews: bool = False,
    repair: RepairReview | None = None,
    publication: PublicationPlan | None = None,
    personal_sources: tuple[DecodedClaimSources, ClaimSourceReadLimits] | None = None,
) -> None:
    try:
        body = (
            personal_sources[0].binding.body if personal_sources is not None else None
        )
        retrying = False
        if (
            (personal_codex or local_team)
            and graph
            and personal_sources
            and (error is not None or current.attempt.number > 1)
        ):
            retrying = (
                await _personal_retry(
                    authority,
                    current,
                    graph,
                    error,
                    personal_codex=personal_codex and not local_team,
                )
                and reason is not ExecutionFailureReason.WORKER_SHUTDOWN
            )
        await record_attempt_completion(
            authority,
            current,
            request_digest,
            source_binding_digest,
            error,
            kind,
            personal_codex,
            reason=reason,
            diagnosis=diagnosis,
            structured_name=structured_name,
            has_change=has_change,
            personal_body=body,
            local_team=local_team,
            retrying=retrying,
        )
        if retrying and personal_sources:
            await queue_personal_retry(
                authority,
                *personal_sources,
                current.attempt.number + 1,
                current.attempt.runtime,
                normalise_timestamp(authority.clock()),
            )
            return
        if body is not None:
            await authority.mark(authority.clock())
            return
        failure: EventReason | None = reason
        if (kind == "agent" or personal_codex or local_team) and graph is not None:
            successor = await _advance_successor(
                authority,
                current.node.node_path,
                *graph,
                error is None,
                current.attempt.id,
                inputs,
                not personal_codex,
                checked_reviews,
                local_team,
                repair,
                publication,
            )
            if isinstance(successor, BranchFailure):
                failure = successor.reason
            elif successor:
                return
        if (
            await settle_run(authority, reason=failure)
            is not RunSettlementState.SETTLED
        ):
            raise AgentCompletionRefused()
    except (
        ValueError,
        SQLAlchemyError,
        LockError,
        ExpiryFailed,
        ApprovalCostOverflow,
        ApprovalCostUnavailable,
        RunSettlementFailed,
        DependencySettlementFailed,
    ):
        raise_safe(AgentCompletionRefused())
