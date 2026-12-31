import asyncio
import os
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from threading import Lock
from time import perf_counter

from sqlalchemy import Connection

from kora.db import (
    DB_COMPONENT,
    DB_LOGGER_NAME,
    MIGRATION_FAILED,
    MIGRATION_FINISHED,
    MIGRATION_STARTED,
)
from kora.db.artifact_reads_schema import artifact_reads_available
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import (
    SQLITE_BUSY_TIMEOUT_SECONDS,
    SQLITE_ORDINARY_UPGRADE_LEASE,
    Database,
    DatabaseSettings,
    Dialect,
    SqliteOrdinaryUpgradeCurrent,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.first_claim_catalog import sqlite_catalog_matches
from kora.db.graph_default_schema import graph_default_available
from kora.db.migrations.environment import (
    MigrationReport,
    alembic_config,
    bound_lock_waits,
    current_revision,
    head_revision,
    schema_differences,
    upgrade_to_head,
)
from kora.db.run_list_schema import run_list_available
from kora.db.state_rotation_v1 import STATE_ROTATION_REVISION
from kora.db.team_authorization_schema import (
    attempt_patches_available,
    attempt_traces_available,
    evaluations_available,
    experiments_available,
    judge_preferences_available,
    personal_publication_available,
    protection_available,
    run_reviews_available,
    run_revisions_available,
    state_rotation_available,
    team_authorization_available,
)
from kora.db.webhook_binding_schema import webhook_binding_available
from kora.observability import ComponentLogger, current_diagnostics

BASE_REVISION: str = "base"


def migration_logger() -> ComponentLogger | None:
    diagnostics = current_diagnostics()
    if diagnostics is None:
        return None
    return diagnostics.logger(DB_COMPONENT, name=DB_LOGGER_NAME)


def upgrade_with_diagnostics(connection: Connection) -> MigrationReport:
    log = migration_logger()
    bound_lock_waits(connection)
    if log is not None:
        from_revision = current_revision(connection)
        log.emit(
            MIGRATION_STARTED,
            dialect=connection.dialect.name,
            from_revision=BASE_REVISION if from_revision is None else from_revision,
            to_revision=head_revision(alembic_config(connection)),
        )
    return upgrade_to_head(connection)


def record_finished(report: MigrationReport, started: float) -> MigrationReport:
    log = migration_logger()
    if log is not None:
        log.emit(
            MIGRATION_FINISHED,
            dialect=report.dialect,
            revision=report.to_revision,
            steps=report.steps,
            duration_ms=(perf_counter() - started) * 1000,
        )
    return report


OpenDatabase = Callable[[DatabaseSettings], Database]


@dataclass(slots=True)
class _UpgradeTurn:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


_turns: dict[tuple[asyncio.AbstractEventLoop, str], _UpgradeTurn] = {}
_guard = Lock()


@asynccontextmanager
async def _migration_turn(settings: DatabaseSettings) -> AsyncGenerator[None]:
    if settings.dialect is not Dialect.SQLITE:
        yield
        return
    key = asyncio.get_running_loop(), os.path.abspath(settings.sqlite_path)
    with _guard:
        turn = _turns.setdefault(key, _UpgradeTurn())
        turn.users += 1
    try:
        try:
            async with asyncio.timeout(SQLITE_BUSY_TIMEOUT_SECONDS):
                await turn.lock.acquire()
        except TimeoutError:
            raise SqliteOrdinaryUpgradeRefused from None
        try:
            yield
        finally:
            turn.lock.release()
    finally:
        with _guard:
            turn.users -= 1
            if turn.users == 0:
                del _turns[key]


def require_installed_schema(database: Database) -> None:
    if database.dialect is Dialect.POSTGRESQL:
        database.require_installed_schema(head_revision(alembic_config()))


def is_current_revision(connection: Connection) -> bool:
    return current_revision(connection) == head_revision(alembic_config(connection))


async def database_is_at_head(database: Database) -> bool:
    async with database.read_transaction() as connection:
        if not await connection.run_sync(is_current_revision):
            return False
        try:
            if not await team_authorization_available(connection):
                return False
        except ClaimSourcesRejected:
            return False
        if not await graph_default_available(connection):
            return False
        if not await connection.run_sync(webhook_binding_available):
            return False
        if not await connection.run_sync(artifact_reads_available):
            return False
        if (
            not await connection.run_sync(evaluations_available)
            or not await connection.run_sync(protection_available)
            or not await connection.run_sync(experiments_available)
            or not await connection.run_sync(attempt_traces_available)
            or not await connection.run_sync(run_reviews_available)
            or not await connection.run_sync(judge_preferences_available)
            or not await connection.run_sync(attempt_patches_available)
            or not await connection.run_sync(run_revisions_available)
            or not await connection.run_sync(personal_publication_available)
            or not await connection.run_sync(state_rotation_available)
        ):
            return False
        if not await connection.run_sync(run_list_available):
            return False
        return database.dialect is not Dialect.SQLITE or await sqlite_catalog_matches(
            connection, expected=True
        )


async def upgrade_database(
    settings: DatabaseSettings, open_database: OpenDatabase = Database
) -> MigrationReport:
    started = perf_counter()
    try:
        async with _migration_turn(settings):
            return await _upgrade(settings, open_database, started)
    except Exception as error:
        log = migration_logger()
        if log is not None:
            log.emit(MIGRATION_FAILED, dialect=str(settings.dialect), exception=error)
        raise


async def _upgrade(
    settings: DatabaseSettings, open_database: OpenDatabase, started: float
) -> MigrationReport:
    database: Database | None = None
    ordinary_upgrade = False
    try:
        database = open_database(settings)
        ordinary_upgrade = (
            settings.dialect is Dialect.SQLITE
            and head_revision(alembic_config()) == STATE_ROTATION_REVISION
        )
        async with database.migration_connection(
            ordinary_upgrade=ordinary_upgrade
        ) as connection:
            if ordinary_upgrade and (
                connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True
                or not connection.in_transaction()
            ):
                raise SqliteOrdinaryUpgradeRefused
            report = await connection.run_sync(upgrade_with_diagnostics)
        return record_finished(report, started)
    except SqliteOrdinaryUpgradeCurrent:
        if not ordinary_upgrade:
            raise
        revision = STATE_ROTATION_REVISION
        dialect = str(Dialect.SQLITE)
        log = migration_logger()
        if log is not None:
            log.emit(
                MIGRATION_STARTED,
                dialect=dialect,
                from_revision=revision,
                to_revision=revision,
            )
        return record_finished(MigrationReport(dialect, revision, revision, 0), started)
    finally:
        if database is not None:
            await database.close()


__all__ = [
    "MigrationReport",
    "current_revision",
    "database_is_at_head",
    "require_installed_schema",
    "schema_differences",
    "upgrade_database",
    "upgrade_to_head",
    "upgrade_with_diagnostics",
]
