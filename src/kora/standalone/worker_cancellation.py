import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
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
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.time import Clock
from kora.protocols.worker_heartbeats import HeartbeatResponse, WorkerHeartbeat

_LEASE_STOP_MARGIN = timedelta(seconds=15)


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
    body = WorkerHeartbeat(
        lease_epoch=claim.lease_epoch,
        dispatcher_id=claim.dispatcher_id,
    )
    try:
        return await client.heartbeat_attempt(claim.attempt_id, body)
    except ApiError as error:
        if not worker_lock_timeout(error):
            raise
    return await client.heartbeat_attempt(claim.attempt_id, body)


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
    *,
    reserved: PersonalClosure | None = None,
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
    if reserved is None:
        closure = PersonalClosure(
            registry=registry,
            grant=claim.current_grant,
            history=claim.grant_history,
            attempt_id=claim.attempt_id,
        )
        await complete(asyncio.to_thread(closure.reserve))
    else:
        if (
            reserved.registry != registry
            or reserved.grant != claim.current_grant
            or reserved.history != claim.grant_history
            or reserved.attempt_id != claim.attempt_id
        ):
            raise AgentExecutionRefused()
        closure = reserved
    await complete(asyncio.to_thread(closure.not_started, clock.now()))
    if closure.evidence is None:
        raise AgentExecutionRefused()
    await confirm_cancellation(client, claim, closure.evidence)
    return True


@asynccontextmanager
async def watch_attempt(
    shutdown_signal: asyncio.Event,
    clock: Clock,
    client: KoraClient,
    attempt: str,
    heartbeat: WorkerHeartbeat,
    *,
    lease_until: datetime | None = None,
    history: GrantHistorySnapshot | None = None,
) -> AsyncGenerator[asyncio.Event, None]:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    timer: asyncio.TimerHandle | None = None

    def stopping(now: datetime) -> bool:
        return (
            stop.is_set()
            or shutdown_signal.is_set()
            or (timer is not None and loop.time() >= timer.when())
            or (lease_until is not None and lease_until - now <= _LEASE_STOP_MARGIN)
        )

    def renew(until: datetime, now: datetime) -> None:
        nonlocal timer, lease_until
        if timer is not None:
            timer.cancel()
        lease_until = until
        remaining = (until - now - _LEASE_STOP_MARGIN).total_seconds()
        if remaining <= 0:
            stop.set()
        else:
            timer = loop.call_later(remaining, stop.set)

    if lease_until is not None:
        renew(lease_until, clock.now())
    if shutdown_signal.is_set():
        stop.set()

    async def shutdown() -> None:
        await shutdown_signal.wait()
        stop.set()

    async def monitor() -> None:
        try:
            while not stopping(clock.now()):
                try:
                    await asyncio.wait_for(stop.wait(), timeout=1)
                    return
                except TimeoutError:
                    pass
                if stopping(clock.now()):
                    return
                try:
                    lease = await client.heartbeat_attempt(attempt, heartbeat)
                except ApiError as error:
                    if error.code == ApiErrorCode.STALE_GRANT or cancelled_completion(
                        error
                    ):
                        return
                    detail = error.body.get("error")
                    if isinstance(detail, dict) and detail.get("retryable") is True:
                        continue
                    raise
                now = clock.now()
                if (
                    stopping(now)
                    or lease.desired_state != "run"
                    or lease.mode != "execute"
                    or lease.publication is not None
                    or (
                        history is not None
                        and (
                            lease.grant_history != history
                            or lease.grant_history_verified is not None
                        )
                    )
                ):
                    return
                if lease_until is not None:
                    renew(lease.lease_until, now)
        finally:
            stop.set()

    stop_watcher = asyncio.create_task(shutdown())
    lease_watcher = asyncio.create_task(monitor())
    try:
        yield stop
    finally:
        stop.set()
        if timer is not None:
            timer.cancel()
        stop_watcher.cancel()
        await complete(
            asyncio.gather(stop_watcher, lease_watcher, return_exceptions=True)
        )
    if not lease_watcher.cancelled():
        lease_watcher.result()
