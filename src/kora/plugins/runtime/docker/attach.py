import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Final

from kora.plugins.harness.trace_capture import observe_stdout
from kora.plugins.runtime.docker.engine import ENGINE_API_VERSION, validate_container_id
from kora.runner.native_io import observed
from kora.runner.process_stdio import StdioReader

_HEADER_LIMIT: Final = 8192
_MAX_FRAMES: Final = 65_536
_MAX_STDOUT: Final = 16 * 1024 * 1024
_MAX_STDERR: Final = 1024 * 1024
_CONTENT_TYPE: Final = b"application/vnd.docker.multiplexed-stream"


class AttachError(OSError):
    def __init__(self) -> None:
        super().__init__("Docker attach stream refused")


@dataclass(slots=True, repr=False)
class DockerStreams:
    stdin: asyncio.StreamWriter
    stdout: StdioReader = field(default_factory=lambda: StdioReader(limit=2**21))
    stderr: bytearray = field(default_factory=bytearray)
    stdout_log: bytearray = field(default_factory=bytearray)


async def _handshake(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, container: str
) -> None:
    path = f"/{ENGINE_API_VERSION}/containers/{container}/attach"
    writer.write(
        (
            f"POST {path}?stream=1&stdin=1&stdout=1&stderr=1 HTTP/1.1\r\n"
            "Host: localhost\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n"
            "Content-Length: 0\r\n\r\n"
        ).encode("ascii")
    )
    await writer.drain()
    header = await reader.readuntil(b"\r\n\r\n")
    lines = header[:-4].split(b"\r\n")
    if not lines[0].startswith(b"HTTP/1.1 101 "):
        raise AttachError()
    headers: dict[bytes, bytes] = {}
    for line in lines[1:]:
        key, sep, value = line.partition(b":")
        key = key.lower()
        if (
            not sep
            or not key
            or not key.replace(b"-", b"").isalnum()
            or key in headers
            or key in (b"transfer-encoding", b"content-length")
        ):
            raise AttachError()
        headers[key] = value.strip().lower()
    if (
        headers.get(b"connection") != b"upgrade"
        or headers.get(b"upgrade") != b"tcp"
        or headers.get(b"content-type") != _CONTENT_TYPE
    ):
        raise AttachError()


async def _pump(reader: asyncio.StreamReader, streams: DockerStreams) -> None:
    try:
        for index in range(_MAX_FRAMES + 1):
            first = await reader.read(1)
            if not first:
                streams.stdout.feed_eof()
                return
            header = await reader.readexactly(7)
            length = int.from_bytes(header[3:], "big")
            if (
                index == _MAX_FRAMES
                or first not in (b"\x01", b"\x02")
                or header[:3] != bytes(3)
                or length <= 0
            ):
                raise AttachError()
            if first == b"\x01":
                if length > _MAX_STDOUT - streams.stdout.received:
                    raise AttachError()
                chunk = await reader.readexactly(length)
                streams.stdout_log.extend(chunk)
                observe_stdout(chunk, attached=True)
                streams.stdout.feed_data(chunk)
            else:
                if length > _MAX_STDERR - len(streams.stderr):
                    raise AttachError()
                streams.stderr.extend(await reader.readexactly(length))
        raise AttachError()
    except (OSError, asyncio.IncompleteReadError):
        streams.stdout.set_exception(AttachError())
        raise AttachError() from None


@asynccontextmanager
async def attach(
    socket_path: str, container_id: str, *, deadline: float
) -> AsyncGenerator[DockerStreams, None]:
    """Attach a single private, non-TTY session before starting a Docker container."""
    container = validate_container_id(container_id)
    async with asyncio.timeout_at(deadline):
        try:
            reader, writer = await asyncio.open_unix_connection(
                socket_path, limit=_HEADER_LIMIT
            )
        except OSError:
            raise AttachError() from None
        try:
            try:
                await _handshake(reader, writer, container)
            except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                raise AttachError() from None
            streams = DockerStreams(writer)
            pump = asyncio.create_task(_pump(reader, streams))
            try:
                yield streams
                await pump
            finally:
                pump.cancel()
                if await observed(pump):
                    raise asyncio.CancelledError
        finally:
            writer.transport.abort()
            try:
                await writer.wait_closed()
            except OSError:
                raise AttachError() from None
