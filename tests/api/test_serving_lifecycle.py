import asyncio
import os
import signal
import socket
import sys
from pathlib import Path
from typing import Literal

import pytest
from starlette.types import ASGIApp, Receive, Scope, Send

from kora.api.exchange import COMPONENT
from kora.api.serving import LOOPBACK, ApiServer, ServingSignals, serve_on_loop
from kora.conformance.capture import Capture
from kora.db.connection import Database, Lifecycle, parse_database_url
from kora.db.custody_models import CustodyUnavailable
from kora.db.migrations import upgrade_database
from tests.api.serving_lifecycle_child import PRIVATE_LIFESPAN_REASON, serving_event
from tests.api.support import api_capture
from tests.client.support import write_tls_material
from tests.support.databases import copy_sqlite_template

__all__ = ["api_capture"]

SERVER_WAIT: float = 20.0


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


@pytest.mark.asyncio
async def test_private_plain_http_forced_drain_finishes_lifespan_once(
    api_capture: Capture,
) -> None:
    live = asyncio.Event()
    request_started = asyncio.Event()
    request_disconnected = asyncio.Event()
    release_request = asyncio.Event()
    bound_ports: list[int] = []
    shutdowns = 0

    async def application(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal shutdowns
        if scope["type"] == "http":
            assert (await receive())["type"] == "http.request"
            request_started.set()
            assert (await receive())["type"] == "http.disconnect"
            request_disconnected.set()
            await release_request.wait()
            return
        assert scope["type"] == "lifespan"
        assert (await receive())["type"] == "lifespan.startup"
        await send({"type": "lifespan.startup.complete"})
        assert (await receive())["type"] == "lifespan.shutdown"
        shutdowns += 1
        await send({"type": "lifespan.shutdown.complete"})

    owner = ApiServer(
        application,
        0,
        api_capture.diagnostics.logger(COMPONENT),
        require_live=live.set,
        bound=bound_ports.append,
    )
    owner.config.load()
    owner.lifespan = owner.config.lifespan_class(owner.config)
    writer: asyncio.StreamWriter | None = None
    stopping: asyncio.Task[None] | None = None

    async with asyncio.timeout(SERVER_WAIT):
        try:
            await owner.startup()
            assert owner.started
            assert live.is_set()
            (port,) = bound_ports
            reader, writer = await asyncio.open_connection(LOOPBACK, port)
            writer.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            await writer.drain()
            await request_started.wait()

            owner.handle_exit(signal.SIGTERM, None)
            owner.handle_exit(signal.SIGINT, None)
            await owner.shutdown()
            stopping = asyncio.create_task(owner.drain())
            await request_disconnected.wait()

            assert await reader.read() == b""
            assert shutdowns == 0
        finally:
            release_request.set()
            if writer is not None:
                writer.close()
                await writer.wait_closed()
            if stopping is None:
                await owner.drain()
            else:
                await stopping
    assert shutdowns == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["signal", "cancel", "prebind_signal"])
async def test_private_http_joins_interrupted_lifespan_without_binding(
    api_capture: Capture, stop: Literal["signal", "cancel", "prebind_signal"]
) -> None:
    starting = asyncio.Event()
    finish_startup = asyncio.Event()
    shutdown_acknowledged = asyncio.Event()
    finish_lifespan = asyncio.Event()
    lifespan_returned = asyncio.Event()
    bound_ports: list[int] = []
    live = asyncio.Event()

    async def application(scope: Scope, receive: Receive, send: Send) -> None:
        assert scope["type"] == "lifespan"
        assert (await receive())["type"] == "lifespan.startup"
        starting.set()
        await finish_startup.wait()
        await send({"type": "lifespan.startup.complete"})
        assert (await receive())["type"] == "lifespan.shutdown"
        await send({"type": "lifespan.shutdown.complete"})
        shutdown_acknowledged.set()
        await finish_lifespan.wait()
        lifespan_returned.set()

    def require_live() -> None:
        live.set()
        if stop == "prebind_signal":
            owner.handle_exit(signal.SIGTERM, None)

    owner = ApiServer(
        application,
        0,
        api_capture.diagnostics.logger(COMPONENT),
        require_live=require_live,
        bound=bound_ports.append,
    )
    owner.config.load()
    owner.lifespan = owner.config.lifespan_class(owner.config)

    async def run_and_drain() -> None:
        try:
            await owner.startup()
        finally:
            await owner.drain()
            owner.finish_startup_watch()
            assert lifespan_returned.is_set()

    original = asyncio.create_task(run_and_drain())
    try:
        async with asyncio.timeout(SERVER_WAIT):
            await starting.wait()
            if stop == "signal":
                owner.handle_exit(signal.SIGTERM, None)
            elif stop == "cancel":
                original.cancel()
            finish_startup.set()
            await shutdown_acknowledged.wait()
            after_shutdown_acknowledgement = asyncio.Event()
            asyncio.get_running_loop().call_soon(after_shutdown_acknowledgement.set)
            await after_shutdown_acknowledgement.wait()

            assert not original.done()
            assert not owner.servers
            assert not bound_ports
            assert live.is_set() is (stop == "prebind_signal")
            if stop != "cancel":
                assert owner.drain_deadline is not None

            finish_lifespan.set()
            if stop == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await original
            else:
                await original
    finally:
        finish_startup.set()
        finish_lifespan.set()
        await asyncio.wait((original,), timeout=SERVER_WAIT)


@pytest.mark.asyncio
async def test_ordinary_serving_refuses_a_private_prebind_callback(
    api_capture: Capture, tmp_path: Path
) -> None:
    settings = parse_database_url(f"sqlite+aiosqlite:///{tmp_path / 'main.db'}")

    def application(database: Database) -> ASGIApp:
        raise AssertionError("invalid serving wiring constructed an application")

    async def private_prebind() -> bool:
        raise AssertionError("ordinary settings entered the private prebind")

    with pytest.raises(CustodyUnavailable):
        await serve_on_loop(
            settings,
            0,
            api_capture.diagnostics.logger(COMPONENT),
            ServingSignals(),
            application,
            prepare_private=private_prebind,
        )
