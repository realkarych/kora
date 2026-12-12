import asyncio
import os
import sys
from importlib.metadata import version
from pathlib import Path

import typer

from kora.__main__ import main, new_instance_id
from kora.api.application import create_application
from kora.api.exchange import ApiExchange
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.client import ApiError, KoraClient
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.standalone_worker import WorkerCredentialRefused
from kora.models.workers import WorkerRegistration
from kora.observability import ProcessDiagnostics, current_diagnostics
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.runtime.local.configuration import LocalRuntimeConfiguration
from kora.protocols.time import SystemClock
from kora.runner.identity import NativeIdentityReader
from kora.runner.peers import live_identity
from kora.standalone._startup import prepare_directory
from kora.standalone._worker_credential import worker_installation

command = typer.Typer()
ORIGIN = "http://127.0.0.1"


def application(
    database: Database, diagnostics: ProcessDiagnostics, clock: SystemClock
) -> ApiExchange:
    local = LocalRuntimeConfiguration(state_root=None).capabilities()
    return create_application(
        StaticTokenAuthenticator({}, database),
        diagnostics,
        clock,
        new_instance_id,
        worker_registration=WorkerRegistrationRoute(
            database, {"local": local}, clock, diagnostics
        ),
    )


async def exercise(diagnostics: ProcessDiagnostics) -> None:
    clock = SystemClock()
    settings, existing = prepare_directory(Path.cwd())
    assert existing
    async with worker_installation(settings, clock, diagnostics) as (
        database,
        credential,
    ):
        process = live_identity(NativeIdentityReader(), os.getpid())
        registration = WorkerRegistration(
            name=credential.principal.owner,
            incarnation_id=IdentifierGenerator(clock.now).new(),
            execution_domain_id=credential.principal.owner,
            runtime="local",
            capacity=1,
            version=version("kora"),
            process=process,
        )
        app = application(database, diagnostics, clock)
        sys.stdout.buffer.write(b"acquired\n")
        sys.stdout.buffer.flush()
        if await asyncio.to_thread(sys.stdin.buffer.readline, 16) != b"register\n":
            raise ValueError("aborted before registration")
        async with KoraClient(ORIGIN, credential.token, asgi_app=app) as client:
            response = await client.register_worker(registration)
        assert response.worker_id == registration.name
        assert response.incarnation_id == registration.incarnation_id

    reopened = Database(settings, observe_sqlite_serving=True)
    try:
        app = application(reopened, diagnostics, clock)
        async with KoraClient(ORIGIN, credential.token, asgi_app=app) as client:
            try:
                await client.register_worker(registration)
            except ApiError as error:
                if error.status != 401 or error.code != "API009":
                    raise
            else:
                raise AssertionError("retired credential authorized registration")
    finally:
        await reopened.close_sqlite_serving()


@command.callback(invoke_without_command=True)
def run() -> None:
    diagnostics = current_diagnostics()
    assert diagnostics is not None
    try:
        asyncio.run(exercise(diagnostics))
    except WorkerCredentialRefused:
        raise typer.Exit(78) from None
    raise typer.Exit(0)


if __name__ == "__main__":
    sys.exit(main(argv=[], application=command))
