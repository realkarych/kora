from collections.abc import Callable
from time import perf_counter

from sqlalchemy import Connection

from kora.db import (
    DB_COMPONENT,
    DB_LOGGER_NAME,
    MIGRATION_FAILED,
    MIGRATION_FINISHED,
    MIGRATION_STARTED,
)
from kora.db.connection import (
    SQLITE_ORDINARY_UPGRADE_LEASE,
    Database,
    DatabaseSettings,
    Dialect,
    SqliteOrdinaryUpgradeCurrent,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.first_claim_catalog import sqlite_catalog_matches
from kora.db.first_claim_catalog_v1 import FIRST_CLAIM_CATALOG_REVISION
from kora.db.migrations.environment import (
    MigrationReport,
    alembic_config,
    bound_lock_waits,
    current_revision,
    head_revision,
    schema_differences,
    upgrade_to_head,
)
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


def is_current_revision(connection: Connection) -> bool:
    return current_revision(connection) == head_revision(alembic_config(connection))


async def database_is_at_head(database: Database) -> bool:
    async with database.read_transaction() as connection:
        if not await connection.run_sync(is_current_revision):
            return False
        return database.dialect is not Dialect.SQLITE or await sqlite_catalog_matches(
            connection, expected=True
        )


async def upgrade_database(
    settings: DatabaseSettings, open_database: OpenDatabase = Database
) -> MigrationReport:
    database: Database | None = None
    started = perf_counter()
    ordinary_upgrade = False
    try:
        database = open_database(settings)
        ordinary_upgrade = (
            settings.dialect is Dialect.SQLITE
            and head_revision(alembic_config()) == FIRST_CLAIM_CATALOG_REVISION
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
        revision = FIRST_CLAIM_CATALOG_REVISION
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
    except Exception as error:
        log = migration_logger()
        if log is not None:
            log.emit(MIGRATION_FAILED, dialect=str(settings.dialect), exception=error)
        raise
    finally:
        if database is not None:
            await database.close()


__all__ = [
    "MigrationReport",
    "current_revision",
    "database_is_at_head",
    "schema_differences",
    "upgrade_database",
    "upgrade_to_head",
    "upgrade_with_diagnostics",
]
