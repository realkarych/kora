from datetime import datetime

from pydantic import TypeAdapter
from sqlalchemy import and_, func, select, update
from sqlalchemy.exc import SQLAlchemyError

from kora.db.graph_version_reads import acquire_graph_version
from kora.db.tables import artifact_version, attempt, attempt_dispatcher, node_instance
from kora.db.types import normalise_timestamp
from kora.engine.approval_cost import ApprovalCostUnavailable
from kora.engine.approval_cost_totals import ApprovalCostOverflow
from kora.engine.branch_selection import BranchInputs, select_branch
from kora.engine.completion import decide_attempt_completion
from kora.engine.completion_models import (
    WORKER_ERROR_CLASSES,
    AttemptCompletionFacts,
    AttemptTerminalDecision,
    CheckedDeadlineState,
    ClosureFacts,
    RecordedReportFacts,
)
from kora.engine.dependency_settlement import (
    DependencySettlementFailed,
    DependencySettlementState,
    settle_dependencies,
)
from kora.engine.expiry import observe_attempt_expiry
from kora.engine.expiry_context import (
    ExpiryContext,
    ExpiryFailed,
    ExpiryState,
    bounded_json,
)
from kora.engine.graph_execution_contract import ExecutionContractReadLimits
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_version_identity import (
    GraphVersionPin,
    read_graph_version_identity,
)
from kora.engine.heartbeat_context import HeartbeatContext
from kora.engine.heartbeat_evidence import accept_heartbeat_evidence
from kora.engine.inbox import open_review
from kora.engine.locks import LockError
from kora.engine.outcome_records import prepare_outcome_record, receipt_document
from kora.engine.readiness import version_readiness
from kora.engine.run_settlement import (
    RunSettlementFailed,
    RunSettlementState,
    settle_run,
)
from kora.ir import ErrorClass
from kora.ir.inbox import inbox_step
from kora.observability.errors import raise_safe
from kora.protocols.evidence import (
    ClosureEvidence,
    EvidenceScope,
    NormalCompletionQuiescence,
    PublicationOutcome,
    TerminationReceipt,
)
from kora.protocols.history import chain_step, record_bytes
from kora.protocols.identity import GrantBinding, Sha256
from kora.protocols.report import AttemptError, TerminalReport
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.protocols.worker_claim_wire import MAX_REQUEST_DESCRIPTOR_BYTES

_SOURCE_DIGEST = TypeAdapter(Sha256)


class AgentCompletionRefused(ValueError):
    def __init__(self) -> None:
        super().__init__("agent completion is unavailable")


def _checked_grant(current: HeartbeatContext, now: datetime) -> GrantBinding:
    saved, grant, node = current.attempt, current.grant, current.node
    history = current.history()
    binding = GrantBinding(
        dispatcher_id=grant.id,
        worker_id=grant.worker_id,
        incarnation_id=grant.incarnation_id,
        lease_epoch=grant.lease_epoch,
        execution_domain_id=grant.execution_domain_id,
        process=grant.process,
    )
    if (
        saved.status != "claimed"
        or saved.number != 1
        or saved.runtime not in ("local", "docker")
        or saved.desired_state != "run"
        or saved.cancel_cause is not None
        or saved.recovery_required
        or saved.worker_id != grant.worker_id
        or saved.lease_owner != grant.worker_id
        or saved.lease_epoch != grant.lease_epoch
        or saved.lease_until is None
        or saved.lease_until <= now
        or (saved.deadline is not None and saved.deadline <= now)
        or saved.execution_domain_id != grant.execution_domain_id
        or saved.node_instance_id != node.id
        or saved.deadline_expired_at is not None
        or current.inherited_expiry
        or node.status != "queued"
        or not node.top_level
        or node.current_attempt_id != saved.id
        or node.run_id != current.run.id
        or current.run.status != "running"
        or grant.mode != "execute"
        or grant.attempt_id != saved.id
        or history.count != 1
        or history.upper_epoch != grant.lease_epoch
        or history.digest != chain_step(history.seed(), record_bytes(binding))
        or (
            saved.verified_history_epoch,
            saved.verified_history_count,
            saved.verified_history_digest,
        )
        != (history.upper_epoch, history.count, history.digest)
    ):
        raise AgentCompletionRefused()
    return binding


def _report(
    current: HeartbeatContext,
    error: ErrorClass | None,
    kind: str,
    *,
    request_digest: str,
    personal_codex: bool,
) -> TerminalReport:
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
            runtime.scope != EvidenceScope.CONTAINER_CGROUP_V2
            or runtime.container is None
            or runtime.container.labels.request_digest != request_digest
            or (error is None and not isinstance(runtime, NormalCompletionQuiescence))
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
    return TerminalReport(
        outcome="succeeded" if error is None else "failed",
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
            valid, item.output_name == first, item.type_name == "StructuredOutput"
        ),
        func.count().filter(
            valid, item.output_name == second, item.type_name == receipt
        ),
    ).where(selection)
    if (await authority.connection.execute(statement)).one() != (2, 1, 1):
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
) -> bool:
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
    if len(readiness.nodes) == 1:
        return False
    first, *dependents = readiness.nodes
    review = (
        inbox_step(object_at(checked.values.ir, ["graph", "nodes"])) if team else None
    )
    if team and review is None:
        raise AgentCompletionRefused()
    kinds = ("human_input",) if team else ("branch", "command")
    comparison = not team and tuple(item.kind for item in readiness.nodes) == (
        "agent",
        "agent",
        "command",
    )
    if comparison:
        if agent not in readiness.nodes[-1].required_predecessors:
            raise AgentCompletionRefused()
        dependents = [readiness.nodes[-1]]
    elif (
        first.path != agent
        or first.kind != "agent"
        or any(
            node.kind not in kinds or node.required_predecessors != (agent,)
            for node in dependents
        )
    ):
        raise AgentCompletionRefused()
    node = node_instance.c
    selected = dependents[0].path if success else None
    for target in dependents:
        identity = (
            await authority.connection.execute(
                select(node.id)
                .where(
                    node.run_id == authority.run_id,
                    node.node_path == target.path,
                    node.kind == target.kind,
                    node.status == "pending",
                    node.top_level.is_(True),
                )
                .limit(2)
            )
        ).scalar_one_or_none()
        if not isinstance(identity, str):
            raise AgentCompletionRefused()
        state = await settle_dependencies(
            authority, pin, readiness, identity, target.path
        )
        if comparison:
            if state is DependencySettlementState.SETTLED:
                return False
            if state is not DependencySettlementState.UNCHANGED:
                raise AgentCompletionRefused()
            await authority.mark(authority.clock())
            return True
        if state != (
            DependencySettlementState.UNCHANGED
            if selected == target.path
            else DependencySettlementState.SETTLED
        ):
            raise AgentCompletionRefused()
        if target.kind == "branch" and success:
            if inputs is None:
                raise AgentCompletionRefused()
            selected = await select_branch(
                authority, checked, limits.projection, inputs, attempt_id, identity
            )
        if review is not None and success:
            await open_review(authority, checked, review, identity)
    if selected is not None:
        await authority.mark(authority.clock())
    return selected is not None


async def record_attempt_completion(
    authority: ExpiryContext,
    current: HeartbeatContext,
    request_digest: str,
    source_binding_digest: str | None,
    error: ErrorClass | None,
    kind: str,
    personal_codex: bool,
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
        or (error is None) != (source_binding_digest is not None)
    ):
        raise AgentCompletionRefused()
    if await observe_attempt_expiry(authority, saved.id) is not ExpiryState.ACTIVE:
        raise AgentCompletionRefused()
    request = ClaimRequestDescriptor.model_validate(
        await connection.scalar(
            select(
                bounded_json(attempt.c.execution_request, MAX_REQUEST_DESCRIPTOR_BYTES)
            ).where(attempt.c.id == saved.id)
        )
    )
    if (
        request.digest != request_digest
        or request.storage_ref.address.payload_digest != request_digest
        or request.payload_state != "present"
    ):
        raise AgentCompletionRefused()
    await _outputs(authority, current, source_binding_digest, kind)
    now = normalise_timestamp(authority.clock())
    binding = _checked_grant(current, now)
    report = _report(
        current,
        error,
        kind,
        request_digest=request_digest,
        personal_codex=personal_codex,
    )
    outcome = prepare_outcome_record(
        authority.scope.namespace_id, saved.id, binding, report, saved.desired_state
    )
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
    finishing = await connection.scalar(
        update(attempt)
        .where(
            attempt.c.id == saved.id,
            attempt.c.status == "claimed",
            attempt.c.lease_epoch == grant.lease_epoch,
            attempt.c.lease_owner == grant.worker_id,
            attempt.c.lease_until > now,
            attempt.c.execution_state == "stopped",
            attempt.c.current_dispatcher_open.is_(False),
            attempt.c.desired_state == "run",
            attempt.c.cancel_cause.is_(None),
            attempt.c.outcome.is_(None),
        )
        .values(
            status="finishing",
            outcome=receipt_document(outcome.receipt),
            outcome_payload=outcome.payload,
            outcome_payload_state=outcome.payload_state,
            updated_at=now,
        )
        .returning(attempt.c.id)
    )
    if finishing is None:
        raise AgentCompletionRefused()
    decision = decide_attempt_completion(
        AttemptCompletionFacts(
            status="finishing",
            is_current_attempt=True,
            desired_cancel=False,
            stop_requested=False,
            cancel_cause=None,
            operator_attested_closure=False,
            closure=ClosureFacts(True, True, "not_applicable"),
            report=RecordedReportFacts(report.outcome, error, True, True, False),
            outputs="complete_valid" if error is None else "invalid_or_incomplete",
            deadlines=CheckedDeadlineState(False, True),
        )
    )
    if (
        not isinstance(decision, AttemptTerminalDecision)
        or decision.status != report.outcome
    ):
        raise AgentCompletionRefused()
    code = None if decision.error_class is None else decision.error_class.value
    await connection.execute(
        update(attempt)
        .where(attempt.c.id == saved.id)
        .values(
            status=decision.status,
            error_class=code,
            lease_owner=None,
            lease_until=None,
            finished_at=now,
            updated_at=now,
        )
    )
    applied = await connection.scalar(
        update(node_instance)
        .where(
            node_instance.c.id == node.id,
            node_instance.c.run_id == authority.run_id,
            node_instance.c.kind == kind,
            node_instance.c.status == "queued",
            node_instance.c.current_attempt_id == saved.id,
        )
        .values(status=decision.status, started_at=saved.started_at, updated_at=now)
        .returning(node_instance.c.id)
    )
    if applied is None:
        raise AgentCompletionRefused()
    await authority.event(
        f"attempt.{decision.status}",
        {"number": saved.number, "worker_id": grant.worker_id, "error_class": code},
        now,
        node.id,
        saved.id,
    )
    await authority.event(
        f"node.{decision.status}",
        {"node_path": node.node_path, "reason": code},
        now,
        node.id,
        saved.id,
    )


async def finish_agent(
    authority: ExpiryContext,
    current: HeartbeatContext,
    *,
    request_digest: str,
    source_binding_digest: str | None,
    error: ErrorClass | None,
    kind: str = "agent",
    graph: tuple[GraphVersionPin, ExecutionContractReadLimits] | None = None,
    inputs: BranchInputs | None = None,
    personal_codex: bool = True,
) -> None:
    try:
        await record_attempt_completion(
            authority,
            current,
            request_digest,
            source_binding_digest,
            error,
            kind,
            personal_codex,
        )
        if (
            kind == "agent"
            and graph is not None
            and await _advance_successor(
                authority,
                current.node.node_path,
                *graph,
                error is None,
                current.attempt.id,
                inputs,
                not personal_codex,
            )
        ):
            return
        if await settle_run(authority) is not RunSettlementState.SETTLED:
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
