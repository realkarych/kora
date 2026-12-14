import asyncio
import math
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Literal
from weakref import ReferenceType, ref

from anyio import CancelScope

from kora.executor.first_request_renderer import (
    FirstRequestRenderer,
    RendererChild,
    RenderInvocation,
)
from kora.ir.json import JsonObject

_TRANSPORT_BYTES = 2 * 1024 * 1024
_DECODED_BYTES = 4 * 1024 * 1024
_Role = Literal["worker", "api"]


@dataclass(frozen=True, slots=True, repr=False)
class RendererSelection:
    descriptor: bytes
    behavior: bytes
    admit: Callable[
        [RenderInvocation], AbstractAsyncContextManager[RendererChild | None]
    ]
    refused: Callable[[], ValueError]


class _Prompt(str):
    __slots__ = ("__weakref__",)

    def __repr__(self) -> str:
        return "<rendered prompt>"


@dataclass(slots=True, repr=False)
class _Receipt:
    open: bool = True
    operation: ReferenceType[asyncio.Task[object]] | None = None
    prompt: ReferenceType[_Prompt] | None = None

    def retained(self) -> bool:
        return (
            self.open
            or self.operation is not None
            and self.operation() is not None
            or self.prompt is not None
            and self.prompt() is not None
        )


class _Exchange:
    def __init__(self, selection: RendererSelection, receipt: _Receipt) -> None:
        self.selection = selection
        self.receipt = receipt
        self.job: RenderInvocation | None = None
        self.closed = True
        self.acquiring = False
        self.interrupted = False
        self.finished: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.task: asyncio.Task[_Prompt | None] | None = None

    async def _issue(
        self,
        job: RenderInvocation,
        ready: asyncio.Future[RendererChild | None],
        release: asyncio.Event,
    ) -> None:
        try:
            job.require_live()
            self.closed = False
            self.acquiring = True
            async with self.selection.admit(job) as child:
                self.acquiring = False
                if child is None:
                    job.stop()
                else:
                    ready.set_result(child)
                    await release.wait()
            self.closed = True
        finally:
            self.acquiring = False
            if not ready.done():
                ready.set_result(None)

    @asynccontextmanager
    async def _admit(self, job: RenderInvocation) -> AsyncGenerator[RendererChild]:
        operation = asyncio.current_task()
        if operation is None or self.interrupted:
            raise ValueError
        self.receipt.operation = ref(operation)
        del operation
        self.job = job
        ready: asyncio.Future[RendererChild | None] = (
            asyncio.get_running_loop().create_future()
        )
        release = asyncio.Event()
        issuer = asyncio.create_task(self._issue(job, ready, release))
        try:
            try:
                child = await asyncio.shield(ready)
            except asyncio.CancelledError:
                job.stop()
                if self.acquiring:
                    issuer.cancel()
                child = await ready
            if child is None:
                raise ValueError
            yield child
            process = child.process
            if process.returncode is None or any(
                pipe is not None and not pipe.closed
                for pipe in (process.stdin, process.stdout, process.stderr)
            ):
                raise ValueError
        finally:
            release.set()
            if not issuer.done():
                await asyncio.wait((issuer,))
            if issuer.cancelled() or issuer.exception() is not None:
                job.stop()
                raise ValueError

    async def _render(
        self, template: str, context: JsonObject, deadline: float
    ) -> _Prompt | None:
        try:
            adapter = FirstRequestRenderer(
                self.selection.behavior,
                admit=self._admit,
                refused=self.selection.refused,
            )
            original = await adapter.render(template, context, deadline=deadline)
            try:
                prompt = _Prompt(original)
            finally:
                del original
            self.receipt.prompt = ref(prompt)
            return prompt
        except (ValueError, OSError, MemoryError):
            return None
        finally:
            del template, context

    def stop(self) -> None:
        if not self.interrupted:
            self.interrupted = True
            if self.job is not None:
                self.job.stop()
            if self.task is not None:
                self.task.cancel()

    def settled(self) -> bool:
        job = self.job
        if job is None:
            return self.closed
        now = asyncio.get_running_loop().time()
        if now >= job.deadline:
            job.stop()
        end = job.settlement_deadline
        return (
            self.closed
            and not job.held
            and job.observation is None
            and (end is None or now < end)
        )

    async def run(
        self, template: str, context: JsonObject, deadline: float
    ) -> _Prompt | None:
        self.task = asyncio.create_task(self._render(template, context, deadline))
        del template, context
        try:
            try:
                await asyncio.wait((self.task,))
            except asyncio.CancelledError:
                self.stop()
                with CancelScope(shield=True):
                    while not self.task.done():
                        try:
                            await asyncio.wait((self.task,))
                        except asyncio.CancelledError:
                            continue
                raise
            finally:
                if not self.task.cancelled() and self.task.exception() is not None:
                    self.closed = False
            if self.task.cancelled() or not self.closed:
                return None
            return self.task.result()
        finally:
            self.task = None


class StandaloneRenderer:
    def __init__(
        self,
        *,
        worker: RendererSelection,
        api: RendererSelection,
        reserved_copy_bytes: int,
    ) -> None:
        if (
            not 1 <= len(worker.descriptor) <= 16 * 1024
            or worker.descriptor != api.descriptor
            or len(worker.behavior) != 32
            or worker.behavior != api.behavior
        ):
            raise ValueError("renderer selections disagree")
        self._loop = asyncio.get_running_loop()
        self._worker = worker
        self._api = api
        self._reserved = reserved_copy_bytes
        self._active: _Exchange | None = None
        self._receipts: dict[_Role, _Receipt] = {}
        self._closing = False
        self._lost = False

    def worker(self) -> "RenderRecipient":
        return RenderRecipient(self._worker, partial(self._run, "worker"))

    def api(self) -> "RenderRecipient":
        return RenderRecipient(self._api, partial(self._run, "api"))

    def _retained(self) -> int:
        self._receipts = {
            role: item for role, item in self._receipts.items() if item.retained()
        }
        return len(self._receipts) * _DECODED_BYTES

    def _begin(
        self, role: _Role, selection: RendererSelection, receipt: _Receipt
    ) -> _Exchange:
        if (
            asyncio.get_running_loop() is not self._loop
            or self._closing
            or self._lost
            or self._active is not None
            or self._reserved - self._retained() < _TRANSPORT_BYTES + _DECODED_BYTES
            or role in self._receipts
        ):
            raise selection.refused()
        exchange = _Exchange(selection, receipt)
        self._receipts[role] = receipt
        self._active = exchange
        return exchange

    async def _run(
        self,
        role: _Role,
        receipt: _Receipt,
        template: str,
        context: JsonObject,
        deadline: float,
    ) -> str:
        selection = self._worker if role == "worker" else self._api
        try:
            exchange = self._begin(role, selection, receipt)
            try:
                prompt = await exchange.run(template, context, deadline)
            finally:
                self._lost = not exchange.settled()
                self._active = None
                exchange.finished.set_result(None)
            if (
                prompt is not None
                and receipt.open
                and not self._lost
                and not self._closing
                and not exchange.interrupted
                and self._loop.time() < deadline
            ):
                return prompt
            del prompt
        finally:
            del template, context
        raise selection.refused()

    async def shutdown(self) -> None:
        self._closing = True
        active = self._active
        interrupted = False
        if active is not None:
            active.stop()
            while not active.finished.done():
                try:
                    await asyncio.wait((active.finished,))
                except asyncio.CancelledError:
                    interrupted = True
        if interrupted:
            raise asyncio.CancelledError
        if self._lost or self._retained():
            raise ValueError("renderer release unconfirmed")


class RenderRecipient:
    def __init__(
        self,
        selection: RendererSelection,
        run: Callable[[_Receipt, str, JsonObject, float], Awaitable[str]],
    ) -> None:
        self._run = run
        self._selection = selection
        self._receipt = _Receipt()
        self._holder: asyncio.Task[object] | None = None
        self._used = False

    @property
    def behavior_sha256(self) -> str:
        return self._selection.behavior.hex()

    @contextmanager
    def receive(self) -> Generator["RenderRecipient"]:
        holder = asyncio.current_task()
        if holder is None or self._holder is not None or not self._receipt.open:
            raise self._selection.refused()
        self._holder = holder
        try:
            yield self
        finally:
            self._holder = None
            self._receipt.open = False

    async def render(
        self, template: str, context: JsonObject, *, deadline: float
    ) -> str:
        try:
            if (
                self._holder is None
                or self._holder is not asyncio.current_task()
                or self._used
                or not math.isfinite(deadline)
                or asyncio.get_running_loop().time() >= deadline
            ):
                raise self._selection.refused()
            self._used = True
            return await self._run(self._receipt, template, context, deadline)
        finally:
            del template, context
