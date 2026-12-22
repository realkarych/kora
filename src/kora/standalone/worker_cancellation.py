import asyncio
from pathlib import Path
from typing import Protocol, runtime_checkable

from kora.api.agent_execution import AgentExecutionRefused
from kora.client import ApiError, KoraClient
from kora.db.completion import complete
from kora.models.errors import ApiErrorCode
from kora.models.worker_claims import WorkerClaim
from kora.models.worker_usage import UsageReport
from kora.plugins.harness.codex.personal_closure import PersonalClosure
from kora.protocols.evidence import ClosureEvidence, EvidenceScope
from kora.protocols.time import Clock
from kora.protocols.worker_heartbeats import HeartbeatResponse, WorkerHeartbeat


@runtime_checkable
class ClosureRegistry(Protocol):
    @property
    def registry(self) -> Path | None: ...


def cancelled_completion(error: ApiError) -> bool:
    detail = error.body.get("error")
    return (
        error.status == 409
        and error.code == ApiErrorCode.CONFLICT
        and isinstance(detail, dict)
        and detail.get("retryable") is False
        and detail.get("details") == {"reason": "grant_cancelled"}
    )


def cancelled_grant(claim: WorkerClaim, response: HeartbeatResponse) -> bool:
    return (
        response.desired_state == "cancel"
        and response.mode == "recover"
        and response.grant_history_verified == claim.grant_history
    )


def cancellation_requested(claim: WorkerClaim, response: HeartbeatResponse) -> bool:
    return (
        response.desired_state == "cancel"
        and response.mode == "recover"
        and (response.grant_history_verified or response.grant_history)
        == claim.grant_history
    )


async def check_grant(client: KoraClient, claim: WorkerClaim) -> HeartbeatResponse:
    return await client.heartbeat_attempt(
        claim.attempt_id,
        WorkerHeartbeat(
            lease_epoch=claim.lease_epoch,
            dispatcher_id=claim.dispatcher_id,
        ),
    )


async def retire_refused_seal(
    error: ApiError,
    client: KoraClient,
    claim: WorkerClaim,
    worker: object,
    clock: Clock,
) -> bool:
    detail = error.body.get("error")
    if (
        error.status != 409
        or error.code != ApiErrorCode.CONFLICT
        or not isinstance(detail, dict)
        or detail.get("retryable") is not False
        or detail.get("details") != {}
    ):
        return False
    lease = await check_grant(client, claim)
    return await retire_unstarted(client, claim, lease, worker, clock)


def worker_lock_timeout(error: ApiError) -> bool:
    detail = error.body.get("error")
    return (
        error.status == 409
        and error.code == ApiErrorCode.CONFLICT
        and isinstance(detail, dict)
        and detail.get("retryable") is True
        and detail.get("details") == {"reason": "lock_timeout"}
    )


async def report_closure(
    client: KoraClient,
    claim: WorkerClaim,
    evidence: ClosureEvidence | None,
    *,
    usage: UsageReport | None = None,
) -> HeartbeatResponse:
    retry = (
        evidence is not None
        and evidence.runtime is not None
        and evidence.runtime.scope != EvidenceScope.NO_RUNNER_STARTED
    )
    if usage is not None:
        try:
            await client.report_usage(claim.attempt_id, usage)
        except ApiError as error:
            if not retry or not worker_lock_timeout(error):
                raise
            retry = False
            await client.report_usage(claim.attempt_id, usage)
    if evidence is None:
        raise AgentExecutionRefused()
    body = WorkerHeartbeat(
        lease_epoch=claim.lease_epoch,
        dispatcher_id=claim.dispatcher_id,
        evidence=evidence,
        grant_history_complete=claim.grant_history,
    )
    try:
        return await client.heartbeat_attempt(claim.attempt_id, body)
    except ApiError as error:
        if not retry or not worker_lock_timeout(error):
            raise
    return await client.heartbeat_attempt(claim.attempt_id, body)


async def confirm_cancellation(
    client: KoraClient, claim: WorkerClaim, evidence: ClosureEvidence
) -> None:
    closed = await report_closure(client, claim, evidence)
    if not cancelled_grant(claim, closed):
        raise AgentExecutionRefused()


async def retire_unstarted(
    client: KoraClient,
    claim: WorkerClaim,
    response: HeartbeatResponse,
    worker: object,
    clock: Clock,
) -> bool:
    if not cancellation_requested(claim, response):
        return False
    if (
        claim.execution_context.runtime != "local"
        or claim.mode != "execute"
        or claim.lease_epoch != 1
        or claim.grant_history.count != 1
        or claim.execution_request is not None
        or claim.handle is not None
        or not isinstance(worker, ClosureRegistry)
    ):
        return True
    registry = worker.registry
    if registry is None:
        return True
    closure = PersonalClosure(
        registry=registry,
        grant=claim.current_grant,
        history=claim.grant_history,
        attempt_id=claim.attempt_id,
    )
    await complete(asyncio.to_thread(closure.reserve))
    await complete(asyncio.to_thread(closure.not_started, clock.now()))
    if closure.evidence is None:
        raise AgentExecutionRefused()
    await confirm_cancellation(client, claim, closure.evidence)
    return True
