import asyncio
import fcntl
import os
import selectors
import signal
import socket
import sys
import termios
import threading
import traceback
from asyncio.trsock import TransportSocket
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import chain
from types import FrameType
from typing import Literal, cast

import h11
from starlette.types import Receive, Scope, Send
from uvicorn.protocols.http.h11_impl import H11Protocol, RequestResponseCycle

from kora.__main__ import new_instance_id
from kora.api.exchange import COMPONENT, ApiExchange, current_exchange
from kora.api.live_response import (
    MAX_RECORD_BYTES,
    LiveResponse,
    LiveResponseInterrupted,
    LiveResponseRefusal,
)
from kora.api.serving import read_tls_context, serve_sqlite
from kora.db.connection import Database, Lifecycle, read_database_settings
from kora.observability import (
    CATALOG,
    ProcessDiagnostics,
    configure_process,
    read_logging_settings,
)

SEND_BUFFER: int = 640 * 1024
NATIVE_RECORD_BYTES: int = 384 * 1024
SECOND_RECORD: bytes = b'{"second":true}\n'
ORDINARY_BODY: bytes = b"ordinary"
DEADLINE_SECONDS: float = 15.0
IDLE_DEADLINE_SECONDS: float = 60.0
DARWIN_SO_NWRITE: int = 0x1024
Phase = Literal["userspace", "native"]
Interruption = Literal[
    "expired", "draining", "disconnected", "cancelled", "forced", "forced-thread"
]
IdleInterruption = Literal["idle-draining", "idle-disconnected"]
Case = (
    Phase | Interruption | IdleInterruption | Literal["final-draining", "unavailable"]
)
BUFFERED_HEADER: bytes = b"p" * MAX_RECORD_BYTES
UNSUBMITTED_RECORD: bytes = b'{"fixture_pre_write_marker":true}\n'


def record_of_size(size: int) -> bytes:
    return b'"' + b"x" * (size - 3) + b'"\n'


def receipt(line: str) -> None:
    os.write(1, line.encode("ascii") + b"\n")


def interrupt_from_thread(waiting: threading.Event) -> None:
    assert waiting.wait(DEADLINE_SECONDS)
    signal.pthread_kill(threading.get_ident(), signal.SIGINT)


def lower_transport(transport: asyncio.Transport) -> asyncio.Transport:
    if transport.get_extra_info("sslcontext") is None:
        return transport
    ssl_protocol: object = getattr(transport, "_ssl_protocol", None)
    lower: object = getattr(ssl_protocol, "_transport", None)
    assert isinstance(lower, asyncio.Transport)
    return lower


def native_queue(connection: TransportSocket) -> int:
    if sys.platform == "darwin":
        return connection.getsockopt(socket.SOL_SOCKET, DARWIN_SO_NWRITE)
    data = fcntl.ioctl(connection.fileno(), termios.TIOCOUTQ, bytes(4))
    return int.from_bytes(data, sys.byteorder)


@dataclass(frozen=True)
class RequestSocket:
    cycle: RequestResponseCycle
    h11: H11Protocol
    raw: asyncio.Transport
    connection: TransportSocket

    @classmethod
    def capture(cls, send: Send) -> "RequestSocket":
        cycle: object = getattr(send, "__self__", None)
        assert isinstance(cycle, RequestResponseCycle)
        transport = cycle.transport
        h11 = transport.get_protocol()
        assert isinstance(h11, H11Protocol)
        lower = lower_transport(transport)
        owner: object = lower.get_extra_info("socket")
        assert isinstance(owner, TransportSocket)
        assert transport.get_extra_info("socket") is owner
        return cls(cycle, h11, lower, owner)

    def held(self, phase: Phase) -> bool:
        upper = self.cycle.transport.get_write_buffer_size()
        lower = self.raw.get_write_buffer_size()
        if phase == "userspace":
            return lower > 0 and (self.raw is self.cycle.transport or upper == 0)
        return upper == lower == 0 and native_queue(self.connection) > 0


async def wait_for_backlog(
    original: RequestSocket,
    phase: Phase,
    write: asyncio.Task[None],
    deadline: float,
) -> None:
    loop = asyncio.get_running_loop()
    async with asyncio.timeout_at(deadline):
        while True:
            assert not write.done(), "record settled before the real queue held it"
            timers = active_pacing_timers(write)
            assert timers <= 1
            if timers == 1 and original.held(phase):
                return
            tick: asyncio.Future[None] = loop.create_future()
            timer = loop.call_later(0.005, tick.set_result, None)
            try:
                await tick
            finally:
                timer.cancel()


def active_pacing_timers(write: asyncio.Task[None]) -> int:
    loop = write.get_loop()
    scheduled = cast("list[asyncio.TimerHandle]", getattr(loop, "_scheduled", None))
    ready = cast("deque[asyncio.Handle]", getattr(loop, "_ready", None))
    count = 0
    for handle in chain(scheduled, ready):
        if isinstance(handle, asyncio.TimerHandle) and not handle.cancelled():
            callback: object = getattr(handle, "_callback", None)
            timeout: object = getattr(callback, "__self__", None)
            if (
                isinstance(timeout, asyncio.Timeout)
                and getattr(timeout, "_task", None) is write
            ):
                count += 1
    return count


class FixtureApplication:
    case: Case

    def __init__(self, diagnostics: ProcessDiagnostics, case: Case) -> None:
        self.exchange = ApiExchange(self.dispatch, diagnostics, new_instance_id)
        self.case = case
        self.original: RequestSocket | None = None
        self.saved: LiveResponse | None = None
        self.original_task: asyncio.Task[object] | None = None
        self.record_task: asyncio.Task[None] | None = None
        self.records_constructed: int = 0
        self.marker_submissions: int = 0
        self.next_occupied = asyncio.Event()
        self.drain_wait = threading.Event()
        self.interrupt_pool = ThreadPoolExecutor(max_workers=1)
        self.interrupt: Future[None] | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http" and scope.get("path") in {"/live", "/next"}:
            observed = RequestSocket.capture(send)
            if scope["path"] == "/live":
                assert self.original is None
                self.original = observed
                self.original_task = asyncio.current_task()
                observed.connection.setsockopt(
                    socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER
                )
            else:
                assert self.original is not None
                assert observed.connection is self.original.connection
                assert observed.cycle is not self.original.cycle
                assert observed.h11.cycle is observed.cycle
        if scope.get("path") == "/missing-owner":
            scope = dict(scope)
        try:
            await self.exchange(scope, receive, send)
        except (AssertionError, LiveResponseInterrupted) as error:
            if not (
                isinstance(error, LiveResponseInterrupted)
                and error.reason is LiveResponseRefusal.STALE
                and self.case in {"userspace", "native"}
                and scope.get("path") == "/live"
            ):
                traceback.print_exception(error)
            raise

    async def dispatch(self, scope: Scope, receive: Receive, send: Send) -> None:
        case = self.case
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            self.check_settled()
            await send({"type": "lifespan.shutdown.complete"})
        elif scope["path"] == "/live":
            if case in ("userspace", "native"):
                await self.live(send, case)
            elif case in ("idle-draining", "idle-disconnected"):
                await self.idle(send, case)
            elif case == "final-draining":
                await self.final(send)
            elif case == "unavailable":
                await self.unavailable(send)
            else:
                await self.interrupted(send, case)
        elif scope["path"] == "/next":
            await self.next(send)
        elif scope["path"] == "/ordinary" and case in ("userspace", "native"):
            await self.independent(send, case)
        elif scope["path"] == "/hold":
            receipt("ordinary-held")
            while (await receive())["type"] != "http.disconnect":
                continue
            receipt("ordinary-settled")
        elif scope["path"] == "/missing-owner":
            try:
                current_exchange().open_live_response()
            except LiveResponseInterrupted as error:
                reason = error.reason
            else:
                raise AssertionError("a projected scope retained the live owner")
            assert reason is LiveResponseRefusal.UNAVAILABLE
            await ordinary(send)
        else:
            await ordinary(send)

    async def live(self, send: Send, phase: Phase) -> None:
        assert self.original is not None
        live = self.saved = current_exchange().open_live_response()
        await send({"type": "http.response.start", "status": 200})
        deadline = asyncio.get_running_loop().time() + DEADLINE_SECONDS
        if phase == "userspace":
            try:
                await live.send_record(
                    record_of_size(MAX_RECORD_BYTES + 1), deadline=deadline
                )
            except LiveResponseInterrupted as error:
                reason = error.reason
            else:
                raise AssertionError("an over-limit live record was admitted")
            assert reason is LiveResponseRefusal.INVALID_RECORD
        size = MAX_RECORD_BYTES if phase == "userspace" else NATIVE_RECORD_BYTES
        record = record_of_size(size)
        self.records_constructed += 1

        async def submit() -> None:
            await live.send_record(record, deadline=deadline)

        async with asyncio.TaskGroup() as tasks:
            pending = self.record_task = tasks.create_task(submit())
            await wait_for_backlog(self.original, phase, pending, deadline)
            receipt(f"held-{phase}")
            await pending
        assert active_pacing_timers(pending) == 0
        self.records_constructed += 1
        await live.send_record(SECOND_RECORD, deadline=deadline)
        await send({"type": "http.response.body", "body": b""})
        async with asyncio.timeout_at(deadline):
            await self.next_occupied.wait()

        async def submit_retired() -> None:
            await live.send_record(SECOND_RECORD, deadline=deadline)

        if phase == "native":
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(submit_retired())
        else:
            await submit_retired()
        raise AssertionError("a completed response submitted from its original task")

    async def idle(self, send: Send, case: IdleInterruption) -> None:
        live = current_exchange().open_live_response()
        await send({"type": "http.response.start", "status": 200})
        deadline = asyncio.get_running_loop().time() + IDLE_DEADLINE_SECONDS
        waiting = asyncio.Event()
        expected = (
            LiveResponseRefusal.DRAINING
            if case == "idle-draining"
            else LiveResponseRefusal.DISCONNECTED
        )

        async def observe_interruption() -> None:
            waiting.set()
            reason = await live.wait_interrupted(deadline=deadline)
            assert reason is expected

        async with asyncio.TaskGroup() as tasks:
            pending = self.record_task = tasks.create_task(observe_interruption())
            await waiting.wait()
            assert active_pacing_timers(pending) == 1
            receipt("idle-held")
            await pending
        assert active_pacing_timers(pending) == 0
        receipt(f"idle-{expected.value}")

    async def final(self, send: Send) -> None:
        original = self.original
        assert original is not None
        current_exchange().open_live_response()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"x-fixture-pad", BUFFERED_HEADER)],
            }
        )
        original.cycle.transport.set_write_buffer_limits(high=0, low=0)
        assert original.cycle.flow.write_paused
        assert original.raw.get_write_buffer_size() > 0
        sending = asyncio.Event()

        async def finish() -> None:
            sending.set()
            try:
                await send({"type": "http.response.body", "body": b""})
            except LiveResponseInterrupted as error:
                reason = error.reason
            else:
                raise AssertionError(
                    "paused final framing returned without interruption"
                )
            assert reason is LiveResponseRefusal.DRAINING

        async with asyncio.TaskGroup() as tasks:
            pending = self.record_task = tasks.create_task(finish())
            await sending.wait()
            assert not pending.done()
            assert original.cycle.flow.write_paused
            assert not original.cycle.response_complete
            receipt("final-held")
            await pending
        assert not original.cycle.response_complete
        receipt("final-draining")

    async def unavailable(self, send: Send) -> None:
        original = self.original
        assert original is not None
        transport = original.cycle.transport
        different_receiver = asyncio.Protocol()
        transport.set_protocol(different_receiver)
        try:
            assert transport.get_protocol() is different_receiver
            try:
                current_exchange().open_live_response()
            except LiveResponseInterrupted as error:
                reason = error.reason
            else:
                raise AssertionError("a differently owned transport qualified")
            assert reason is LiveResponseRefusal.UNAVAILABLE
        finally:
            transport.set_protocol(original.h11)
        assert transport.get_protocol() is original.h11
        current_exchange().open_live_response()
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b""})
        receipt("observation-refused")

    async def interrupted(self, send: Send, case: Interruption) -> None:
        original = self.original
        assert original is not None
        live = self.saved = current_exchange().open_live_response()
        forced = case in {"forced", "forced-thread"}
        before_write = forced or case in {"expired", "draining"}
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"x-fixture-pad", BUFFERED_HEADER)]
                if before_write
                else [],
            }
        )
        if before_write and original.raw is original.cycle.transport:
            assert original.cycle.flow.write_paused
        deadline = asyncio.get_running_loop().time() + (
            1.0 if case == "expired" else DEADLINE_SECONDS
        )
        record = (
            UNSUBMITTED_RECORD if before_write else record_of_size(MAX_RECORD_BYTES)
        )
        self.records_constructed += 1
        entered = asyncio.Event()

        async def submit() -> None:
            entered.set()
            try:
                await live.send_record(record, deadline=deadline)
            except LiveResponseInterrupted as error:
                reason = error.reason
            except asyncio.CancelledError:
                receipt("interrupted-cancelled")
                raise
            else:
                raise AssertionError("the held live write completed")
            expected = "draining" if forced else case
            assert reason.value == expected
            receipt(f"interrupted-{reason.value}")

        if before_write:
            sys.setprofile(self.observe_submission)
        try:
            async with asyncio.TaskGroup() as tasks:
                pending = self.record_task = tasks.create_task(submit())
                await entered.wait()
                await wait_for_backlog(original, "userspace", pending, deadline)
                receipt("interruption-held")
                if case == "cancelled":
                    pending.cancel()
            assert active_pacing_timers(pending) == 0
        finally:
            if before_write:
                sys.setprofile(None)
        if case == "forced-thread":
            self.interrupt = self.interrupt_pool.submit(
                interrupt_from_thread, self.drain_wait
            )
            sys.setprofile(self.observe_drain_wait)

    def observe_drain_wait(self, frame: FrameType, event: str, _arg: object) -> None:
        if (
            event == "call"
            and frame.f_code is selectors.DefaultSelector.select.__code__
        ):
            timeout: object = frame.f_locals.get("timeout")
            if isinstance(timeout, (float, int)) and timeout > 0:
                sys.setprofile(None)
                self.drain_wait.set()

    def observe_submission(self, frame: FrameType, event: str, _arg: object) -> None:
        if event == "call" and frame.f_code is h11.Connection.send.__code__:
            message: object = frame.f_locals.get("event")
            if isinstance(message, h11.Data) and message.data == UNSUBMITTED_RECORD:
                self.marker_submissions += 1

    async def independent(self, send: Send, phase: Phase) -> None:
        assert self.saved is not None
        assert self.original is not None
        assert self.record_task is not None
        assert not self.record_task.done()
        assert self.records_constructed == 1
        assert self.original.held(phase)
        deadline = asyncio.get_running_loop().time() + DEADLINE_SECONDS
        try:
            await self.saved.send_record(SECOND_RECORD, deadline=deadline)
        except LiveResponseInterrupted as error:
            reason = error.reason
        else:
            raise AssertionError("a concurrent protected submission was admitted")
        assert reason is LiveResponseRefusal.BUSY
        await ordinary(send)

    async def next(self, send: Send) -> None:
        assert self.saved is not None
        deadline = asyncio.get_running_loop().time() + DEADLINE_SECONDS
        try:
            await self.saved.send_record(SECOND_RECORD, deadline=deadline)
        except LiveResponseInterrupted as error:
            reason = error.reason
        else:
            raise AssertionError("a completed request was allowed to submit")
        assert reason is LiveResponseRefusal.STALE
        assert self.original_task is not None
        self.next_occupied.set()
        await self.original_task
        receipt("stale-refused")
        await ordinary(send)

    def check_settled(self) -> None:
        if self.case in {"userspace", "native"}:
            expected = 2
        elif self.case in {
            "expired",
            "draining",
            "disconnected",
            "cancelled",
            "forced",
            "forced-thread",
        }:
            expected = 1
        else:
            expected = 0
        assert self.records_constructed == expected
        assert self.marker_submissions == 0
        assert self.original_task is not None
        assert self.original_task.done()
        if self.case == "unavailable":
            assert self.record_task is None
        else:
            assert self.record_task is not None
            assert self.record_task.done()
        assert self.original is not None
        assert self.original.connection.fileno() == -1
        assert self.original.h11.timeout_keep_alive_task is None


async def ordinary(send: Send) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-length", str(len(ORDINARY_BODY)).encode("ascii"))],
        }
    )
    await send({"type": "http.response.body", "body": ORDINARY_BODY})


def now() -> datetime:
    return datetime.now(UTC)


def main() -> int:
    port = int(sys.argv[1])
    match sys.argv[2]:
        case (
            "userspace"
            | "native"
            | "expired"
            | "draining"
            | "disconnected"
            | "cancelled"
            | "forced"
            | "forced-thread"
            | "idle-draining"
            | "idle-disconnected"
            | "final-draining"
            | "unavailable" as case
        ):
            selected: Case = case
        case _:
            raise ValueError("invalid fixture phase")
    diagnostics = configure_process(
        COMPONENT,
        read_logging_settings(os.environ, CATALOG.components()),
        new_instance_id(),
        now,
    )
    fixture = FixtureApplication(diagnostics, selected)
    settings = read_database_settings(os.environ)
    tls = read_tls_context(os.environ, port, ordinary_sqlite=True)
    databases: list[Database] = []

    def make_application(database: Database) -> FixtureApplication:
        databases.append(database)
        return fixture

    try:
        with fixture.interrupt_pool:
            result = serve_sqlite(
                settings,
                port,
                diagnostics.logger(COMPONENT),
                make_application,
                tls_context=tls,
            )
        if selected == "forced-thread":
            assert fixture.interrupt is not None
            fixture.interrupt.result()
        fixture.check_settled()
        receipt("original-settled")
        [database] = databases
        assert database.lifecycle is Lifecycle.CLOSED
        assert database.units_in_flight() == 0
        receipt("database-settled")
        return result
    finally:
        diagnostics.shutdown()


if __name__ == "__main__":
    sys.exit(main())
