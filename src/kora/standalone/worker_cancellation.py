import asyncio
from pathlib import Path
from typing import Protocol, runtime_checkable

from kora.api.agent_execution import AgentExecutionRefused
from kora.client import ApiError, KoraClient
from kora.db.completion import complete
from kora.models.errors import ApiErrorCode
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.codex.personal_closure import PersonalClosure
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


async def retire_unstarted(
    client: KoraClient,
    claim: WorkerClaim,
    response: HeartbeatResponse,
    worker: object,
    clock: Clock,
) -> bool:
    if (
        response.desired_state != "cancel"
        or response.mode != "recover"
        or (response.grant_history_verified or response.grant_history)
        != claim.grant_history
    ):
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
    closed = await client.heartbeat_attempt(
        claim.attempt_id,
        WorkerHeartbeat(
            lease_epoch=claim.lease_epoch,
            dispatcher_id=claim.dispatcher_id,
            evidence=closure.evidence,
            grant_history_complete=claim.grant_history,
        ),
    )
    if not cancelled_grant(claim, closed):
        raise AgentExecutionRefused()
    return True
