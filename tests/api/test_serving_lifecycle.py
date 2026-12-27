import asyncio
import os
import signal
import socket
import sys
from pathlib import Path

import pytest
from starlette.types import ASGIApp, Receive, Scope, Send

from kora.api.exchange import COMPONENT
from kora.api.serving import LOOPBACK, ApiServer, serve_sqlite
from kora.conformance.capture import Capture
from kora.db.connection import Database, Lifecycle, parse_database_url
from kora.db.migrations import upgrade_database
from tests.api.serving_lifecycle_child import (
    PRIVATE_LIFESPAN_REASON,
    refused_lifespan,
    serving_event,
)
from tests.api.support import api_capture
from tests.client.support import tls_pair, write_tls_material
from tests.support.databases import copy_sqlite_template

__all__ = ["api_capture"]

SERVER_WAIT: float = 20.0


@pytest.mark.parametrize("worker_startup", [False, True])
def test_sqlite_serving_restores_signal_wakeup_after_startup_refusal(
    api_capture: Capture,
    tmp_path: Path,
    sqlite_template: Path,
    worker_startup: bool,
) -> None:
    settings = copy_sqlite_template(sqlite_template, tmp_path / "metadata.sqlite")
    observed: list[tuple[int, bool]] = []

    def application(database: Database) -> ASGIApp:
        active = signal.set_wakeup_fd(-1)
        signal.set_wakeup_fd(active, warn_on_full_buffer=False)
        observed.append((active, os.get_blocking(active)))
        return refused_lifespan(database)

    reader, writer = socket.socketpair()
    with reader, writer:
        writer.setblocking(False)
        before = set(os.listdir("/dev/fd"))
        previous = signal.set_wakeup_fd(writer.fileno())

        try:
            result = serve_sqlite(
                settings,
                0,
                api_capture.diagnostics.logger(COMPONENT),
                application,
                worker_startup=worker_startup,
            )
        finally:
            restored = signal.set_wakeup_fd(previous)

        assert result == 70
        [(active, blocking)] = observed
        assert active != writer.fileno()
        assert not blocking
        assert restored == writer.fileno()
        assert set(os.listdir("/dev/fd")) == before


@pytest.mark.asyncio
async def test_tls_worker_stop_during_startup_closes_lifespan_before_bind(
    api_capture: Capture, tmp_path: Path
) -> None:
    tls, _ = tls_pair(tmp_path)
    settled = asyncio.Event()

    async def stopping(scope: Scope, receive: Receive, send: Send) -> None:
        assert scope["type"] == "lifespan"
        assert (await receive())["type"] == "lifespan.startup"
        server.handle_exit(signal.SIGTERM, None)
        await send({"type": "lifespan.startup.complete"})
        assert (await receive())["type"] == "lifespan.shutdown"
        await send({"type": "lifespan.shutdown.complete"})
        settled.set()

    server = ApiServer(
        stopping,
        0,
        api_capture.diagnostics.logger(COMPONENT),
        worker_startup=True,
        tls_context=tls,
    )
    server.config.load()
    server.lifespan = server.config.lifespan_class(server.config)

    try:
        async with asyncio.timeout(SERVER_WAIT):
            await server.startup()
            await server.drain()
    finally:
        server.finish_startup_watch()

    assert settled.is_set()
    assert not server.started
    assert server.bound_port is None


@pytest.mark.asyncio
async def test_listener_seal_disarms_a_queued_selector_rearm(
    api_capture: Capture,
) -> None:
    loop = asyncio.get_running_loop()
    accepted_after_seal = False

    async def unused_app(scope: Scope, receive: Receive, send: Send) -> None:
        raise AssertionError("the selector rearm fixture has no HTTP request")

    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client,
    ):
        listener.bind((LOOPBACK, 0))
        listener.listen()
        client.setblocking(False)
        await loop.sock_connect(client, listener.getsockname())
        owner = ApiServer(unused_app, 0, api_capture.diagnostics.logger(COMPONENT))
        bound = await loop.create_server(
            asyncio.Protocol, sock=listener, start_serving=False
        )
        owner.servers = [bound]

        def read_rearmed_listener() -> None:
            nonlocal accepted_after_seal
            accepted, _ = listener.accept()
            accepted.close()
            accepted_after_seal = True

        try:
            async with asyncio.timeout(SERVER_WAIT):
                sealing = asyncio.create_task(owner.seal_connections())
                loop.call_soon(
                    loop.add_reader, listener.fileno(), read_rearmed_listener
                )
                connections = await sealing
        finally:
            bound.close()

    assert not accepted_after_seal
    assert not connections


@pytest.mark.asyncio
@pytest.mark.parametrize("forced", [False, True])
async def test_serving_drains_after_sigterm_and_forced_sigint(
    tmp_path: Path, forced: bool
) -> None:
    settings = parse_database_url(f"sqlite+aiosqlite:///{tmp_path / 'metadata.sqlite'}")
    await upgrade_database(settings)
    environment = dict(os.environ)
    environment.update(KORA_DATABASE_URL=str(settings.url), KORA_LOG_LEVEL="INFO")
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.api.serving_lifecycle_child",
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert child.stdout is not None
    assert child.stderr is not None
    request_writer: asyncio.StreamWriter | None = None
    request_reader: asyncio.StreamReader | None = None
    response: bytes | None = None

    try:
        async with asyncio.timeout(SERVER_WAIT):
            bound = await serving_event(child.stderr, "api.serving_bound")
            port = bound.get("port")
            assert type(port) is int
            if forced:
                request_reader, request_writer = await asyncio.open_connection(
                    "127.0.0.1", port
                )
                request_writer.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                await request_writer.drain()
                held = await child.stdout.readline()
                assert held == b"request_holds_sqlite\n"
            child.send_signal(signal.SIGTERM)
            await serving_event(child.stderr, "api.serving_draining")
            with pytest.raises(ConnectionRefusedError):
                await asyncio.open_connection("127.0.0.1", port)
            if forced:
                child.send_signal(signal.SIGINT)
                assert request_reader is not None
                response = await request_reader.read()
            remaining, diagnostics = await child.communicate()
    finally:
        if request_writer is not None:
            request_writer.close()
            await request_writer.wait_closed()
        if child.returncode is None:
            child.kill()
            await child.wait()

    assert child.returncode == (130 if forced else 0), (remaining, diagnostics)
    assert b'"event":"api.serving_stopped"' in diagnostics
    assert b"drain_unfinished" not in diagnostics
    if forced:
        assert remaining == b"request_settled\n"
        assert response == b""
    else:
        assert remaining == b"lifespan_shutdown\n"


@pytest.mark.asyncio
async def test_serving_refused_lifespan_never_binds_or_leaks_reason(
    tmp_path: Path,
) -> None:
    settings = parse_database_url(f"sqlite+aiosqlite:///{tmp_path / 'metadata.sqlite'}")
    await upgrade_database(settings)
    environment = dict(os.environ)
    environment.update(KORA_DATABASE_URL=str(settings.url), KORA_LOG_LEVEL="INFO")

    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.api.serving_lifecycle_child",
        "refuse_lifespan",
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(SERVER_WAIT):
            output, diagnostics = await child.communicate()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()

    assert child.returncode == 70
    assert output == b""
    assert b'"reason":"startup_failed"' in diagnostics
    assert b"api.serving_bound" not in diagnostics
    assert PRIVATE_LIFESPAN_REASON.encode() not in diagnostics


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["recover", "stop"])
async def test_tls_accept_pressure_retries_or_settles_on_stop(
    tmp_path: Path, mode: str
) -> None:
    material = write_tls_material(tmp_path)
    settings = parse_database_url(f"sqlite+aiosqlite:///{tmp_path / 'metadata.sqlite'}")
    await upgrade_database(settings)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((LOOPBACK, 0))
        port = listener.getsockname()[1]
    environment = dict(os.environ)
    environment.update(
        KORA_DATABASE_URL=str(settings.url),
        KORA_LOG_LEVEL="INFO",
        KORA_API_HTTPS_ORIGIN=f"https://{LOOPBACK}:{port}",
        KORA_API_TLS_CERT_FILE=str(material.certificate),
        KORA_API_TLS_KEY_FILE=str(material.key),
    )

    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.api.serving_lifecycle_child",
        "tls_accept_pressure",
        str(port),
        str(material.authority),
        mode,
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(SERVER_WAIT):
            output, diagnostics = await child.communicate()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()

    assert child.returncode == 0, diagnostics.decode()
    assert output == b"tls_accept_pressure_settled\n"
    assert b"api.serving_refused" not in diagnostics


@pytest.mark.asyncio
async def test_sqlite_serving_close_waits_for_the_original_unit(
    tmp_path: Path, sqlite_template: Path
) -> None:
    settings = copy_sqlite_template(sqlite_template, tmp_path / "metadata.sqlite")
    database = Database(settings, observe_sqlite_serving=True)
    entered = asyncio.Event()
    release = asyncio.Event()
    close_started = asyncio.Event()

    async def read() -> None:
        async with database.read_transaction():
            entered.set()
            await release.wait()

    async def close() -> None:
        close_started.set()
        await database.close_sqlite_serving()

    async with asyncio.timeout(SERVER_WAIT), asyncio.TaskGroup() as tasks:
        tasks.create_task(read())
        await entered.wait()
        closing = tasks.create_task(close())
        await close_started.wait()
        assert database.lifecycle is Lifecycle.CLOSING
        assert not closing.done()
        release.set()

    assert database.lifecycle is Lifecycle.CLOSED
    assert database.units_in_flight() == 0
