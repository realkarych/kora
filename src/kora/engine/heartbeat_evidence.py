from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import Field, StrictInt, model_validator

from kora.protocols.boundary import BoundaryModel
from kora.protocols.evidence import (
    ClosureEvidence,
    DispatcherClosure,
    EvidenceScope,
    NormalCompletionQuiescence,
    RuntimeRecord,
    TerminationReceipt,
)
from kora.protocols.history import GrantHistorySnapshot, chain_step, record_bytes
from kora.protocols.identity import (
    Count,
    GrantBinding,
    Identifier,
    ProcessIdentity,
    Sha256,
)
from kora.protocols.runtime import RuntimeStatus
from kora.protocols.worker_heartbeats import (
    DispatcherEvidenceDetails,
    RuntimeEvidenceDetails,
)


class ObservationGrant(BoundaryModel):
    worker_id: Identifier
    incarnation_id: Identifier
    dispatcher_id: Identifier
    lease_epoch: Count


class WorkerRecovery(BoundaryModel):
    version: Annotated[StrictInt, Field(ge=1, le=1)] = 1
    last_observation: RuntimeStatus | None = None
    observation_grant: ObservationGrant | None = None
    normal_completion: NormalCompletionQuiescence | None = None
    termination: TerminationReceipt | None = None

    @model_validator(mode="after")
    def observation_has_grant(self) -> Self:
        if (self.last_observation is None) != (self.observation_grant is None):
            raise ValueError("the saved observation has no matching grant")
        return self


class HeartbeatRecovery(BoundaryModel):
    reason: Identifier | None = None
    worker: WorkerRecovery | None = None


class HeartbeatGrant(BoundaryModel):
    id: Identifier
    attempt_id: Identifier
    execution_domain_id: Identifier
    worker_id: Identifier
    incarnation_id: Identifier
    lease_epoch: Count
    mode: Literal["execute", "recover"]
    process: ProcessIdentity | None
    closed_at: datetime | None
    evidence: DispatcherClosure | None
    prefix_count: Count
    prefix_digest: Sha256

    def verified_execution_binding(
        self, history: GrantHistorySnapshot
    ) -> GrantBinding | None:
        binding = GrantBinding(
            dispatcher_id=self.id,
            worker_id=self.worker_id,
            incarnation_id=self.incarnation_id,
            lease_epoch=self.lease_epoch,
            execution_domain_id=self.execution_domain_id,
            process=self.process,
        )
        if (
            self.mode != "execute"
            or self.attempt_id != history.attempt_id
            or self.execution_domain_id != history.execution_domain_id
            or history.count != 1
            or history.upper_epoch != self.lease_epoch
            or history.digest != chain_step(history.seed(), record_bytes(binding))
        ):
            return None
        return binding


class HeartbeatEvidenceRejected(ValueError):
    def __init__(
        self, details: DispatcherEvidenceDetails | RuntimeEvidenceDetails
    ) -> None:
        super().__init__("heartbeat closure evidence was refused")
        self.details = details


def accept_heartbeat_evidence(
    before: WorkerRecovery,
    current: HeartbeatGrant,
    evidence: ClosureEvidence | None,
    grants: tuple[HeartbeatGrant, ...],
    count: int,
    *,
    personal_codex: bool = False,
    runtime: str | None = None,
) -> tuple[WorkerRecovery, tuple[DispatcherClosure, ...], int]:
    if evidence is None:
        return before, (), 0
    after = before
    runtime_changed = 0
    if evidence.runtime is not None:
        if not _runtime_bound(
            evidence.runtime,
            current,
            evidence.dispatchers,
            count,
            personal_codex=personal_codex,
            runtime=runtime,
        ):
            raise HeartbeatEvidenceRejected(
                RuntimeEvidenceDetails(reason="evidence_unbound", item="runtime")
            )
        after, runtime_changed = _record_runtime(before, evidence.runtime)
    by_key = {(grant.id, grant.lease_epoch): grant for grant in grants}
    changed: list[DispatcherClosure] = []
    for index, closure in enumerate(evidence.dispatchers):
        item = closure.quiescence
        grant = by_key.get((item.dispatcher_id, item.lease_generation))
        reason: Literal["evidence_unbound", "evidence_conflict"] | None = None
        if (
            grant is None
            or len(evidence.dispatchers) > count
            or not _dispatcher_bound(closure, grant, current)
        ):
            reason = "evidence_unbound"
        elif grant.closed_at is not None or grant.evidence is not None:
            if (
                grant.evidence is None
                or record_bytes(grant.evidence) != record_bytes(closure)
                or grant.closed_at != item.closed_at
            ):
                reason = "evidence_conflict"
        else:
            changed.append(closure)
        if reason is not None:
            raise HeartbeatEvidenceRejected(
                DispatcherEvidenceDetails(
                    reason=reason,
                    item="dispatchers",
                    index=index,
                    dispatcher_id=item.dispatcher_id,
                    lease_epoch=item.lease_generation,
                )
            )
    return after, tuple(changed), runtime_changed


def _runtime_bound(
    item: RuntimeRecord,
    current: HeartbeatGrant,
    dispatchers: tuple[DispatcherClosure, ...],
    count: int,
    *,
    personal_codex: bool,
    runtime: str | None,
) -> bool:
    if (item.attempt_id, item.execution_domain_id) != (
        current.attempt_id,
        current.execution_domain_id,
    ):
        return False
    if item.scope == EvidenceScope.CONTAINER_CGROUP_V2:
        return runtime == "docker" and not personal_codex and item.container is not None
    if runtime == "docker":
        return False
    no_runner = item.scope == EvidenceScope.NO_RUNNER_STARTED
    if no_runner and not isinstance(item, TerminationReceipt):
        return False
    requires_acknowledgement = item.scope == EvidenceScope.LEADER_GROUP or (
        personal_codex and no_runner
    )
    if not requires_acknowledgement:
        return True
    return (
        personal_codex
        and current.mode == "execute"
        and count == 1
        and len(dispatchers) == 1
        and dispatchers[0].provenance == "registry_acknowledgement"
        and dispatchers[0].dispatcher_key() == (current.id, current.lease_epoch)
    )


def _record_runtime(
    before: WorkerRecovery, item: RuntimeRecord
) -> tuple[WorkerRecovery, int]:
    prior = (
        before.termination
        if isinstance(item, TerminationReceipt)
        else before.normal_completion
    )
    if prior is not None:
        if record_bytes(prior) != record_bytes(item):
            raise HeartbeatEvidenceRejected(
                RuntimeEvidenceDetails(reason="evidence_conflict", item="runtime")
            )
        return before, 0
    after = WorkerRecovery(
        last_observation=before.last_observation,
        observation_grant=before.observation_grant,
        normal_completion=item
        if isinstance(item, NormalCompletionQuiescence)
        else before.normal_completion,
        termination=item
        if isinstance(item, TerminationReceipt)
        else before.termination,
    )
    return after, 1


def _dispatcher_bound(
    closure: DispatcherClosure, grant: HeartbeatGrant, current: HeartbeatGrant
) -> bool:
    item = closure.quiescence
    if (item.attempt_id, item.execution_domain_id, item.worker_incarnation_id) != (
        current.attempt_id,
        current.execution_domain_id,
        grant.incarnation_id,
    ) or grant.execution_domain_id != current.execution_domain_id:
        return False
    if closure.provenance != "runtime_observed_process_exit":
        return True
    process = grant.process
    return (
        process is not None
        and closure.process is not None
        and process.leads_group
        and all(value is not None for value in process.identity_key())
        and process.identity_key() == closure.process.identity_key()
        and grant.incarnation_id != current.incarnation_id
    )
