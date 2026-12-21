from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from kora.models.worker_usage import AcceptedUsageReport, UsageReport
from kora.protocols.worker_heartbeats import HeartbeatResponse, WorkerHeartbeat
from kora.standalone.personal_exchange import PersonalClient


@dataclass
class CancelAtHeartbeat(PersonalClient):
    original: PersonalClient
    cancel: Callable[[], Awaitable[None]]
    timing: Literal["before_seal", "before_closure", "after_closure"] = "after_closure"
    cancelled: bool = False

    async def heartbeat_attempt(
        self, attempt_id: str, heartbeat: WorkerHeartbeat
    ) -> HeartbeatResponse:
        if (
            self.timing == "before_closure"
            and heartbeat.evidence is not None
            and not self.cancelled
        ):
            await self.cancel()
            self.cancelled = True
        response = await self.original.heartbeat_attempt(attempt_id, heartbeat)
        if not self.cancelled and (
            self.timing == "before_seal"
            and heartbeat.evidence is None
            or self.timing == "after_closure"
            and heartbeat.evidence is not None
        ):
            await self.cancel()
            self.cancelled = True
        return response

    async def transition(
        self, attempt: str, phase: Literal["seal", "complete"], payload: bytes
    ) -> None:
        await self.original.transition(attempt, phase, payload)

    async def report_usage(
        self, attempt_id: str, report: UsageReport
    ) -> AcceptedUsageReport:
        return await self.original.report_usage(attempt_id, report)
