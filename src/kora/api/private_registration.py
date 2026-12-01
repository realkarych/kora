import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.completion import wait_through_cancellations
from kora.db.connection import Database
from kora.db.tokens import REVOKED
from kora.engine.worker_registration import (
    Registration,
    RegistrationForbidden,
    recover_registration,
    register_worker,
)
from kora.models.workers import WorkerRegistration
from kora.protocols.authentication import Principal, RequestInfo
from kora.protocols.identity import utc_instant
from kora.protocols.time import Clock

Observation = Literal["peer", "writer", "recovery"]
ReadAuthority = Callable[
    [AsyncConnection, str], Awaitable[tuple[Principal, datetime | None] | None]
]


@dataclass(slots=True)
class PrivateRegistration:
    expected: WorkerRegistration
    token_id: str
    digest: Callable[[RequestInfo], str | None]
    read_authority: ReadAuthority
    observe: Callable[[int, Observation, float], Awaitable[bool]]
    phase: Callable[[str], Awaitable[None]]
    originals_live: Callable[[], bool]
    fenced: bool = field(init=False, default=False)
    original_ordinal: int | None = field(init=False, default=None)

    def matches(self, principal: Principal) -> bool:
        return (
            principal.kind == "service"
            and principal.token_id == self.token_id
            and principal.owner == self.expected.name
            and principal.runtime == self.expected.runtime
        )


@dataclass(slots=True)
class RegistrationExchange:
    owner: PrivateRegistration
    ordinal: int
    deadline: float
    closed: bool = field(init=False, default=False)
    digest: str | None = field(init=False, default=None, repr=False)
    task: asyncio.Task[datetime] | None = field(init=False, default=None)
    transport: asyncio.Transport | None = field(init=False, default=None)
    checkout: AsyncConnection | None = field(init=False, default=None, repr=False)

    def fence(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.task is not None and self.owner.original_ordinal != self.ordinal:
            self.task.cancel()

    def live(self) -> bool:
        return (
            not self.closed
            and not self.owner.fenced
            and self.owner.originals_live()
            and (self.transport is None or not self.transport.is_closing())
            and asyncio.get_running_loop().time() < self.deadline
        )

    def authorize(self, principal: Principal, request: RequestInfo) -> bool:
        if (
            self.digest is not None
            or not self.live()
            or not self.owner.matches(principal)
        ):
            return False
        self.digest = self.owner.digest(request)
        return self.digest is not None

    async def authority(
        self, connection: AsyncConnection, digest: str, clock: Clock
    ) -> tuple[Principal, datetime | None]:
        current = await self.owner.read_authority(connection, digest)
        if current is None or not self.owner.matches(current[0]):
            raise RegistrationForbidden("private registration authority unavailable")
        self.check(clock, current[1])
        return current

    def check(self, clock: Clock, expires: datetime | None) -> None:
        if not self.live() or (
            expires is not None
            and (expires == REVOKED or utc_instant(clock.now()) >= expires)
        ):
            raise RegistrationForbidden("private registration authority unavailable")

    async def register(
        self,
        database: Database,
        clock: Clock,
        body: WorkerRegistration,
        registration: Registration,
        portable: bool,
        event_id: str,
    ) -> tuple[datetime, bool]:
        digest = self.digest
        expected = self.owner.expected
        if (
            digest is None
            or body != expected
            or body.process.leads_group != expected.process.leads_group
        ):
            raise RegistrationForbidden("private registration binding unavailable")
        replay = self.owner.original_ordinal is not None
        if not self.live() or not await self.owner.observe(
            self.ordinal, "recovery" if replay else "writer", self.deadline
        ):
            raise RegistrationForbidden("private registration observation unavailable")
        self.check(clock, None)
        if replay:
            await self.owner.phase("recovery_wait")
            self.check(clock, None)
            async with database.read_snapshot(deadline=self.deadline) as snapshot:
                self.checkout = snapshot
                principal, expiry = await self.authority(snapshot, digest, clock)
                registered = await recover_registration(
                    snapshot, registration, principal
                )
            await self.owner.phase("recovery_release")
            self.check(clock, expiry)
            return registered, True
        self.task = asyncio.create_task(
            self._write(database, clock, digest, registration, portable, event_id)
        )
        try:
            registered = await asyncio.shield(self.task)
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if caller is not None and caller.cancelling():
                self.fence()
                await wait_through_cancellations(self.task)
                raise
            raise RegistrationForbidden("private registration withdrawn") from None
        await self.owner.phase("committed")
        if not self.live():
            if self.transport is not None:
                self.transport.abort()
            raise RegistrationForbidden("private registration response unavailable")
        return registered, False

    async def _write(
        self,
        database: Database,
        clock: Clock,
        digest: str,
        registration: Registration,
        portable: bool,
        event_id: str,
    ) -> datetime:
        await self.owner.phase("writer_wait")
        self.check(clock, None)
        async with database.transaction(admission_deadline=self.deadline) as connection:
            self.checkout = connection
            principal, _ = await self.authority(connection, digest, clock)
            if self.owner.original_ordinal is not None:
                raise RegistrationForbidden("private registration already dispatched")
            self.owner.original_ordinal = self.ordinal
            registered, _ = await register_worker(
                connection,
                registration,
                principal,
                portable=portable,
                now=clock.now(),
                event_id=event_id,
                after_handoff=partial(self.owner.phase, "writer_handoff"),
            )
        return registered


PRIVATE_EXCHANGE: ContextVar[RegistrationExchange | None] = ContextVar(
    "kora_private_registration", default=None
)
