import asyncio
import os
import signal
import stat
import sys
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, ClassVar, Final, Self

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp import ClientSession, types
from mcp.shared.exceptions import MCPError
from mcp.shared.message import SessionMessage
from pydantic import ValidationError

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.plugins.harness.pi.installation import PiInstallation
from kora.plugins.harness.pi.mcp_witness_call import MCP_WITNESS_TOOL, McpWitnessRefused
from kora.protocols.common import FileStopBinding
from kora.protocols.time import Clock
from kora.runner.channels import ChannelError, wait_future
from kora.runner.native_io import observed
from tests.plugins.runtime.local.mcp_witness_peer import (
    LINE_LIMIT,
    MODE,
    RESULT,
    definition,
)

_PROTOCOL: Final[str] = "2025-11-25"
_METHODS: Final = (
    "initialize",
    "notifications/initialized",
    "tools/list",
    "tools/call",
)
_RECEIPTS: Final = (b"SX", b"SCEX", b"SCEDX")
_ATOMIC_BYTES: Final[int] = 512
_SECOND: Final[int] = 1_000_000_000
_CLEANUP_NS: Final[int] = 7 * _SECOND


def _probe_result(is_error: bool) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=RESULT)], is_error=is_error
    )


def parse_mcp_response(
    data: bytes, pending: types.RequestId, method: str
) -> SessionMessage:
    raw = decode_strict_json(data, LINE_LIMIT, 16)
    if (
        not isinstance(raw, dict)
        or set(raw) != {"jsonrpc", "id", "result"}
        or raw["jsonrpc"] != "2.0"
        or type(raw["id"]) is not type(pending)
        or raw["id"] != pending
    ):
        raise McpWitnessRefused()
    result = raw["result"]
    if not isinstance(result, dict):
        raise McpWitnessRefused()
    if method == "tools/list":
        expected: JsonObject = {
            "tools": [
                definition().model_dump(mode="json", by_alias=True, exclude_unset=True)
            ]
        }
        if canonical_bytes(result) != canonical_bytes(expected):
            raise McpWitnessRefused()
    if method == "tools/call":
        error = result.get("isError")
        if type(error) is not bool or result != _probe_result(error).model_dump(
            mode="json", by_alias=True, exclude_unset=True
        ):
            raise McpWitnessRefused()
    return SessionMessage(
        types.jsonrpc_message_adapter.validate_python(raw, by_name=False)
    )


@dataclass
class McpLaunchBarrier:
    started: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    process: asyncio.subprocess.Process | None = None
    exited: asyncio.Task[int] | None = None
    receipts_drained: asyncio.Task[None] | None = None


class _ReceiptProtocol(asyncio.StreamReaderProtocol):
    def __init__(self, reader: asyncio.StreamReader) -> None:
        super().__init__(reader)
        self.closed = asyncio.Event()

    def connection_lost(self, exc: Exception | None) -> None:
        try:
            super().connection_lost(exc)
        finally:
            self.closed.set()


class _Stdin:
    def __init__(
        self,
        descriptor: int,
        current: Callable[[], None],
        hold: bool,
        boundary: asyncio.Event,
    ) -> None:
        self.descriptor: int | None = descriptor
        self._current = current
        self._hold = hold
        self.waiting = boundary
        self.advance = asyncio.Event()
        self.written: list[str] = []
        self.pending: types.RequestId | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    async def aclose(self) -> None:
        self.close()

    def close(self) -> None:
        descriptor, self.descriptor = self.descriptor, None
        if descriptor is not None:
            os.close(descriptor)

    async def send(self, item: SessionMessage) -> None:
        message = item.message
        if not isinstance(message, types.JSONRPCRequest | types.JSONRPCNotification):
            raise McpWitnessRefused()
        method = message.method
        if method == "notifications/cancelled":
            return
        self._current()
        if (
            len(self.written) >= len(_METHODS)
            or method != _METHODS[len(self.written)]
            or self.pending is not None
        ):
            raise McpWitnessRefused()
        payload = (
            message.model_dump_json(by_alias=True, exclude_unset=True).encode() + b"\n"
        )
        if len(payload) > LINE_LIMIT:
            raise McpWitnessRefused()
        if method == "tools/call":
            if (
                not isinstance(message, types.JSONRPCRequest)
                or message.params != {"name": MCP_WITNESS_TOOL, "arguments": {}}
                or len(payload) > _ATOMIC_BYTES
            ):
                raise McpWitnessRefused()
            self.waiting.set()
            if self._hold:
                await self.advance.wait()
        self._current()
        descriptor = self.descriptor
        if descriptor is None or os.write(descriptor, payload) != len(payload):
            raise McpWitnessRefused()
        self.written.append(method)
        if isinstance(message, types.JSONRPCRequest):
            self.pending = message.id


async def _discard(reader: asyncio.StreamReader) -> None:
    while await reader.read(LINE_LIMIT):
        pass


def _interpreter_stamp(path: Path) -> tuple[int, ...]:
    entry = path.stat()
    if (
        not path.is_absolute()
        or path.parent.parent != Path(sys.prefix)
        or not stat.S_ISREG(entry.st_mode)
        or not entry.st_mode & stat.S_IXUSR
        or entry.st_mode & (stat.S_IWGRP | stat.S_IWOTH | stat.S_ISUID | stat.S_ISGID)
    ):
        raise McpWitnessRefused()
    return (
        entry.st_dev,
        entry.st_ino,
        entry.st_size,
        entry.st_mtime_ns,
        entry.st_ctime_ns,
    )


class McpWitnessPeer:
    _unresolved: ClassVar["McpWitnessPeer | None"] = None

    def __init__(
        self,
        installation: PiInstallation,
        directory: Path,
        clock: Clock,
        mode: MODE,
        *,
        hold_write: bool = False,
        launch_barrier: McpLaunchBarrier | None = None,
    ) -> None:
        previous = McpWitnessPeer._unresolved
        if previous is not None:
            cleanup = previous._settlement
            if (
                cleanup is None
                or not cleanup.done()
                or cleanup.cancelled()
                or cleanup.exception() is not None
            ):
                raise McpWitnessRefused()
            McpWitnessPeer._unresolved = None
        if installation.witness_digest is None or directory.is_relative_to(
            installation.root
        ):
            raise McpWitnessRefused()
        directory.mkdir(mode=0o700)
        self._directory = directory
        self._executable = Path(sys.executable)
        self._executable_stamp = _interpreter_stamp(self._executable)
        self._installation = installation
        self._clock = clock
        self._mode = mode
        self._hold_write = hold_write
        self._launch_barrier = launch_barrier
        self._entered = False
        self._stopped = False
        self._start: asyncio.Task[None] | None = None
        self._barrier: int | None = None
        self._tasks: list[asyncio.Task[object]] = []
        self._receipt_file: BinaryIO | None = None
        self._receipt_transport: (
            tuple[asyncio.BaseTransport, _ReceiptProtocol] | None
        ) = None
        self._receipt_reader: asyncio.StreamReader | None = None
        self._stdout: asyncio.StreamReader | None = None
        self._stderr: asyncio.StreamReader | None = None
        self._settlement: asyncio.Task[None] | None = None
        self._session_closed = asyncio.Event()
        self._session_closed.set()
        self.process: asyncio.subprocess.Process | None = None
        self.stdin: _Stdin | None = None
        self.receipt = b""
        self.handler_entered = asyncio.Event()
        self.exit_held = asyncio.Event()
        self.call_boundary = asyncio.Event()
        self.result_observed = asyncio.Event()
        self.initialized = False
        self.listed = False
        self.error_result = False
        self.invalid_stdio = False
        self.invalid_receipt = False

    def stop(self) -> None:
        self._stopped = True
        if self.stdin is not None:
            self.stdin.close()

    def _clear_barrier(self) -> None:
        barrier, self._barrier = self._barrier, None
        if barrier is not None:
            os.close(barrier)

    def release_barrier(self) -> None:
        barrier = self._barrier
        assert barrier is not None
        assert self.exit_held.is_set()
        assert os.write(barrier, b"R") == 1
        self._clear_barrier()

    def resume_write(self) -> None:
        assert self.stdin is not None
        self.stdin.advance.set()

    async def _relay_stdout(
        self,
        stdout: asyncio.StreamReader,
        send: MemoryObjectSendStream[SessionMessage | Exception],
        stdin: _Stdin,
    ) -> None:
        async with send:
            try:
                while True:
                    data = await stdout.readuntil(b"\n")
                    if stdin.pending is None:
                        raise McpWitnessRefused()
                    response = parse_mcp_response(
                        data, stdin.pending, stdin.written[-1]
                    )
                    stdin.pending = None
                    await send.send(response)
            except asyncio.IncompleteReadError as error:
                self.invalid_stdio = bool(error.partial)
            except (asyncio.LimitOverrunError, ValidationError, McpWitnessRefused):
                self.invalid_stdio = True
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                self.invalid_stdio = not self._stopped
        await _discard(stdout)

    async def _read_receipts(self, reader: asyncio.StreamReader) -> None:
        while mark := await reader.read(1):
            prefix = self.receipt + mark
            if not any(receipt.startswith(prefix) for receipt in _RECEIPTS):
                self.invalid_receipt = True
                await _discard(reader)
                return
            self.receipt = prefix
            if mark == b"E":
                self.handler_entered.set()
            elif mark == b"D":
                self.exit_held.set()

    async def _launch(
        self,
        cutoff_ns: int,
        current: Callable[[], None],
        send: MemoryObjectSendStream[SessionMessage | Exception],
    ) -> None:
        def require_live_peer() -> None:
            current()
            if self.process is None or self.process.returncode is not None:
                raise McpWitnessRefused()

        with ExitStack() as local:
            read, write = os.pipe()
            local.callback(os.close, read)
            self.stdin = stdin = _Stdin(
                write, require_live_peer, self._hold_write, self.call_boundary
            )
            os.set_blocking(write, False)
            receipt_read, receipt_write = os.pipe()
            local.callback(os.close, receipt_write)
            receipt = os.fdopen(receipt_read, "rb", buffering=0)
            self._receipt_file = receipt
            barrier_read = -1
            passed = [receipt_write]
            if self._mode == "hold":
                barrier_read, self._barrier = os.pipe()
                passed.append(barrier_read)
                local.callback(os.close, barrier_read)
            loop = asyncio.get_running_loop()
            receipt_reader = asyncio.StreamReader(limit=LINE_LIMIT - 1)
            self._receipt_reader = receipt_reader
            protocol = _ReceiptProtocol(receipt_reader)
            transport, _ = await loop.connect_read_pipe(lambda: protocol, receipt)
            self._receipt_transport = transport, protocol
            current()
            peer = self._installation.recheck_mcp_peer(cutoff_ns, self._clock)
            if _interpreter_stamp(self._executable) != self._executable_stamp:
                raise McpWitnessRefused()
            current()
            process = await asyncio.create_subprocess_exec(
                str(self._executable),
                "-I",
                "-B",
                str(peer),
                self._mode,
                str(receipt_write),
                str(barrier_read),
                stdin=read,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._directory,
                env={"HOME": str(self._directory), "TMPDIR": str(self._directory)},
                pass_fds=tuple(passed),
                limit=LINE_LIMIT - 1,
            )
        exited = asyncio.create_task(process.wait())
        receipts_drained = asyncio.create_task(self._read_receipts(receipt_reader))
        self._tasks.extend((exited, receipts_drained))
        if self._launch_barrier is not None:
            self._launch_barrier.process = process
            self._launch_barrier.exited = exited
            self._launch_barrier.receipts_drained = receipts_drained
            self._launch_barrier.started.set()
            await self._launch_barrier.release.wait()
        self.process = process
        self._stdout, self._stderr = process.stdout, process.stderr
        assert process.stdout is not None
        assert process.stderr is not None
        self._tasks.append(
            asyncio.create_task(self._relay_stdout(process.stdout, send, stdin))
        )
        self._tasks.append(asyncio.create_task(_discard(process.stderr)))

    async def _exchange(
        self,
        receive: MemoryObjectReceiveStream[SessionMessage | Exception],
        current: Callable[[], None],
    ) -> None:
        assert self.stdin is not None
        self._session_closed.clear()
        try:
            async with ClientSession(receive, self.stdin) as client:
                current()
                initialized = await client.initialize()
                current()
                if initialized.protocol_version != _PROTOCOL:
                    raise McpWitnessRefused()
                self.initialized = True
                listed = await client.list_tools()
                current()
                if listed.tools != [definition()] or listed.next_cursor is not None:
                    raise McpWitnessRefused()
                self.listed = True
                result = await client.call_tool(MCP_WITNESS_TOOL, {})
                current()
                self.error_result = result == _probe_result(True)
                if result != _probe_result(False):
                    raise McpWitnessRefused()
                self.result_observed.set()
        except* (MCPError, McpWitnessRefused, OSError, RuntimeError, ValidationError):
            raise McpWitnessRefused() from None
        finally:
            self._session_closed.set()

    async def _wait_tasks(self, timeout: float) -> bool:
        if not self._tasks:
            return True
        _, pending = await asyncio.wait(self._tasks, timeout=timeout)
        return not pending

    @property
    def settled(self) -> bool:
        process = self.process
        return (
            process is not None
            and process.returncode is not None
            and self._session_closed.is_set()
            and len(self._tasks) == 4
            and all(
                task.done() and not task.cancelled() and task.exception() is None
                for task in self._tasks
            )
            and self.stdin is not None
            and self.stdin.descriptor is None
            and self._barrier is None
            and all(
                stream is not None and stream.at_eof()
                for stream in (self._stdout, self._stderr, self._receipt_reader)
            )
        )

    def assert_reaped(self) -> None:
        assert self.settled
        assert self._settlement is not None
        assert self._settlement.done()
        assert self._settlement.result() is None
        assert self._receipt_file is not None
        assert self._receipt_file.closed
        assert self.process is not None
        try:
            os.waitpid(self.process.pid, os.WNOHANG)
        except ChildProcessError:
            return
        raise AssertionError("the original MCP child was not already reaped")

    async def _cleanup(self) -> None:
        try:
            if self._start is not None:
                await observed(self._start)
            self.stop()
            self._clear_barrier()
            process = self.process
            if process is not None and not await self._wait_tasks(1):
                for escalation, budget in ((signal.SIGTERM, 2), (signal.SIGKILL, 3)):
                    if process.returncode is None:
                        try:
                            process.send_signal(escalation)
                        except ProcessLookupError:
                            pass
                    if await self._wait_tasks(budget):
                        break
                else:
                    raise McpWitnessRefused()
            await self._session_closed.wait()
            if process is not None and not self.settled:
                raise McpWitnessRefused()
        finally:
            if self._receipt_transport is not None:
                transport, protocol = self._receipt_transport
                transport.close()
                await protocol.closed.wait()
            elif self._receipt_file is not None:
                self._receipt_file.close()

    async def close(self, deadline_ns: int | None = None) -> None:
        self.stop()
        self._clear_barrier()
        if self._settlement is None:
            self._settlement = asyncio.create_task(self._cleanup())
        cutoff = (
            self._clock.monotonic_ns() + _CLEANUP_NS
            if deadline_ns is None
            else deadline_ns
        )
        try:
            await wait_future(self._settlement, cutoff, self._clock)
        except (ChannelError, McpWitnessRefused, OSError):
            McpWitnessPeer._unresolved = self
            raise McpWitnessRefused() from None
        except asyncio.CancelledError:
            McpWitnessPeer._unresolved = self
            raise
        else:
            if McpWitnessPeer._unresolved is self:
                McpWitnessPeer._unresolved = None

    async def dispatch(
        self,
        cutoff_ns: int,
        current: Callable[[], bool],
        bind_stop: FileStopBinding,
    ) -> str:
        def remaining() -> float:
            value = (cutoff_ns - self._clock.monotonic_ns()) / _SECOND
            if value <= 0 or self._stopped or not current():
                raise McpWitnessRefused()
            return value

        def require_current() -> None:
            remaining()

        if self._entered:
            raise McpWitnessRefused()
        self._entered = True
        release = bind_stop(self.stop)
        send, receive = anyio.create_memory_object_stream[SessionMessage | Exception](0)
        try:
            async with asyncio.timeout(remaining()):
                self._start = asyncio.create_task(
                    self._launch(cutoff_ns, require_current, send)
                )
                await asyncio.shield(self._start)
                require_current()
                await self._exchange(receive, require_current)
                wait = await self._wait_tasks(remaining())
                if (
                    not wait
                    or not self.settled
                    or self.process is None
                    or self.process.returncode != 0
                    or self.invalid_stdio
                    or self.invalid_receipt
                    or self.receipt != (b"SCEDX" if self._mode == "hold" else b"SCEX")
                ):
                    raise McpWitnessRefused()
                require_current()
                return RESULT
        except (OSError, TimeoutError, ValueError):
            raise McpWitnessRefused() from None
        finally:
            self.stop()
            release()
            receive.close()
            closing = asyncio.create_task(self.close())
            cancelled = await observed(closing)
            try:
                closing.result()
            finally:
                send.close()
            if cancelled:
                raise asyncio.CancelledError
