import asyncio
from collections.abc import Awaitable, Callable

from kora.api.agent_execution import AgentExecutionRefused
from kora.client import KoraClient
from kora.client.errors import ApiError, ClientError
from kora.db.identifiers import IdentifierGenerator
from kora.models.worker_claims import WorkerClaim, WorkerClaimRequest
from kora.models.workers import WorkerRegistration
from kora.protocols.first_agent import FirstAgentMismatch

MAX_SLOTS = 4


class WorkerDispatch:
    def __init__(
        self,
        registration: WorkerRegistration,
        identifiers: IdentifierGenerator,
        stop: asyncio.Event,
        *,
        wake: asyncio.Event | None = None,
    ) -> None:
        if not 1 <= registration.capacity <= MAX_SLOTS:
            raise AgentExecutionRefused()
        self.registration = registration
        self.identifiers = identifiers
        self.stop = stop
        self._wake = wake
        self._lock = asyncio.Lock()
        self._registered = False
        self._draining = False

    async def run(self, slot: Callable[[], Awaitable[None]]) -> None:
        if self.registration.capacity == 1:
            await slot()
            return
        failures: list[Exception] = []

        async def run_slot() -> None:
            try:
                await slot()
            except (
                AgentExecutionRefused,
                ApiError,
                ClientError,
                FirstAgentMismatch,
            ) as error:
                self._draining = True
                failures.append(error)

        async with asyncio.TaskGroup() as group:
            for _ in range(self.registration.capacity):
                group.create_task(run_slot())
        if failures:
            raise ExceptionGroup("Worker dispatch failed", failures)

    async def serve(
        self,
        client: KoraClient,
        claims: KoraClient,
        execute: Callable[[WorkerClaim], Awaitable[None]],
    ) -> None:
        try:
            while (claim := await self._next_claim(client, claims)) is not None:
                await execute(claim)
        finally:
            self._draining = True

    async def _next_claim(
        self, client: KoraClient, claims: KoraClient
    ) -> WorkerClaim | None:
        identity = self.registration
        async with self._lock:
            if self._draining or self.stop.is_set():
                return None
            if not self._registered:
                worker = await client.register_worker(identity)
                if (
                    worker.worker_id != identity.name
                    or worker.incarnation_id != identity.incarnation_id
                ):
                    raise AgentExecutionRefused()
                self._registered = True
            while not self._draining and not self.stop.is_set():
                if self._wake is not None:
                    self._wake.clear()
                response = await claims.claim_worker(
                    identity.name,
                    WorkerClaimRequest(
                        runtime=identity.runtime,
                        incarnation_id=identity.incarnation_id,
                        execution_domain_id=identity.execution_domain_id,
                        max=1,
                        claim_id=self.identifiers.new(),
                    ),
                )
                if response.claim is not None:
                    return response.claim
                if self._draining or self.stop.is_set():
                    break
                if self._wake is not None:
                    if self._wake.is_set():
                        continue
                    try:
                        async with asyncio.timeout(0.5):
                            await self._wake.wait()
                    except TimeoutError:
                        continue
                    continue
                try:
                    async with asyncio.timeout(0.5):
                        await self.stop.wait()
                except TimeoutError:
                    continue
        return None
