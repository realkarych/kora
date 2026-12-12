import asyncio
import math
import os
import secrets
import signal
import struct
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from json.encoder import encode_basestring
from subprocess import Popen

from kora.ir.json import MAX_INTEGER_BITS, JsonObject, JsonValue

_TEMPLATE = 64 * 1024
_CONTEXT = 256 * 1024
_OUTPUT = 256 * 1024
_RESULT = struct.Struct("!BBB32s32sI6QI")
_CANDIDATE = 1
_RENDERED = 1
_NO_PHASE = 0
_POLL = 0.005
_TERM_GRACE = 0.5
_STOP_BUDGET = 2.0


class _Refused(ValueError):
    pass


class _Request:
    def __init__(self) -> None:
        self.buffer = bytearray(8 + _TEMPLATE + _CONTEXT)
        self.position = 8
        self.end = 8 + _TEMPLATE
        self.entries = 8192

    def append(self, data: bytes) -> None:
        end = self.position + len(data)
        if end > self.end:
            raise _Refused
        self.buffer[self.position : end] = data
        self.position = end

    def text(self, value: str, *, quoted: bool) -> None:
        if len(value) > self.end - self.position:
            raise _Refused
        if quoted:
            self.append(b'"')
        for index in range(0, len(value), 512):
            part = value[index : index + 512]
            if quoted:
                part = encode_basestring(part)[1:-1]
            self.append(part.encode("utf-8"))
        if quoted:
            self.append(b'"')

    def value(self, item: JsonValue, depth: int) -> None:
        if isinstance(item, (dict, list)):
            self.entries -= len(item)
            if depth > 32 or self.entries < 0:
                raise _Refused
            if isinstance(item, dict):
                self.append(b"{")
                for index, (key, member) in enumerate(dict[str, JsonValue].items(item)):
                    if index:
                        self.append(b",")
                    self.text(key, quoted=True)
                    self.append(b":")
                    self.value(member, depth + 1)
                self.append(b"}")
            else:
                self.append(b"[")
                for index, element in enumerate(item):
                    if index:
                        self.append(b",")
                    self.value(element, depth + 1)
                self.append(b"]")
        elif isinstance(item, str):
            self.text(item, quoted=True)
        elif item is None:
            self.append(b"null")
        elif isinstance(item, bool):
            self.append(b"true" if item else b"false")
        elif isinstance(item, int):
            if item.bit_length() > MAX_INTEGER_BITS:
                raise _Refused
            self.append(str(item).encode("ascii"))
        elif math.isfinite(item):
            self.append(repr(item).encode("ascii"))
        else:
            raise _Refused

    def encode(self, template: str, context: JsonObject) -> memoryview:
        if (
            context.keys() != {"inputs", "params"}
            or context["inputs"] != {}
            or not isinstance(context["params"], dict)
        ):
            raise _Refused
        self.text(template, quoted=False)
        size = self.position - 8
        self.end = self.position + _CONTEXT
        self.value(context, 1)
        struct.pack_into("!II", self.buffer, 0, self.position - 4, size)
        return memoryview(self.buffer)[: self.position]


@dataclass(frozen=True, slots=True, repr=False)
class RendererChild:
    process: Popen[bytes]
    observe: Callable[[int], Awaitable[bytes]]


@dataclass(slots=True, repr=False)
class RenderInvocation:
    deadline: float
    nonce: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    _stop: float | None = field(default=None, init=False)
    closing: bool = field(default=False, init=False)
    held: bool = field(default=False, init=False)
    observation: asyncio.Future[bytes] | None = field(default=None, init=False)

    @property
    def settlement_deadline(self) -> float | None:
        return None if self._stop is None else self._stop + _STOP_BUDGET

    def require_live(self) -> None:
        if self._stop is not None or asyncio.get_running_loop().time() >= self.deadline:
            raise _Refused

    def stop(self) -> float:
        if self._stop is None:
            self._stop = min(self.deadline, asyncio.get_running_loop().time())
        return self._stop


RendererAdmission = Callable[
    [RenderInvocation], AbstractAsyncContextManager[RendererChild]
]


async def _ready(fd: int, *, write: bool) -> None:
    loop = asyncio.get_running_loop()
    event = asyncio.Event()
    add = loop.add_writer if write else loop.add_reader
    remove = loop.remove_writer if write else loop.remove_reader
    add(fd, event.set)
    try:
        await event.wait()
    finally:
        remove(fd)


async def _write(fd: int, frame: memoryview, job: RenderInvocation) -> None:
    while frame:
        job.require_live()
        try:
            sent = os.write(fd, frame)
        except BlockingIOError:
            await _ready(fd, write=True)
        else:
            if sent <= 0:
                raise _Refused
            frame = frame[sent:]


async def _read(fd: int, count: int, job: RenderInvocation) -> bytearray:
    data = bytearray(count)
    offset = 0
    while offset < count:
        job.require_live()
        try:
            chunk = os.read(fd, min(count - offset, 4096))
        except BlockingIOError:
            await _ready(fd, write=False)
        else:
            if not chunk:
                raise _Refused
            data[offset : offset + len(chunk)] = chunk
            offset += len(chunk)
    return data


async def _result(fd: int, pin: bytes, job: RenderInvocation) -> str:
    size = int.from_bytes(await _read(fd, 4, job), "big")
    count = size - _RESULT.size
    if not 0 <= count <= _OUTPUT:
        raise _Refused
    expected = _RESULT.pack(
        _CANDIDATE,
        _RENDERED,
        _NO_PHASE,
        job.nonce,
        pin,
        os.sysconf("SC_PAGESIZE"),
        0,
        0,
        0,
        0,
        0,
        0,
        count,
    )
    if bytes(await _read(fd, _RESULT.size, job)) != expected:
        raise _Refused
    payload = await _read(fd, count, job)
    while True:
        job.require_live()
        try:
            if os.read(fd, 1):
                raise _Refused
        except BlockingIOError:
            await _ready(fd, write=False)
        else:
            return payload.decode("utf-8")


def _status(process: Popen[bytes]) -> int | None:
    if process.returncode is not None:
        raise _Refused
    pid, status = os.waitpid(process.pid, os.WNOHANG | os.WUNTRACED)
    if pid == 0:
        return None
    if not os.WIFSTOPPED(status):
        process.returncode = os.waitstatus_to_exitcode(status)
    return status


def _quiet(fd: int) -> None:
    try:
        os.read(fd, 1)
    except BlockingIOError:
        return
    raise _Refused


async def _resume(
    child: RendererChild, output: int, pin: bytes, job: RenderInvocation
) -> None:
    process = child.process
    while True:
        job.require_live()
        _quiet(output)
        status = _status(process)
        if status is not None:
            break
        await asyncio.sleep(_POLL)
    if not os.WIFSTOPPED(status) or os.WSTOPSIG(status) != signal.SIGSTOP:
        raise _Refused
    _quiet(output)
    job.observation = asyncio.ensure_future(child.observe(process.pid))
    if await asyncio.shield(job.observation) != pin:
        raise _Refused
    job.observation = None
    job.require_live()
    _quiet(output)
    os.kill(process.pid, signal.SIGCONT)


async def _exchange(
    child: RendererChild, frame: memoryview, pin: bytes, job: RenderInvocation
) -> str:
    process = child.process
    source, sink = process.stdout, process.stdin
    if source is None or sink is None or process.stderr is not None:
        raise _Refused
    output = source.fileno()
    os.set_blocking(output, False)
    os.set_blocking(sink.fileno(), False)
    await _resume(child, output, pin, job)
    await _write(sink.fileno(), frame, job)
    sink.close()
    await _resume(child, output, pin, job)
    result = await _result(output, pin, job)
    while _status(process) is None:
        job.require_live()
        await asyncio.sleep(_POLL)
    if process.returncode != 0:
        raise _Refused
    job.require_live()
    return result


def _close_pipes(process: Popen[bytes]) -> None:
    failed = False
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                failed = True
    if failed:
        raise _Refused


async def _stop_child(process: Popen[bytes], job: RenderInvocation) -> None:
    grace = job.stop() + _TERM_GRACE
    sent: signal.Signals | None = None
    while process.returncode is None:
        if job.observation is None or job.observation.done():
            _status(process)
        if process.returncode is not None:
            break
        required = (
            signal.SIGKILL
            if asyncio.get_running_loop().time() >= grace
            else signal.SIGTERM
        )
        if sent != required:
            try:
                os.kill(process.pid, required)
            except ProcessLookupError:
                if job.observation is not None:
                    await asyncio.wait((job.observation,))
                _status(process)
                if process.returncode is None:
                    raise
                return
            sent = required
            if sent == signal.SIGKILL and job.observation is not None:
                await asyncio.wait((job.observation,))
        await asyncio.sleep(_POLL)


async def _retire(process: Popen[bytes], job: RenderInvocation) -> None:
    observation = job.observation
    if observation is not None:
        observation.cancel()
    try:
        if process.returncode is None:
            await _stop_child(process, job)
    finally:
        if observation is not None:
            await asyncio.gather(observation, return_exceptions=True)
            job.observation = None


async def _operation(
    job: RenderInvocation, frame: memoryview, pin: bytes, admit: RendererAdmission
) -> str | None:
    result = None
    settled = False
    try:
        job.require_live()
        async with admit(job) as child:
            job.held = True
            try:
                result = await _exchange(child, frame, pin, job)
            except (OSError, ValueError, MemoryError, asyncio.CancelledError):
                job.stop()
            finally:
                job.closing = True
                try:
                    _close_pipes(child.process)
                finally:
                    await _retire(child.process, job)
                settled = True
        if not settled:
            return None
        job.held = False
        job.require_live()
    except (OSError, ValueError):
        return None
    return result


async def _interrupt(
    job: RenderInvocation, operation: asyncio.Task[str | None]
) -> None:
    job.stop()
    if not job.closing:
        operation.cancel()
    interrupted = False
    try:
        while not operation.done():
            try:
                await asyncio.wait((operation,))
            except asyncio.CancelledError:
                interrupted = True
        if not operation.cancelled():
            operation.result()
        if interrupted:
            raise asyncio.CancelledError
    finally:
        del operation


async def _run(
    job: RenderInvocation, frame: memoryview, pin: bytes, admit: RendererAdmission
) -> str | None:
    operation = asyncio.create_task(_operation(job, frame, pin, admit))
    try:
        try:
            async with asyncio.timeout_at(job.deadline):
                return await asyncio.shield(operation)
        finally:
            if not operation.done():
                await _interrupt(job, operation)
    finally:
        del operation


class FirstRequestRenderer:
    def __init__(
        self,
        behavior: bytes,
        *,
        admit: RendererAdmission,
        refused: Callable[[], ValueError],
    ) -> None:
        if len(behavior) != 32:
            raise refused()
        self._pin = behavior
        self._admit = admit
        self._refused = refused
        self._busy = False

    @property
    def behavior_sha256(self) -> str:
        return self._pin.hex()

    async def render(
        self, template: str, context: JsonObject, *, deadline: float
    ) -> str:
        job = None
        try:
            if self._busy or not math.isfinite(deadline):
                raise _Refused
            job = RenderInvocation(deadline)
            self._busy = True
            job.require_live()
            with _Request().encode(template, context) as frame:
                job.require_live()
                result = await _run(job, frame, self._pin, self._admit)
            job.require_live()
            if result is not None:
                return result
        except (OSError, ValueError, MemoryError):
            result = None
        finally:
            del template, context
            if job is not None:
                end = job.settlement_deadline
                self._busy = (
                    job.held
                    or end is not None
                    and asyncio.get_running_loop().time() >= end
                )
        raise self._refused()
