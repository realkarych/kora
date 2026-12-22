import asyncio
import threading
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Self, TypeVar

from anyio import CancelScope, move_on_after

from kora.api.graph_deployment import (
    DeploymentPreparation,
    DeploymentRefusal,
    prepare_graph_deployment,
)
from kora.api.graph_preparation_completion import PreparationDelivery, start_preparation
from kora.cel_eval.thread import EvaluationThread, Evaluator
from kora.engine.graph_command_manifests import GraphDeploymentSelectors
from kora.engine.graph_output_policy import OutputPublicationBinding
from kora.engine.graph_parameter_evaluation import ParameterPublicationBinding
from kora.ir.agent_secrets import NamespaceSecretPolicy
from kora.ir.deployment_checks import DeploymentSelection
from kora.ir.json import JsonObject
from kora.protocols.time import Clock

THREAD_NAME = "kora-deploy-preparation"
MAX_READ_WAITERS = 4
WRITE_RETRY_SECONDS = 0.05
T = TypeVar("T")


class PreparationThread:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._serve, name=THREAD_NAME)

    def _serve(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        finally:
            self.loop.close()

    def start(self) -> None:
        self.thread.start()

    async def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        await asyncio.to_thread(self.thread.join)


class PreparationReservation:
    def __init__(
        self,
        worker: PreparationThread,
        evaluator: Evaluator,
        release: Callable[[], None],
    ) -> None:
        self._worker = worker
        self._evaluator = evaluator
        self._release = release
        self._running = 0
        self._closed = False

    def _settled(self) -> None:
        self._running -= 1
        if self._closed and self._running == 0:
            self._release()

    def close(self) -> None:
        self._closed = True
        if self._running == 0:
            self._release()

    async def run(self, work: Callable[[Evaluator], Coroutine[None, None, T]]) -> T:
        if self._closed:
            raise RuntimeError("The preparation reservation is closed.")
        delivery = PreparationDelivery[T](self._settled)
        self._running += 1
        self._worker.loop.call_soon_threadsafe(
            start_preparation, work, self._evaluator, delivery
        )
        del work
        try:
            await asyncio.shield(delivery.ready)
            return delivery.take()
        finally:
            delivery.abandon()


class DeploymentPreparer:
    def __init__(
        self,
        clock: Clock,
        owner: EvaluationThread | None = None,
        *,
        binding: OutputPublicationBinding,
        parameter_binding: ParameterPublicationBinding,
    ) -> None:
        self._clock = clock
        self._binding = binding
        self._parameter_binding = parameter_binding
        self._owner = owner
        self._slot = asyncio.Semaphore(1)
        self._read_turn = asyncio.Lock()
        self._write_retry: asyncio.Event | None = None
        self._read_waiters: set[CancelScope] = set()
        self._worker: PreparationThread | None = None
        self._evaluator: Evaluator | None = None

    @property
    def busy(self) -> bool:
        return self._slot.locked()

    @property
    def _has_readers(self) -> bool:
        return self._read_turn.locked() or bool(self._read_waiters)

    @property
    def read_would_wait(self) -> bool:
        return self.busy or self._has_readers

    def write_busy(self) -> bool:
        if not self.busy:
            return False
        if self._has_readers and self._write_retry is None:
            self._write_retry = asyncio.Event()
        return True

    @property
    def waiting_reads(self) -> int:
        return len(self._read_waiters)

    async def _open(self) -> Evaluator:
        return Evaluator(self._clock.now, self._owner)

    async def __aenter__(self) -> Self:
        worker = PreparationThread()
        worker.start()
        opened = False
        try:
            self._evaluator = await asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(self._open(), worker.loop)
            )
            opened = True
        finally:
            if not opened:
                await worker.stop()
        self._worker = worker
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        worker, self._worker = self._worker, None
        evaluator, self._evaluator = self._evaluator, None
        if worker is None:
            return
        for waiter in self._read_waiters:
            waiter.cancel()
        try:
            async with self.hold():
                if evaluator is not None:
                    await asyncio.wrap_future(
                        asyncio.run_coroutine_threadsafe(evaluator.close(), worker.loop)
                    )
        finally:
            await worker.stop()

    @asynccontextmanager
    async def hold(self) -> AsyncGenerator[None]:
        async with self._slot:
            yield

    def _release_read(self) -> None:
        self._slot.release()
        self._read_turn.release()
        if not self._has_readers:
            self._write_retry = None

    async def _take_read_turn(self) -> None:
        await self._read_turn.acquire()
        try:
            await self._slot.acquire()
            if (retry := self._write_retry) is not None:
                self._slot.release()
                with move_on_after(WRITE_RETRY_SECONDS):
                    await retry.wait()
                if self._write_retry is retry:
                    self._write_retry = None
                await self._slot.acquire()
        except asyncio.CancelledError:
            self._read_turn.release()
            raise

    async def _acquire_read(self, deadline: float) -> bool:
        if self.waiting_reads >= MAX_READ_WAITERS:
            return False
        with CancelScope(deadline=deadline) as waiter:
            self._read_waiters.add(waiter)
            try:
                await self._take_read_turn()
            finally:
                self._read_waiters.remove(waiter)
                if not self._has_readers:
                    self._write_retry = None
        if waiter.cancelled_caught:
            return False
        if self._worker is None or asyncio.get_running_loop().time() >= deadline:
            self._release_read()
            return False
        return True

    @asynccontextmanager
    async def reserve(
        self, *, read_deadline: float | None = None
    ) -> AsyncGenerator[PreparationReservation | None]:
        worker, evaluator = self._worker, self._evaluator
        if worker is None or evaluator is None:
            if read_deadline is not None:
                yield None
                return
            raise RuntimeError("The deployment preparer is not open.")
        if read_deadline is None:
            if self.write_busy():
                yield None
                return
            await self._slot.acquire()
            if self._write_retry is not None:
                self._write_retry.set()
                self._write_retry = None
        elif not await self._acquire_read(read_deadline):
            yield None
            return
        release = self._slot.release if read_deadline is None else self._release_read
        reservation = PreparationReservation(worker, evaluator, release)
        try:
            yield reservation
        finally:
            reservation.close()

    async def prepare(
        self,
        ir: JsonObject,
        selectors: GraphDeploymentSelectors,
        selection: DeploymentSelection,
        policy: NamespaceSecretPolicy,
    ) -> DeploymentPreparation:
        async with self.reserve() as reservation:
            if reservation is None:
                return DeploymentRefusal.BUSY
            return await reservation.run(
                lambda evaluator: prepare_graph_deployment(
                    ir,
                    selectors,
                    selection,
                    policy,
                    evaluator,
                    binding=self._binding,
                    parameter_binding=self._parameter_binding,
                )
            )
