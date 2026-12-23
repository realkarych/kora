import asyncio
from dataclasses import dataclass, field
from hashlib import sha256

from kora.client import KoraClient
from kora.client.errors import ApiError, ClientError
from kora.models.worker_claims import WorkerClaim
from kora.protocols.evidence import TerminationReceipt
from kora.runner.native_io import observed
from kora.standalone.team_docker_recovery import docker_closure
from kora.standalone.team_docker_worker import DockerWorkerExecutor
from kora.standalone.team_http_worker_loop import (
    WorkerExecutionOutcome,
    WorkerExecutionRefused,
)
from kora.standalone.worker_cancellation import cancellation_requested, check_grant


@dataclass(slots=True)
class DockerExecution:
    """Watch one sealed grant independently of the worker's shutdown signal."""

    client: KoraClient
    executor: DockerWorkerExecutor
    claim: WorkerClaim
    deadline: float
    shutdown: asyncio.Event
    poll_interval: float
    stop: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    checking: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    cancelled: bool = field(default=False, init=False)
    refused: bool = field(default=False, init=False)

    def _stopping(self) -> bool:
        return (
            self.stop.is_set()
            or self.shutdown.is_set()
            or asyncio.get_running_loop().time() >= self.deadline
        )

    async def authorize(self) -> None:
        """Recheck the exact live grant immediately before dispatching a prompt."""
        async with self.checking:
            if self._stopping():
                self.stop.set()
                raise WorkerExecutionRefused()
            try:
                async with asyncio.timeout_at(self.deadline):
                    lease = await check_grant(self.client, self.claim)
            except (ApiError, ClientError, TimeoutError):
                self.refused = asyncio.get_running_loop().time() < self.deadline
                self.stop.set()
                raise WorkerExecutionRefused() from None
            if (
                lease.desired_state != "run"
                or lease.mode != "execute"
                or lease.publication is not None
                or lease.grant_history != self.claim.grant_history
                or lease.grant_history_verified is not None
                or lease.lease_until <= self.executor.clock.now()
                or "observe" not in lease.permitted_actions
            ):
                self.cancelled = cancellation_requested(self.claim, lease)
                self.refused = not self.cancelled
                self.stop.set()
            if self._stopping():
                self.stop.set()
                raise WorkerExecutionRefused()

    async def _poll(self) -> None:
        while True:
            await asyncio.sleep(min(1.0, self.poll_interval))
            try:
                await self.authorize()
            except WorkerExecutionRefused:
                return

    async def _dispatch(self, payload: bytes) -> WorkerExecutionOutcome:
        if self._stopping():
            return WorkerExecutionOutcome(error_class="timeout")
        return await self.executor.execute_authorized(
            self.claim,
            payload,
            deadline=self.deadline,
            stop=self.stop,
            authorize=self.authorize,
        )

    async def run(self, payload: bytes) -> WorkerExecutionOutcome | None:
        """Interrupt and join the supervisor before reconstructing any receipt."""
        task = asyncio.create_task(self._dispatch(payload))
        shutdown = asyncio.create_task(self.shutdown.wait())
        polling = asyncio.create_task(self._poll())
        try:
            await asyncio.wait(
                {task, shutdown, polling},
                timeout=max(0.0, self.deadline - asyncio.get_running_loop().time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            interrupted = self._stopping() or not task.done()
        finally:
            self.stop.set()
            shutdown.cancel()
            polling.cancel()
            cancelled = await observed(task)
            cancelled |= await observed(shutdown)
            cancelled |= await observed(polling)
            if cancelled:
                raise asyncio.CancelledError
        if not polling.cancelled():
            polling.result()
        outcome = task.result()
        if not interrupted and outcome.error_class != "timeout":
            if outcome.closure is not None and isinstance(
                outcome.closure.runtime, TerminationReceipt
            ):
                raise WorkerExecutionRefused()
            return outcome
        closure = await docker_closure(
            self.executor,
            self.claim,
            "sha256:" + sha256(payload).hexdigest(),
            (self.claim.current_grant,),
        )
        if closure is None:
            if self.refused:
                raise WorkerExecutionRefused()
            return None
        return WorkerExecutionOutcome(
            error_class="infrastructure"
            if self.refused or self.shutdown.is_set()
            else "timeout",
            usage=outcome.usage,
            usage_coverage=outcome.usage_coverage,
            closure=closure,
        )
