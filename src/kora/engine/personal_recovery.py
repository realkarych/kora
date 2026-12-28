from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.grant_history import GrantHistoryRejected, HistoryReadLimits
from kora.db.tables import artifact_version, attempt, attempt_dispatcher
from kora.db.types import normalise_timestamp
from kora.db.worker_heartbeats import HEARTBEAT_VALUE_BYTES, reserve_heartbeat_row
from kora.engine.agent_completion import AgentCompletionRefused, sealed_request_digest
from kora.engine.claim_context import claim_body
from kora.engine.expiry_context import ExpiryContext
from kora.engine.heartbeat_context import (
    HeartbeatContext,
    interrupted_heartbeat_context,
)
from kora.engine.heartbeat_evidence import WorkerRecovery
from kora.engine.worker_history import HistoryAccessRejected
from kora.ir.json import parse_json_object
from kora.protocols.evidence import (
    DispatcherClosure,
    DispatcherQuiescence,
    EvidenceScope,
    TerminationReceipt,
)
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import GrantBinding

ObserveExit = Callable[
    [GrantHistorySnapshot, GrantBinding, bool], Awaitable[EvidenceScope | None]
]


@dataclass(frozen=True, slots=True)
class Interruption:
    history: GrantHistorySnapshot
    grant: GrantBinding
    last_heartbeat: datetime | None
    request: str | None


@dataclass(frozen=True, slots=True)
class PersonalExit:
    subject: Interruption
    scope: EvidenceScope


async def interrupted_attempt(
    connection: AsyncConnection,
    run_id: str,
    namespace: str,
    history: HistoryReadLimits,
    worker_bytes: int,
) -> tuple[HeartbeatContext, Interruption] | None:
    try:
        current = await interrupted_heartbeat_context(
            connection, run_id, namespace, history, worker_bytes
        )
        if current is None:
            return None
        saved, node, grant = current.attempt, current.node, current.grant
        snapshot = current.history()
        binding = grant.verified_execution_binding(snapshot)
        if (
            binding is None
            or binding.process is None
            or saved.recovery is None
            or saved.recovery.worker is not None
            or grant.closed_at is not None
            or grant.evidence is not None
            or (not node.top_level and await claim_body(connection, node) is None)
            or await connection.scalar(
                select(artifact_version.c.id)
                .where(artifact_version.c.node_instance_id == node.id)
                .limit(1)
            )
            is not None
        ):
            return None
        request = (
            await sealed_request_digest(connection, saved.id)
            if current.sealed
            else None
        )
        return current, Interruption(
            snapshot, binding, saved.last_heartbeat_at, request
        )
    except (
        AgentCompletionRefused,
        GrantHistoryRejected,
        HistoryAccessRejected,
        ValidationError,
    ):
        return None


async def observe_interruption(
    subject: Interruption, observe: ObserveExit
) -> PersonalExit | None:
    possible = subject.request is not None and subject.last_heartbeat is not None
    scope = await observe(subject.history, subject.grant, possible)
    if scope is EvidenceScope.NO_RUNNER_STARTED or (
        possible and scope is EvidenceScope.LEADER_GROUP
    ):
        return PersonalExit(subject, scope)
    return None


async def close_interrupted_attempt(
    context: ExpiryContext,
    history: HistoryReadLimits,
    worker_bytes: int,
    proof: PersonalExit,
    *,
    resolve: bool = False,
) -> HeartbeatContext | None:
    connection = context.connection
    context.require_capacity("local")
    result = await interrupted_attempt(
        connection, context.run_id, context.scope.namespace_id, history, worker_bytes
    )
    if result is None:
        return
    current, subject = result
    saved, node, grant = current.attempt, current.node, current.grant
    if (
        subject != proof.subject
        or current.run.status != ("running" if resolve else "cancelled")
        or current.run.graph_id != context.scope.graph_id
        or current.run.graph_version_id != context.scope.version_id
        or node.status not in (("running", "queued") if resolve else ("cancelled",))
        or saved.desired_state != ("run" if resolve else "cancel")
        or saved.cancel_cause != (None if resolve else "cancel")
        or (
            resolve
            and (current.inherited_expiry or saved.deadline_expired_at is not None)
        )
        or saved.recovery is None
        or saved.recovery_version + 2 >= 2**63
    ):
        return
    try:
        await reserve_heartbeat_row(
            connection,
            attempt,
            saved.id,
            history.attempt_row,
            (
                "status",
                "error_class",
                "verified_history_epoch",
                "verified_history_count",
                "verified_history_digest",
                "execution_state",
                "recovery_required",
                "recovery_version",
                "recovery",
                "current_dispatcher_open",
                "finished_at",
                "updated_at",
            ),
            2 * HEARTBEAT_VALUE_BYTES + 11 * 128,
        )
        await reserve_heartbeat_row(
            connection,
            attempt_dispatcher,
            grant.id,
            history.dispatcher_row,
            ("evidence", "closed_at", "updated_at"),
            2 * HEARTBEAT_VALUE_BYTES + 128,
        )
    except GrantHistoryRejected:
        return
    now = normalise_timestamp(context.clock())
    reference = f"dispatcher:{grant.id}"
    closure = DispatcherClosure(
        quiescence=DispatcherQuiescence(
            attempt_id=saved.id,
            execution_domain_id=grant.execution_domain_id,
            dispatcher_id=grant.id,
            worker_incarnation_id=grant.incarnation_id,
            lease_generation=grant.lease_epoch,
            closed_at=now,
            evidence_ref=reference,
        ),
        provenance="runtime_observed_process_exit",
        process=subject.grant.process,
    )
    receipt = TerminationReceipt(
        kind="termination",
        attempt_id=saved.id,
        execution_domain_id=grant.execution_domain_id,
        retirement_id=context.identifiers.new(),
        stopped_at=now,
        evidence_ref=reference,
        scope=proof.scope,
    )
    recovery = type(saved.recovery).model_validate(
        {
            **saved.recovery.model_dump(mode="python"),
            "worker": WorkerRecovery(termination=receipt),
        }
    )
    await connection.execute(
        update(attempt_dispatcher)
        .where(attempt_dispatcher.c.id == grant.id)
        .values(closed_at=now, evidence=closure.model_dump(mode="json"), updated_at=now)
    )
    await connection.execute(
        update(attempt)
        .where(attempt.c.id == saved.id)
        .values(
            status="failed" if resolve else "cancelled",
            error_class="infrastructure" if resolve else None,
            verified_history_epoch=saved.grant_history_epoch if resolve else None,
            verified_history_count=saved.grant_history_count if resolve else None,
            verified_history_digest=saved.grant_history_digest if resolve else None,
            execution_state="stopped",
            recovery_required=False,
            recovery_version=saved.recovery_version + 2,
            recovery=recovery.model_dump(mode="json"),
            current_dispatcher_open=False,
            finished_at=now,
            updated_at=now,
        )
    )
    for index, (kind, item) in enumerate(
        (("attempt.retired", receipt), ("attempt.dispatcher_closed", closure)), 1
    ):
        await context.event(
            kind,
            {
                "version": saved.recovery_version + index,
                "domain": grant.execution_domain_id,
                "reason": "lease_expired" if resolve else "cancel",
                "actor": {"kind": "system", "component": "scheduler"},
                "evidence": parse_json_object(item.model_dump(mode="json")),
            },
            now,
            node.id,
            saved.id,
        )
    await context.event(
        "attempt.failed" if resolve else "attempt.cancelled",
        {
            "number": saved.number,
            "worker_id": grant.worker_id,
            "error_class": "infrastructure" if resolve else None,
        },
        now,
        node.id,
        saved.id,
    )
    await context.mark(now)
    return current
