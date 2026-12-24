import asyncio
import fcntl
import os
import stat
from collections.abc import Generator
from contextlib import ExitStack, closing, contextmanager, nullcontext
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
    DirectoryAnchor,
    FilesystemError,
    create_directory,
    open_created_directory,
    open_local_directory,
    open_private_directory,
    require_local_filesystem,
)
from kora.sqlite.driver import Error as SQLiteError
from kora.sqlite.driver import NativeRetirement


class StartupRefused(Exception):
    pass


class DatabaseUpgradeRequired(StartupRefused):
    pass


class CredentialOutputRequired(StartupRefused):
    pass


class StateLocked(StartupRefused):
    pass


class GroupLeaderRequired(StartupRefused):
    pass


def _refuse_credential() -> str:
    raise CredentialOutputRequired


def existing_database(path: Path | str, *, directory: int | None = None) -> bool:
    try:
        main = os.stat(path, dir_fd=directory, follow_symlinks=False)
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


def require_data_directory(root: Path, owner: DirectoryAnchor) -> None:
    owner.verify()
    with closing(open_local_directory(root)) as current:
        if current.identity != owner.identity or current.ancestors != owner.ancestors:
            raise StartupRefused


def prepare_directory(
    parent: Path, *, owner: DirectoryAnchor | None = None
) -> tuple[DatabaseSettings, bool]:
    root = parent / ".kora-data"
    path = root / "kora.db"
    with (
        closing(open_created_directory(root)) if owner is None else nullcontext(owner)
    ) as data:
        require_data_directory(root, data)
        exists = existing_database(path.name, directory=data.descriptor)
        for name in ("artifacts", "workspaces"):
            try:
                child = create_directory(data, name)
            except FileExistsError:
                child = open_private_directory(data, name)
            with closing(child):
                require_local_filesystem(child.descriptor)
    url = URL.create(SQLITE_DRIVER, database=str(path))
    return DatabaseSettings(url, Dialect.SQLITE), exists


async def require_current_installation(
    path: Path, directory: int | None = None
) -> None:
    preview = sqlite_connector(
        path,
        1,
        ordinary_upgrade=lambda: True,
        catalog=SqliteCatalogAcquisition(),
        directory=directory,
    )
    with NativeRetirement.observe(path) as settled:
        try:
            connection = await preview()
        except SqliteOrdinaryUpgradeCurrent:
            return
        else:
            await complete(connection.close())
            raise DatabaseUpgradeRequired
        finally:
            await complete(settled())


async def prepare_database(
    settings: DatabaseSettings,
    exists: bool,
    clock: Clock,
    *,
    credentials: CredentialSource = default_credential,
    owner: DirectoryAnchor | None = None,
) -> BootstrapResult:
    directory = None
    if owner is not None:
        require_data_directory(settings.sqlite_path.parent, owner)
        directory = owner.descriptor
    if exists:
        await require_current_installation(settings.sqlite_path, directory)
    else:
        migration = Database(
            settings, observe_sqlite_serving=True, sqlite_directory=directory
        )
        try:
            await upgrade_database(settings, lambda _: migration)
        finally:
            await complete(migration.close_sqlite_serving())
    database = Database(
        settings, observe_sqlite_serving=True, sqlite_directory=directory
    )
    try:
        if not await sqlite_schema_ready_for_serving(database):
            raise StartupRefused
        if owner is not None:
            require_data_directory(settings.sqlite_path.parent, owner)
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
    parent: Path,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
    output: TextIO | None,
    *,
    owner: DirectoryAnchor | None = None,
) -> DatabaseSettings:
    try:
        settings, exists = prepare_directory(parent, owner=owner)
        writable = credential_output_available(output)
        if not writable and not exists:
            raise CredentialOutputRequired
        result = asyncio.run(
            prepare_database(
                settings,
                exists,
                clock,
                credentials=default_credential if writable else _refuse_credential,
                owner=owner,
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
    if owner is not None:
        try:
            require_data_directory(settings.sqlite_path.parent, owner)
        except (OSError, FilesystemError) as error:
            raise StartupRefused from error
    return settings


@contextmanager
def personal_state_lock(
    parent: Path, managed_binding: str | None
) -> Generator[DirectoryAnchor, None, None]:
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
        yield owner


@contextmanager
def own_personal_state(
    parent: Path,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
    output: TextIO | None,
    *,
    managed_binding: str | None = None,
) -> Generator[DatabaseSettings, None, None]:
    with personal_state_lock(parent, managed_binding) as owner:
        yield prepare_local_state(parent, clock, diagnostics, output, owner=owner)
