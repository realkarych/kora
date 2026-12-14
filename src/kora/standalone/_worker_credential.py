import asyncio
import fcntl
from collections.abc import AsyncGenerator, Coroutine
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass
from typing import TypeVar

from sqlalchemy.exc import DBAPIError

from kora.api.serving import sqlite_schema_ready_for_serving
from kora.db.bootstrap import default_credential, digest_of
from kora.db.connection import (
    Database,
    DatabaseConfigurationError,
    DatabaseSettings,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.standalone_worker import (
    WorkerAuthority,
    WorkerCredentialRefused,
    issue_worker_credential,
    replace_worker_digest,
)
from kora.observability import (
    CATALOG,
    ComponentLogger,
    EventSpec,
    FieldKind,
    Level,
    ProcessDiagnostics,
    SecretAdmissionError,
)
from kora.protocols.authentication import NamespaceGrant, Principal
from kora.protocols.time import Clock
from kora.runner.filesystem import FilesystemError, open_local_directory
from kora.sqlite.driver import Error as SQLiteError
from kora.standalone._startup import (
    StartupRefused,
    existing_database,
    require_current_installation,
)

COMPONENT: str = CATALOG.register_component("standalone")
CREDENTIAL: EventSpec = CATALOG.register(
    EventSpec(
        "standalone.worker_credential",
        COMPONENT,
        Level.INFO,
        "internal Worker credential operation finished",
        {"outcome": FieldKind.STRING},
    )
)
RETIREMENT_FAILED: EventSpec = CATALOG.register(
    EventSpec(
        "standalone.worker_credential_failed",
        COMPONENT,
        Level.ERROR,
        "internal Worker credential retirement not confirmed",
        {},
    )
)
Result = TypeVar("Result")


@dataclass(frozen=True, repr=False)
class WorkerCredential:
    principal: Principal
    token: str


async def settle(operation: Coroutine[object, object, Result]) -> Result:
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()
        raise


async def retire(
    database: Database,
    authority: WorkerAuthority,
    digest: str,
    clock: Clock,
    log: ComponentLogger,
) -> None:
    confirmed = False
    try:
        async with database.transaction() as connection:
            await replace_worker_digest(
                connection,
                authority,
                digest,
                digest_of(default_credential()),
                clock.now(),
            )
        confirmed = True
    finally:
        if not confirmed:
            log.emit(RETIREMENT_FAILED)
    log.emit(CREDENTIAL, outcome="retired")


async def activate(
    database: Database,
    clock: Clock,
    resources: AsyncExitStack,
    diagnostics: ProcessDiagnostics,
    log: ComponentLogger,
) -> WorkerCredential:
    token = default_credential()
    resources.callback(diagnostics.register_secret(token).release)
    digest = digest_of(token)
    async with database.transaction() as connection:
        issuance = await issue_worker_credential(connection, digest, clock.now)
    authority = issuance.authority

    async def disable() -> None:
        await settle(retire(database, authority, digest, clock, log))

    resources.push_async_callback(disable)
    log.emit(CREDENTIAL, outcome="issued" if issuance.created else "rotated")
    principal = Principal(
        token_id=authority.token_id,
        kind="service",
        owner=authority.worker_id,
        namespaces=(
            NamespaceGrant(namespace_id=authority.namespace_id, transcripts=False),
        ),
        runtime="local",
        approve=False,
        platform=False,
    )
    return WorkerCredential(principal, token)


async def open_installation(
    settings: DatabaseSettings, resources: AsyncExitStack
) -> Database:
    path = settings.sqlite_path.absolute()
    if path.name != "kora.db" or path.parent.name != ".kora-data":
        raise WorkerCredentialRefused
    root = resources.enter_context(closing(open_local_directory(path.parent)))
    fcntl.flock(root.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if not existing_database(path):
        raise WorkerCredentialRefused
    admission = await require_current_installation(settings)
    database = Database(settings, observe_sqlite_serving=True, sqlite_admit=admission)

    async def close() -> None:
        await settle(database.close_sqlite_serving())

    resources.push_async_callback(close)
    if not await sqlite_schema_ready_for_serving(database):
        raise WorkerCredentialRefused
    return database


@asynccontextmanager
async def worker_installation(
    settings: DatabaseSettings, clock: Clock, diagnostics: ProcessDiagnostics
) -> AsyncGenerator[tuple[Database, WorkerCredential]]:
    log = diagnostics.logger(COMPONENT)
    async with AsyncExitStack() as resources:
        try:
            database = await open_installation(settings, resources)
            credential = await settle(
                activate(database, clock, resources, diagnostics, log)
            )
        except (
            WorkerCredentialRefused,
            StartupRefused,
            SecretAdmissionError,
            FilesystemError,
            OSError,
            DatabaseConfigurationError,
            DBAPIError,
            SQLiteError,
            SqliteOrdinaryUpgradeRefused,
        ):
            log.emit(CREDENTIAL, outcome="refused")
            raise WorkerCredentialRefused from None
        yield database, credential
