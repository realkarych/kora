import asyncio
import fcntl
import os
import stat
from collections.abc import Generator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import TextIO

from sqlalchemy import URL
from sqlalchemy.exc import DBAPIError

from kora.api.serving import sqlite_schema_ready_for_serving
from kora.cli.app import credential_output_available
from kora.client.personal import binding, state_root
from kora.db.bootstrap import (
    BootstrapOutcome,
    BootstrapResult,
    CredentialSource,
    default_credential,
    initialize,
    publish,
)
from kora.db.completion import complete
from kora.db.connection import (
    SQLITE_DRIVER,
    Database,
    DatabaseConfigurationError,
    DatabaseSettings,
    Dialect,
    SqliteOrdinaryUpgradeCurrent,
    SqliteOrdinaryUpgradeRefused,
    sqlite_connector,
)
from kora.db.first_claim_catalog import SqliteCatalogAcquisition
from kora.db.migrations import upgrade_database
from kora.observability import ProcessDiagnostics
from kora.protocols.time import Clock
from kora.runner.filesystem import (
    FilesystemError,
    open_created_directory,
    open_local_directory,
)
from kora.sqlite.driver import Error as SQLiteError
from kora.sqlite.driver import NativeRetirement


class StartupRefused(Exception):
    pass


class CredentialOutputRequired(StartupRefused):
    pass


class StateLocked(StartupRefused):
    pass


class GroupLeaderRequired(StartupRefused):
    pass


def _refuse_credential() -> str:
    raise CredentialOutputRequired


def existing_database(path: Path) -> bool:
    try:
        main = path.lstat()
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(main.st_mode)
        or stat.S_IMODE(main.st_mode) != 0o600
        or main.st_uid != os.getuid()
        or main.st_nlink != 1
    ):
        raise StartupRefused
    return True


def prepare_directory(parent: Path) -> tuple[DatabaseSettings, bool]:
    root = parent / ".kora-data"
    path = root / "kora.db"
    with closing(open_created_directory(root)):
        exists = existing_database(path)
        for name in ("artifacts", "workspaces"):
            open_created_directory(root / name).close()
    url = URL.create(SQLITE_DRIVER, database=str(path))
    return DatabaseSettings(url, Dialect.SQLITE), exists


async def require_current_installation(path: Path) -> None:
    preview = sqlite_connector(
        path, 1, ordinary_upgrade=lambda: True, catalog=SqliteCatalogAcquisition()
    )
    with NativeRetirement.observe(path) as settled:
        try:
            connection = await preview()
        except SqliteOrdinaryUpgradeCurrent:
            return
        else:
            await complete(connection.close())
            raise StartupRefused
        finally:
            await complete(settled())


async def prepare_database(
    settings: DatabaseSettings,
    exists: bool,
    clock: Clock,
    *,
    credentials: CredentialSource = default_credential,
) -> BootstrapResult:
    if exists:
        await require_current_installation(settings.sqlite_path)
    else:
        migration = Database(settings, observe_sqlite_serving=True)
        try:
            await upgrade_database(settings, lambda _: migration)
        finally:
            await complete(migration.close_sqlite_serving())
    database = Database(settings, observe_sqlite_serving=True)
    try:
        if not await sqlite_schema_ready_for_serving(database):
            raise StartupRefused
        result = await initialize(database, clock.now, credentials=credentials)
        if result.outcome is BootstrapOutcome.REFUSED:
            raise StartupRefused
        return result
    finally:
        await complete(database.close_sqlite_serving())


class CredentialOutput:
    def __init__(self, stream: TextIO) -> None:
        self.stream = stream

    def write(self, data: str, /) -> int:
        written = self.stream.write(data)
        if written != len(data):
            raise OSError("incomplete credential output")
        return written


def prepare_local_state(
    parent: Path, clock: Clock, diagnostics: ProcessDiagnostics, output: TextIO | None
) -> DatabaseSettings:
    try:
        settings, exists = prepare_directory(parent)
        writable = credential_output_available(output)
        if not writable and not exists:
            raise CredentialOutputRequired
        result = asyncio.run(
            prepare_database(
                settings,
                exists,
                clock,
                credentials=default_credential if writable else _refuse_credential,
            )
        )
    except (
        OSError,
        FilesystemError,
        DatabaseConfigurationError,
        DBAPIError,
        SQLiteError,
        SqliteOrdinaryUpgradeRefused,
    ) as error:
        raise StartupRefused from error
    if result.outcome is BootstrapOutcome.INITIALIZED and output is not None:
        with ExitStack() as masks:
            for value in (result.cli_credential, result.mcp_credential):
                if value is not None:
                    masks.callback(diagnostics.register_secret(value).release)
            publish(result, CredentialOutput(output))
            output.flush()
    return settings


@contextmanager
def personal_state_lock(
    parent: Path, managed_binding: str | None
) -> Generator[None, None, None]:
    if os.getpgrp() != os.getpid():
        raise GroupLeaderRequired
    open_data = (
        open_created_directory if managed_binding is None else open_local_directory
    )
    with closing(open_data(parent / ".kora-data")) as owner:
        try:
            fcntl.flock(owner.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise StateLocked from error
        if managed_binding is not None:
            with state_root(parent) as root:
                if binding(root, owner.descriptor, 2).hex() != managed_binding:
                    raise StartupRefused
        yield


@contextmanager
def own_personal_state(
    parent: Path,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
    output: TextIO | None,
    *,
    managed_binding: str | None = None,
) -> Generator[DatabaseSettings, None, None]:
    with personal_state_lock(parent, managed_binding):
        yield prepare_local_state(parent, clock, diagnostics, output)
