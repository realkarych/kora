import asyncio
import signal
import socket
import ssl
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from kora.api.live_response import MAX_RECORD_BYTES
from tests.api.live_serving_child import (
    IDLE_DEADLINE_SECONDS,
    NATIVE_RECORD_BYTES,
    ORDINARY_BODY,
    SECOND_RECORD,
    UNSUBMITTED_RECORD,
    Case,
    IdleInterruption,
    Interruption,
    Phase,
    lower_transport,
    record_of_size,
)
from tests.api.test_packaging import (
    LOOPBACK,
    SERVE_TIMEOUT,
    api_environment,
    https_environment,
    pending_tls_handshake,
    read_bound_port,
    serving_event,
    serving_installation,
    unused_loopback_port,
    wait_for_tls_socket_close,
)
from tests.client.support import TlsMaterial, write_tls_material
from tests.support.databases import copy_sqlite_template

__all__ = ["serving_installation"]

RECEIVE_BUFFER: int = 16 * 1024
LIVE_REQUEST: bytes = b"GET /live HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
PIPELINE_REQUEST: bytes = (
    b"GET /next HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
)
ORDINARY_REQUEST: bytes = (
    b"GET /ordinary HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
)
UNBOUND_REQUEST: bytes = ORDINARY_REQUEST.replace(b"/ordinary", b"/missing-owner")
HELD_REQUEST: bytes = ORDINARY_REQUEST.replace(b"/ordinary", b"/hold")


@asynccontextmanager
async def client(
    port: int, tls: ssl.SSLContext | None, *, bounded_receive: bool = False
) -> AsyncGenerator[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
        if bounded_receive:
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RECEIVE_BUFFER)
        connection.setblocking(False)
        await asyncio.get_running_loop().sock_connect(connection, (LOOPBACK, port))
        reader, writer = await asyncio.open_connection(
            sock=connection,
            ssl=tls,
            server_hostname=LOOPBACK if tls is not None else None,
        )
        try:
            yield reader, writer
        finally:
            if not writer.is_closing():
                transport = writer.transport
                assert isinstance(transport, asyncio.Transport)
                lower_transport(transport).resume_reading()
            writer.close()
            await writer.wait_closed()


async def ordinary_response(reader: asyncio.StreamReader) -> bytes:
    headers = await reader.readuntil(b"\r\n\r\n")
    assert headers.startswith(b"HTTP/1.1 200 OK\r\n")
    assert b"\r\ncontent-length: 8\r\n" in headers.lower()
    assert b"\r\nx-request-id: " in headers.lower()
    return await reader.read()


async def chunk(reader: asyncio.StreamReader, size: int) -> bytes:
    assert await reader.readuntil(b"\r\n") == f"{size:x}\r\n".encode("ascii")
    body = await reader.readexactly(size)
    assert await reader.readexactly(2) == b"\r\n"
    return body


@dataclass(frozen=True)
class InstalledListener:
    process: asyncio.subprocess.Process
    stdout: asyncio.StreamReader
    stderr: asyncio.StreamReader
    port: int
    tls: ssl.SSLContext | None
    material: TlsMaterial | None
    early: bytes


@asynccontextmanager
async def installed_listener(
    serving_installation: Path,
    tmp_path: Path,
    sqlite_template: Path,
    https: bool,
    case: Case,
) -> AsyncGenerator[InstalledListener]:
    settings = copy_sqlite_template(sqlite_template, tmp_path / "prepared.sqlite")
    fixture = Path(__file__).with_name("live_serving_child.py")
    port = unused_loopback_port() if https else 0
    environment = api_environment(str(settings.url))
    tls = None
    material = None
    if https:
        material = write_tls_material(tmp_path)
        environment.update(https_environment(material, port))
        tls = ssl.create_default_context(cafile=str(material.authority))
    child = await asyncio.create_subprocess_exec(
        str(serving_installation),
        "-I",
        str(fixture),
        str(port),
        case,
        cwd=tmp_path,
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert child.stdout is not None
    assert child.stderr is not None

    try:
        bound, early = await read_bound_port(child)
        assert not https or bound == port
        yield InstalledListener(
            child, child.stdout, child.stderr, bound, tls, material, early
        )
    except (AssertionError, TimeoutError, asyncio.IncompleteReadError) as error:
        if child.returncode is None:
            child.kill()
        output, diagnostics = await child.communicate()
        error.add_note(
            f"Fixture output {output!r}\nFixture diagnostics {diagnostics!r}"
        )
        raise
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("https", [False, True], ids=["http", "https"])
@pytest.mark.parametrize("phase", ["userspace", "native"])
async def test_installed_live_record_drains_the_original_output_queues(
    serving_installation: Path,
    tmp_path: Path,
    sqlite_template: Path,
    https: bool,
    phase: Phase,
) -> None:
    size = MAX_RECORD_BYTES if phase == "userspace" else NATIVE_RECORD_BYTES
    async with installed_listener(
        serving_installation, tmp_path, sqlite_template, https, phase
    ) as installed:
        async with asyncio.timeout(SERVE_TIMEOUT):
            async with client(installed.port, installed.tls, bounded_receive=True) as (
                reader,
                writer,
            ):
                transport = writer.transport
                assert isinstance(transport, asyncio.Transport)
                underlying = lower_transport(transport)
                underlying.pause_reading()
                writer.write(LIVE_REQUEST + PIPELINE_REQUEST)
                await writer.drain()
                held = await installed.stdout.readline()
                assert held == f"held-{phase}\n".encode("ascii")
                async with client(installed.port, installed.tls) as (
                    separate_reader,
                    separate_writer,
                ):
                    separate_writer.write(ORDINARY_REQUEST)
                    await separate_writer.drain()
                    independent = await ordinary_response(separate_reader)
                underlying.resume_reading()
                headers = await reader.readuntil(b"\r\n\r\n")
                first = await chunk(reader, size)
                second = await chunk(reader, len(SECOND_RECORD))
                final = await reader.readexactly(5)
                pipeline = await ordinary_response(reader)
            installed.process.send_signal(signal.SIGTERM)
            remaining, trailing = await installed.process.communicate()

    assert independent == pipeline == ORDINARY_BODY
    assert headers.startswith(b"HTTP/1.1 200 OK\r\n")
    assert b"\r\ntransfer-encoding: chunked\r\n" in headers.lower()
    assert b"\r\nx-request-id: " in headers.lower()
    assert first == record_of_size(size)
    assert second == SECOND_RECORD
    assert final == b"0\r\n\r\n"
    assert remaining == b"stale-refused\noriginal-settled\ndatabase-settled\n"
    assert installed.process.returncode == 0, installed.early + trailing
    assert b"api.serving_stopped" in trailing
    assert b"api.serving_refused" not in trailing


async def hold_reader(writer: asyncio.StreamWriter) -> asyncio.Transport:
    transport = writer.transport
    assert isinstance(transport, asyncio.Transport)
    underlying = lower_transport(transport)
    underlying.pause_reading()
    writer.write(LIVE_REQUEST)
    await writer.drain()
    return underlying


async def aborted_bytes(reader: asyncio.StreamReader) -> bytes:
    received = bytearray()
    try:
        while part := await reader.read(64 * 1024):
            received.extend(part)
    except ConnectionResetError:
        return bytes(received)
    return bytes(received)


@pytest.mark.asyncio
@pytest.mark.parametrize("https", [False, True], ids=["http", "https"])
@pytest.mark.parametrize(
    "case",
    ["expired", "draining", "disconnected", "cancelled", "forced", "forced-thread"],
)
async def test_installed_live_interruption_releases_the_original_request(
    serving_installation: Path,
    tmp_path: Path,
    sqlite_template: Path,
    https: bool,
    case: Interruption,
) -> None:
    forced = case in {"forced", "forced-thread"}
    reason = "draining" if forced else case
    shutdown_started = reason == "draining"
    async with installed_listener(
        serving_installation, tmp_path, sqlite_template, https, case
    ) as installed:
        async with asyncio.timeout(SERVE_TIMEOUT), AsyncExitStack() as extras:
            accepted_handshake = None
            held_request = None
            if shutdown_started and installed.material is not None:
                accepted_handshake = await extras.enter_async_context(
                    pending_tls_handshake(installed.port, installed.material.authority)
                )
            if forced:
                held_request, closing = await extras.enter_async_context(
                    client(installed.port, installed.tls)
                )
                closing.write(HELD_REQUEST)
                await closing.drain()
                assert await installed.stdout.readline() == b"ordinary-held\n"

            async with client(installed.port, installed.tls, bounded_receive=True) as (
                reader,
                writer,
            ):
                underlying = await hold_reader(writer)
                assert await installed.stdout.readline() == b"interruption-held\n"
                if shutdown_started:
                    installed.process.send_signal(signal.SIGTERM)
                if case == "disconnected":
                    writer.transport.abort()
                interrupted = await installed.stdout.readline()
                assert interrupted == f"interrupted-{reason}\n".encode("ascii")
                if forced:
                    await serving_event(installed.stderr, "api.serving_draining")
                    if case == "forced":
                        installed.process.send_signal(signal.SIGINT)
                if case == "disconnected":
                    partial = b""
                else:
                    underlying.resume_reading()
                    partial = await aborted_bytes(reader)

            if accepted_handshake is not None:
                await wait_for_tls_socket_close(accepted_handshake)
            if held_request is not None:
                assert await aborted_bytes(held_request) == b""
            if not shutdown_started:
                async with client(installed.port, installed.tls) as (
                    other_reader,
                    other_writer,
                ):
                    other_writer.write(UNBOUND_REQUEST)
                    await other_writer.drain()
                    assert await ordinary_response(other_reader) == ORDINARY_BODY
                installed.process.send_signal(signal.SIGTERM)
            remaining, trailing = await installed.process.communicate()

    assert UNSUBMITTED_RECORD not in partial
    assert not partial.endswith(b"\r\n0\r\n\r\n")
    expected_exit = 130 if forced else 0
    expected_output = b"original-settled\ndatabase-settled\n"
    if forced:
        expected_output = b"ordinary-settled\n" + expected_output
    assert remaining == expected_output
    assert installed.process.returncode == expected_exit, installed.early + trailing
    assert b"api.serving_stopped" in trailing
    assert b"api.serving_refused" not in trailing


@pytest.mark.asyncio
@pytest.mark.parametrize("https", [False, True], ids=["http", "https"])
@pytest.mark.parametrize("case", ["idle-draining", "idle-disconnected"])
async def test_installed_live_idle_wait_wakes_on_original_interruption(
    serving_installation: Path,
    tmp_path: Path,
    sqlite_template: Path,
    https: bool,
    case: IdleInterruption,
) -> None:
    assert SERVE_TIMEOUT < IDLE_DEADLINE_SECONDS
    async with installed_listener(
        serving_installation, tmp_path, sqlite_template, https, case
    ) as installed:
        async with asyncio.timeout(SERVE_TIMEOUT):
            async with client(installed.port, installed.tls) as (reader, writer):
                writer.write(LIVE_REQUEST)
                await writer.drain()
                assert await installed.stdout.readline() == b"idle-held\n"
                headers = await reader.readuntil(b"\r\n\r\n")
                if case == "idle-draining":
                    installed.process.send_signal(signal.SIGTERM)
                    body = await aborted_bytes(reader)
                else:
                    writer.transport.abort()
                    body = b""
                interrupted = await installed.stdout.readline()
            if case == "idle-disconnected":
                installed.process.send_signal(signal.SIGTERM)
            remaining, trailing = await installed.process.communicate()

    assert headers.startswith(b"HTTP/1.1 200 OK\r\n")
    assert body == b""
    assert interrupted == f"{case}\n".encode("ascii")
    assert remaining == b"original-settled\ndatabase-settled\n"
    assert installed.process.returncode == 0, installed.early + trailing
    assert b"api.serving_stopped" in trailing


@pytest.mark.asyncio
@pytest.mark.parametrize("https", [False, True], ids=["http", "https"])
async def test_installed_live_drain_interrupts_paused_final_framing(
    serving_installation: Path,
    tmp_path: Path,
    sqlite_template: Path,
    https: bool,
) -> None:
    async with installed_listener(
        serving_installation, tmp_path, sqlite_template, https, "final-draining"
    ) as installed:
        async with asyncio.timeout(SERVE_TIMEOUT):
            async with client(installed.port, installed.tls, bounded_receive=True) as (
                reader,
                writer,
            ):
                underlying = await hold_reader(writer)
                assert await installed.stdout.readline() == b"final-held\n"
                installed.process.send_signal(signal.SIGTERM)
                interrupted = await installed.stdout.readline()
                underlying.resume_reading()
                partial = await aborted_bytes(reader)
            remaining, trailing = await installed.process.communicate()

    assert interrupted == b"final-draining\n"
    assert not partial.endswith(b"\r\n0\r\n\r\n")
    assert remaining == b"original-settled\ndatabase-settled\n"
    assert installed.process.returncode == 0, installed.early + trailing
    assert b"api.serving_stopped" in trailing
    assert b"drain_unfinished" not in trailing


@pytest.mark.asyncio
@pytest.mark.parametrize("https", [False, True], ids=["http", "https"])
async def test_installed_live_refuses_inconsistent_transport_ownership(
    serving_installation: Path,
    tmp_path: Path,
    sqlite_template: Path,
    https: bool,
) -> None:
    request = LIVE_REQUEST.replace(b"\r\n\r\n", b"\r\nConnection: close\r\n\r\n")
    async with installed_listener(
        serving_installation, tmp_path, sqlite_template, https, "unavailable"
    ) as installed:
        async with asyncio.timeout(SERVE_TIMEOUT):
            async with client(installed.port, installed.tls) as (reader, writer):
                writer.write(request)
                await writer.drain()
                response = await reader.read()
            installed.process.send_signal(signal.SIGTERM)
            remaining, trailing = await installed.process.communicate()

    assert response.startswith(b"HTTP/1.1 200 OK\r\n")
    assert response.endswith(b"\r\n0\r\n\r\n")
    assert remaining == b"observation-refused\noriginal-settled\ndatabase-settled\n"
    assert installed.process.returncode == 0, installed.early + trailing
    assert b"api.serving_stopped" in trailing
