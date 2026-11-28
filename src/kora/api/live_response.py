import asyncio
import math
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from starlette.types import Message, Scope, Send

MAX_RECORD_BYTES: int = 4 * 1024 * 1024
SAMPLE_INTERVAL: float = 0.010


class LiveResponseRefusal(StrEnum):
    UNAVAILABLE = "unavailable"
    STALE = "stale"
    BUSY = "busy"
    INVALID_RECORD = "invalid_record"
    INVALID_DEADLINE = "invalid_deadline"
    EXPIRED = "expired"
    DRAINING = "draining"
    DISCONNECTED = "disconnected"
    CANCELLED = "cancelled"


class LiveResponseInterrupted(Exception):
    def __init__(self, reason: LiveResponseRefusal) -> None:
        self.reason = reason
        super().__init__(reason.value)


class StaleLiveResponse(LiveResponseInterrupted):
    def __init__(self, owner: "LiveResponseOwner") -> None:
        self.owner = owner
        super().__init__(LiveResponseRefusal.STALE)


class LiveOutput(Protocol):
    def refusal(self) -> LiveResponseRefusal | None: ...

    def can_write(self) -> bool: ...

    def observe(self) -> "LiveQueues": ...


class LiveQueues(Protocol):
    def empty(self) -> bool: ...

    def abort_if_owned(self) -> None: ...


class SendRecord(Protocol):
    def __call__(self, record: bytes, *, deadline: float) -> Awaitable[None]: ...


class WaitInterrupted(Protocol):
    def __call__(self, *, deadline: float) -> Awaitable[LiveResponseRefusal | None]: ...


@dataclass(frozen=True)
class LiveResponse:
    send_record: SendRecord
    wait_interrupted: WaitInterrupted


class LiveResponseOwner:
    _reason: LiveResponseRefusal | None
    _queues: LiveQueues | None
    _pending: bool

    def __init__(
        self,
        scope: Scope,
        send: Send,
        output: LiveOutput,
        drain_started: asyncio.Event,
    ) -> None:
        self.scope = scope
        self.send = send
        self.output = output
        self.loop = asyncio.get_running_loop()
        self.drain_started = drain_started
        self._terminal = asyncio.Event()
        self._changed = asyncio.Event()
        self._reason = None
        self._queues = None
        self._pending = False

    def open(self) -> None:
        self._require_current()
        if self._queues is None:
            self._queues = self.output.observe()

    async def send_ordinary_body(self, message: Message) -> None:
        if self._queues is None:
            self.retire(LiveResponseRefusal.STALE)
            await self.send(message)
            return
        self._require_current()
        if self._pending or message.get("more_body", False) or message.get("body", b""):
            raise LiveResponseInterrupted(LiveResponseRefusal.BUSY)
        self._pending = True
        try:
            await self.send(message)
        except asyncio.CancelledError:
            self.retire(LiveResponseRefusal.CANCELLED, abort=True)
            raise
        finally:
            self._pending = False
        if self._reason is not None and self._reason is not LiveResponseRefusal.STALE:
            raise LiveResponseInterrupted(self._reason)

    def wake(self) -> None:
        self._changed.set()

    def retire(self, reason: LiveResponseRefusal, *, abort: bool = False) -> None:
        if self._reason is None:
            self._reason = reason
            self._terminal.set()
            self.wake()
            if abort and self._queues is not None and self.output.refusal() is None:
                self._queues.abort_if_owned()

    async def wait_interrupted(self, *, deadline: float) -> LiveResponseRefusal | None:
        if self._reason is not None:
            return self._reason
        self._require_current()
        if self._pending:
            raise LiveResponseInterrupted(LiveResponseRefusal.BUSY)
        self._require_finite(deadline)
        self._pending = True
        try:
            try:
                async with asyncio.timeout_at(deadline):
                    await self._terminal.wait()
            except TimeoutError:
                return self._reason
            return self._reason
        except asyncio.CancelledError:
            self.retire(LiveResponseRefusal.CANCELLED, abort=True)
            raise
        finally:
            self._pending = False

    def _require_current(self) -> None:
        if self._reason is LiveResponseRefusal.STALE:
            raise StaleLiveResponse(self)
        if self._reason is not None:
            raise LiveResponseInterrupted(self._reason)
        if asyncio.get_running_loop() is not self.loop:
            raise StaleLiveResponse(self)
        refusal = self.output.refusal()
        if refusal is LiveResponseRefusal.STALE:
            raise StaleLiveResponse(self)
        if refusal is not None:
            raise LiveResponseInterrupted(refusal)
        if self.drain_started.is_set():
            raise LiveResponseInterrupted(LiveResponseRefusal.DRAINING)

    @staticmethod
    def _require_finite(deadline: float) -> None:
        try:
            finite = type(deadline) in {int, float} and math.isfinite(deadline)
        except OverflowError:
            raise LiveResponseInterrupted(
                LiveResponseRefusal.INVALID_DEADLINE
            ) from None
        if not finite:
            raise LiveResponseInterrupted(LiveResponseRefusal.INVALID_DEADLINE)

    def _require_time(self, deadline: float) -> None:
        self._require_current()
        if self.loop.time() >= deadline:
            raise LiveResponseInterrupted(LiveResponseRefusal.EXPIRED)

    async def _wait_empty(self, empty: Callable[[], bool], deadline: float) -> None:
        while True:
            self._require_time(deadline)
            if empty() and self.output.can_write():
                return
            self._changed.clear()
            until = min(deadline, self.loop.time() + SAMPLE_INTERVAL)
            try:
                async with asyncio.timeout_at(until):
                    await self._changed.wait()
            except TimeoutError:
                continue

    async def write_record(self, message: Message, deadline: float) -> None:
        self._require_current()
        queues = self._queues
        if queues is None:
            raise LiveResponseInterrupted(LiveResponseRefusal.UNAVAILABLE)
        if self._pending:
            raise LiveResponseInterrupted(LiveResponseRefusal.BUSY)
        record: object = message.get("body")
        if type(record) is not bytes or not 0 < len(record) <= MAX_RECORD_BYTES:
            raise LiveResponseInterrupted(LiveResponseRefusal.INVALID_RECORD)
        self._require_finite(deadline)
        self._pending = True
        try:
            await self._wait_empty(queues.empty, deadline)
            self._require_time(deadline)
            if not self.output.can_write():
                raise LiveResponseInterrupted(LiveResponseRefusal.UNAVAILABLE)
            await self.send(message)
            await self._wait_empty(queues.empty, deadline)
            self._require_time(deadline)
        except LiveResponseInterrupted as error:
            self.retire(error.reason, abort=True)
            raise
        except asyncio.CancelledError:
            self.retire(LiveResponseRefusal.CANCELLED, abort=True)
            raise
        finally:
            self._pending = False


ORIGINAL_LIVE_RESPONSE: ContextVar[LiveResponseOwner | None] = ContextVar(
    "kora_original_live_response", default=None
)


def original_live_response(scope: Scope, send: Send) -> LiveResponseOwner | None:
    owner = ORIGINAL_LIVE_RESPONSE.get()
    if owner is not None and scope is owner.scope and send is owner.send:
        return owner
    return None
