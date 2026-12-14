import asyncio
import os
import stat
from contextlib import ExitStack, closing
from pathlib import Path
from typing import TextIO

from sqlalchemy import URL
from sqlalchemy.exc import DBAPIError

from kora.api.serving import sqlite_schema_ready_for_serving
from kora.db.bootstrap import BootstrapOutcome, BootstrapResult, initialize, publish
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
from kora.runner.filesystem import FilesystemError, open_created_directory
from kora.sqlite.driver import Error as SQLiteError
from kora.sqlite.driver import NativeRetirement


class StartupRefused(Exception):
    pass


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
    settings: DatabaseSettings, exists: bool, clock: Clock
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
        result = await initialize(database, clock.now)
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
        result = asyncio.run(prepare_database(settings, exists, clock))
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
