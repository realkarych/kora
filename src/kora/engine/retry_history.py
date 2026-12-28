from datetime import datetime

from pydantic import MISSING
from sqlalchemy import Exists, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.claim_source_values import decode_claim_source
from kora.db.cost_reads import bounded_text
from kora.db.tables import attempt, attempt_dispatcher, event
from kora.db.worker_heartbeats import HEARTBEAT_VALUE_BYTES
from kora.engine.heartbeat_evidence import (
    HeartbeatGrant,
    HeartbeatRecovery,
    WorkerRecovery,
    accept_heartbeat_evidence,
)
from kora.engine.retry import decide_node_retry_eligibility
from kora.engine.retry_models import (
    NodeRetryFacts,
    NodeRetryPolicyAllows,
    NodeRetryPolicyFacts,
    NoPredicate,
)
from kora.ir.config import Retry
from kora.ir.json import JsonValue
from kora.ir.node import ErrorClass
from kora.ir.personal_dag import DEFAULT_RETRY, MAX_ATTEMPTS
from kora.protocols.evidence import ClosureEvidence, DispatcherClosure, EvidenceScope
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import ProcessIdentity
from kora.protocols.worker_claim_system import PROCESS_BYTES


def personal_retry_policy(retry: Retry | MISSING) -> NodeRetryPolicyFacts:
    if retry is MISSING or retry.max_attempts is MISSING:
        return NodeRetryPolicyFacts(1, frozenset(), frozenset(), False)
    return NodeRetryPolicyFacts(
        retry.max_attempts,
        frozenset(DEFAULT_RETRY if retry.retry_on is MISSING else retry.retry_on),
        frozenset(),
        False,
    )


def retry_allowed(policy: NodeRetryPolicyFacts, number: int, error: ErrorClass) -> bool:
    return isinstance(
        decide_node_retry_eligibility(
            NodeRetryFacts(error, policy, number, NoPredicate())
        ),
        NodeRetryPolicyAllows,
    )


def _verified_dispatcher(row: RowMapping, namespace_id: str, *, personal: bool) -> bool:
    process, receipt, closed_at = row["process"], row["evidence"], row["closed_at"]
    if (
        not isinstance(process, str)
        or not isinstance(receipt, str)
        or not isinstance(closed_at, str)
    ):
        return False
    closure = DispatcherClosure.model_validate(
        decode_claim_source(receipt.encode(), "UTF-8")
    )
    grant = HeartbeatGrant(
        id=row["id"],
        attempt_id=row["attempt_id"],
        execution_domain_id=row["execution_domain_id"],
        worker_id=row["worker_id"],
        incarnation_id=row["incarnation_id"],
        lease_epoch=row["lease_epoch"],
        mode="execute",
        process=ProcessIdentity.model_validate(
            decode_claim_source(process.encode(), "UTF-8")
        ),
        closed_at=datetime.fromisoformat(closed_at),
        evidence=closure,
        prefix_count=1,
        prefix_digest=row["prefix_digest"],
    )
    history = GrantHistorySnapshot(
        version=1,
        namespace_id=namespace_id,
        attempt_id=grant.attempt_id,
        execution_domain_id=grant.execution_domain_id,
        upper_epoch=grant.lease_epoch,
        count=grant.prefix_count,
        digest=grant.prefix_digest,
    )
    if grant.verified_execution_binding(history) is None:
        return False
    if personal and row["manual"]:
        recovery = (
            HeartbeatRecovery.model_validate(
                decode_claim_source(row["recovery"].encode(), "UTF-8")
            )
            if isinstance(row["recovery"], str)
            else None
        )
        termination = (
            recovery.worker.termination if recovery and recovery.worker else None
        )
        item = closure.quiescence
        return (
            termination is not None
            and termination.scope
            in (EvidenceScope.LEADER_GROUP, EvidenceScope.NO_RUNNER_STARTED)
            and closure.provenance == "runtime_observed_process_exit"
            and closure.process == grant.process
            and grant.process is not None
            and grant.process.leads_group
            and all(part is not None for part in grant.process.identity_key())
            and item.closed_at == grant.closed_at == termination.stopped_at
            and item.dispatcher_id == grant.id
            and item.lease_generation == grant.lease_epoch
            and item.worker_incarnation_id == grant.incarnation_id
            and item.attempt_id == grant.attempt_id == termination.attempt_id
            and item.execution_domain_id
            == grant.execution_domain_id
            == termination.execution_domain_id
            and item.evidence_ref
            == termination.evidence_ref
            == f"dispatcher:{grant.id}"
        )
    accept_heartbeat_evidence(
        WorkerRecovery(),
        grant,
        ClosureEvidence(runtime=None, dispatchers=(closure,), publication=None),
        (grant,),
        history.count,
        personal_codex=personal,
    )
    return True


def authorized_retry(namespace_id: str, node_id: str) -> Exists:
    saved, successor = attempt.c, attempt.alias()
    return (
        select(event.c.id)
        .join(
            successor, successor.c.id == event.c.payload["next_attempt_id"].as_string()
        )
        .where(
            event.c.attempt_id == saved.id,
            event.c.node_instance_id == node_id,
            event.c.namespace_id == namespace_id,
            event.c.kind == "run.retry_authorized",
            event.c.actor["kind"].as_string() == "user",
            event.c.at == saved.finished_at,
            successor.c.node_instance_id == node_id,
            successor.c.number == saved.number + 1,
            successor.c.created_at == saved.finished_at,
        )
        .correlate(attempt)
        .exists()
    )


async def retry_history_current(
    connection: AsyncConnection,
    namespace_id: str,
    node_id: str,
    number: int,
    bindings: JsonValue,
    policy: NodeRetryPolicyFacts,
    *,
    personal: bool,
) -> bool:
    if not 1 <= number <= (MAX_ATTEMPTS if personal else policy.max_attempts):
        return False
    if number == 1:
        return True
    saved, grant = attempt.c, attempt_dispatcher.c
    other = attempt_dispatcher.alias().c
    statement = (
        select(
            saved.number,
            bounded_text(connection, saved.recovery, 2 * HEARTBEAT_VALUE_BYTES),
            authorized_retry(namespace_id, node_id).label("manual"),
            bounded_text(connection, saved.error_class, 64),
            bounded_text(connection, grant.id, 26),
            bounded_text(connection, grant.attempt_id, 26),
            bounded_text(connection, grant.execution_domain_id, 1024),
            bounded_text(connection, grant.worker_id, 1024),
            bounded_text(connection, grant.incarnation_id, 1024),
            grant.lease_epoch,
            bounded_text(connection, grant.process, 4 * PROCESS_BYTES),
            bounded_text(connection, grant.prefix_digest, 64),
            bounded_text(connection, grant.closed_at, 64),
            bounded_text(connection, grant.evidence, 2 * HEARTBEAT_VALUE_BYTES),
        )
        .join(attempt_dispatcher, grant.attempt_id == saved.id)
        .where(
            saved.node_instance_id == node_id,
            saved.number < number,
            saved.status == "failed",
            saved.execution_state == "stopped",
            saved.current_dispatcher_open.is_(False),
            saved.recovery_required.is_(False),
            saved.lease_owner.is_(None),
            saved.lease_until.is_(None),
            saved.input_bindings == bindings,
            saved.grant_history_count == 1,
            saved.verified_history_count == 1,
            saved.grant_history_epoch == grant.lease_epoch,
            saved.verified_history_epoch == grant.lease_epoch,
            saved.grant_history_digest == grant.prefix_digest,
            saved.verified_history_digest == grant.prefix_digest,
            grant.prefix_count == 1,
            grant.lease_epoch == saved.lease_epoch,
            grant.worker_id == saved.worker_id,
            grant.execution_domain_id == saved.execution_domain_id,
            grant.mode == "execute",
            grant.closed_at.is_not(None),
            grant.evidence.is_not(None),
            ~select(other.id)
            .where(other.attempt_id == saved.id, other.id != grant.id)
            .exists(),
        )
        .order_by(saved.number)
        .limit(number)
    )
    rows = (await connection.execute(statement)).mappings().all()
    if len(rows) != number - 1:
        return False
    for expected, row in enumerate(rows, 1):
        if row["number"] != expected:
            return False
        try:
            error = ErrorClass(row["error_class"])
            manual = personal and row["manual"] and error == ErrorClass.INFRASTRUCTURE
            if not (
                manual or retry_allowed(policy, expected, error)
            ) or not _verified_dispatcher(row, namespace_id, personal=personal):
                return False
        except ValueError:
            return False
    return True
