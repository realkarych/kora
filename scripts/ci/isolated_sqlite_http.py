import asyncio
import os
import secrets
import signal
import sys
from collections.abc import Callable
from contextlib import ExitStack
from functools import partial
from typing import Literal

from sqlalchemy.exc import DBAPIError
from starlette.types import ASGIApp

from kora.api.application import create_application
from kora.api.exchange import COMPONENT
from kora.api.serving import (
    REFUSED,
    ServingRefusal,
    ServingSignals,
    own_server_logs,
    serve_on_loop,
)
from kora.client.errors import ApiError, ClientError
from kora.client.transport import KoraClient
from kora.db.bootstrap import BootstrapOutcome, BootstrapResult, initialize
from kora.db.completion import complete
from kora.db.connection import Database, IsolatedMetadataMain
from kora.db.custody_models import CustodyUnavailable
from kora.db.custody_native import DIRECTORY_FLAGS, file_anchor
from kora.db.custody_schema import ISOLATED_PARTICIPANT_REVISION
from kora.db.identifiers import IdentifierGenerator
from kora.engine.admission_initialization import AdmissionInitialization
from kora.observability import LoggingSettings, ProcessDiagnostics, configure_process
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.time import SystemClock
from kora.standalone.custody import (
    IsolatedSchema,
    ParticipantCut,
    isolated_marker_checkpoints,
    isolated_marker_owner_retained,
)
from scripts.ci.isolated_sqlite_binding import (
    PRIVATE_MIGRATIONS,
    WitnessScopeClosed,
    consume_binding,
    verify_writable,
)


async def readback_barrier(
    phase: Literal["BOUND", "READS_SETTLED", "PARTICIPANT_CLOSED"],
) -> None:
    sys.stdout.write(f"ISOLATED_HTTP {phase}\n")
    sys.stdout.flush()
    descriptor = sys.stdin.fileno()
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[None] = loop.create_future()

    def readable() -> None:
        if not ready.done():
            ready.set_result(None)

    loop.add_reader(descriptor, readable)
    try:
        async with asyncio.timeout(20.0):
            await ready
            if os.read(descriptor, 1) != b"1":
                raise CustodyUnavailable
    finally:
        loop.remove_reader(descriptor)


async def serve_openapi(
    diagnostics: ProcessDiagnostics,
    signals: ServingSignals,
    database: Database,
    require_live: Callable[[], None],
) -> None:
    clock = SystemClock()
    identifiers = IdentifierGenerator(clock.now)
    bound: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    credentials: BootstrapResult | None = None

    async def prepare() -> bool:
        nonlocal credentials
        private = database.private_operations
        if private is None or not await private.prebind():
            return False
        credentials = await initialize(database, clock.now)
        return credentials.outcome is BootstrapOutcome.INITIALIZED

    def application(owned: Database) -> ASGIApp:
        return create_application(
            StaticTokenAuthenticator({}, owned),
            diagnostics,
            clock,
            identifiers.new,
            admission_initialization=AdmissionInitialization(
                owned, clock, identifiers.new
            ),
        )

    def require_serving() -> None:
        server = signals.server
        if signals.received is not None or server is None or server.should_exit:
            raise CustodyUnavailable

    async def probe() -> None:
        try:
            origin = f"http://127.0.0.1:{await bound}"
            await readback_barrier("BOUND")
            require_serving()
            if credentials is None or credentials.cli_credential is None:
                raise CustodyUnavailable
            unknown = secrets.token_hex(32)
            if unknown in (credentials.cli_credential, credentials.mcp_credential):
                raise CustodyUnavailable
            async with KoraClient(origin, credentials.cli_credential) as client:
                paths = (await client.openapi()).get("paths")
                if not isinstance(paths, dict) or "/healthz" not in paths:
                    raise CustodyUnavailable
            require_serving()
            try:
                async with KoraClient(origin, unknown) as client:
                    await client.openapi()
            except ApiError as error:
                if (error.status, error.code) == (401, "API009"):
                    await readback_barrier("READS_SETTLED")
                    return
            raise CustodyUnavailable
        finally:
            signals.stop(signal.SIGTERM, None)

    def listener_ready(port: int) -> None:
        bound.set_result(port)

    with own_server_logs():
        task = asyncio.create_task(probe())
        try:
            code = await serve_on_loop(
                database,
                0,
                diagnostics.logger(COMPONENT),
                signals,
                application,
                prepare_private=prepare,
                require_live=require_live,
                bound=listener_ready,
            )
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if code != 0 or task.cancelled():
            raise CustodyUnavailable
        task.result()


def observe(cut: ParticipantCut) -> None:
    if cut is ParticipantCut.CLOSED:
        return
    sys.stdout.write(f"ISOLATED_HTTP {cut.value}\n")
    sys.stdout.flush()


async def run(startup: int, lifetime: int, diagnostics: ProcessDiagnostics) -> None:
    signals = ServingSignals()
    with ExitStack() as owned:
        owned.enter_context(signals.own())
        owned.callback(os.close, lifetime)
        launch = owned.enter_context(consume_binding(startup, lifetime))
        directory = os.open(launch.main.parent, DIRECTORY_FLAGS)
        owned.callback(os.close, directory)
        live = partial(verify_writable, launch, directory)
        live()
        anchor = file_anchor(launch.main.lstat(), launch.main)
        main = IsolatedMetadataMain(launch.main, anchor, directory, live)
        try:
            await isolated_marker_checkpoints(
                main,
                ISOLATED_PARTICIPANT_REVISION,
                lambda: None,
                lambda: None,
                schema=IsolatedSchema(
                    PRIVATE_MIGRATIONS,
                    lambda: None,
                    lambda: None,
                    lambda: None,
                    lambda: None,
                    lambda: None,
                    first_frontier=lambda cut: None,
                    participant=observe,
                    continue_participant=partial(serve_openapi, diagnostics, signals),
                ),
            )
            await readback_barrier("PARTICIPANT_CLOSED")
        finally:
            if isolated_marker_owner_retained():
                diagnostics.logger(COMPONENT).emit(
                    REFUSED, reason=ServingRefusal.DRAIN_UNFINISHED.value
                )
                await complete(asyncio.Event().wait())


def main() -> int:
    os.umask(0o077)
    clock = SystemClock()
    diagnostics = configure_process(
        COMPONENT, LoggingSettings(), IdentifierGenerator(clock.now).new(), clock.now
    )
    try:
        startup, lifetime = map(int, sys.argv[1:])
        asyncio.run(run(startup, lifetime, diagnostics))
    except (
        ApiError,
        ClientError,
        CustodyUnavailable,
        DBAPIError,
        OSError,
        ValueError,
        WitnessScopeClosed,
    ):
        return 70
    finally:
        diagnostics.shutdown()
    sys.stdout.write("ISOLATED_HTTP settled\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
