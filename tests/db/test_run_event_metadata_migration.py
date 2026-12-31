import asyncio
from typing import cast

import pytest
from alembic import command
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import Database, DatabaseSettings, Dialect
from kora.db.first_claim_basis import first_claim_basis_available
from kora.db.first_claim_catalog_v1 import CATALOG_TABLE_NAMES
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.run_event_page_v1 import (
    RUN_EVENT_REVISION,
    sqlite_run_event_page_available,
)
from kora.db.state_rotation_v1 import STATE_ROTATION_REVISION
from kora.db.tables import attempt_dispatcher
from kora.db.team_authorization_v1 import TABLES
from tests.db.closing import close_idle_sqlite_connections
from tests.db.test_db_upgrade_process import events, records, upgrade
from tests.engine.test_grant_history import legacy, seed
from tests.support.database_cases import database_cases
from tests.support.observability import run_python


async def populate_predecessor(database: Database) -> None:
    async with database.migration_connection() as connection:
        await connection.run_sync(
            lambda sync: command.upgrade(alembic_config(sync), "0033")
        )
    await legacy(database, await seed(database), range(1, 2))


async def native_catalog(connection: AsyncConnection) -> tuple[tuple[str, ...], bool]:
    tables = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
    index = (
        connection.dialect.name == "sqlite"
        and await sqlite_run_event_page_available(connection)
    )
    return tuple(sorted(tables)), index


@pytest.mark.asyncio
async def test_event_metadata_still_refuses_downgrade_at_0034(
    empty_database_settings: DatabaseSettings,
) -> None:
    database = Database(empty_database_settings)
    try:
        async with database.migration_connection() as migrator:
            await migrator.run_sync(
                lambda sync: command.upgrade(alembic_config(sync), RUN_EVENT_REVISION)
            )
        with pytest.raises(
            RuntimeError,
            match="^restore a compatible backup to downgrade event metadata$",
        ):
            async with database.migration_connection() as migrator:
                await migrator.run_sync(
                    lambda sync: command.downgrade(alembic_config(sync), "0033")
                )
        async with database.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == RUN_EVENT_REVISION
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_run_event_metadata_upgrade_preserves_claim_receipt_and_qualifies(
    empty_database_settings: DatabaseSettings,
) -> None:
    database = Database(empty_database_settings)
    try:
        await populate_predecessor(database)
        assert not await database_is_at_head(database)
        async with database.read_snapshot() as reader:
            predecessor = await first_claim_basis_available(reader)
            original = (await reader.execute(select(attempt_dispatcher))).one()
            old_catalog = await native_catalog(reader)

        if database.dialect is Dialect.POSTGRESQL:
            await asyncio.to_thread(
                assert_postgres_migration_is_independent, empty_database_settings
            )
        else:
            await database.close()
            migrated = await upgrade_database(empty_database_settings)
            repeated = await upgrade_database(empty_database_settings)
            assert (migrated.from_revision, migrated.to_revision, migrated.steps) == (
                "0033",
                STATE_ROTATION_REVISION,
                17,
            )
            assert repeated.steps == 0
        await database.close()
        database = Database(empty_database_settings)
        assert await database_is_at_head(database)
        async with database.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            available = await first_claim_basis_available(reader)
            current = (await reader.execute(select(attempt_dispatcher))).one()
            new_catalog = await native_catalog(reader)

        assert predecessor is available is True
        assert revision == STATE_ROTATION_REVISION
        assert current == original
        assert old_catalog[1] is False
        assert set(old_catalog[0]) <= set(new_catalog[0])
        added = set(new_catalog[0]) - set(old_catalog[0])
        expected: set[str] = (
            set(CATALOG_TABLE_NAMES) if database.dialect is Dialect.SQLITE else set()
        )
        assert added == expected | {name for name, _ in TABLES} | {
            "graph_default",
            "graph_protection",
            "release_candidate",
            "attempt_trace",
            "run_review",
            "judge_preference",
            "attempt_patch",
            "attempt_patch_payload",
            "run_repository_revision",
            "personal_publication_action",
            "publication_dedup",
            "personal_inbox_item",
            "personal_notification_delivery",
            "graph_rotation_state",
            "graph_state_entry",
            "fan_out_item",
            "experiment",
            "experiment_action",
            "experiment_ticket",
            "eval_action",
            "eval_job",
            "eval_observation",
            "eval_plan",
            "eval_suite",
        }
        assert new_catalog[1] is (database.dialect is Dialect.SQLITE)
    finally:
        await database.close()


POSTGRES_ORDINARY_MIGRATION = """
import asyncio
import os
import sys

import kora.__main__
from kora.db.connection import Database, Dialect, read_database_settings
from kora.db.migrations import database_is_at_head, upgrade_database
from kora.db.state_rotation_v1 import STATE_ROTATION_REVISION

async def exercise() -> None:
    settings = read_database_settings(os.environ)
    assert settings.dialect is Dialect.POSTGRESQL
    database = Database(settings)
    try:
        assert not await database_is_at_head(database)
        report = await upgrade_database(settings)
        assert (report.from_revision, report.to_revision, report.steps) == (
            "0033", STATE_ROTATION_REVISION, 17,
        )
        assert (await upgrade_database(settings)).steps == 0
        assert await database_is_at_head(database)
    finally:
        await database.close()

assert "kora.db.custody_native" not in sys.modules
asyncio.run(exercise())
assert "kora.db.custody_native" not in sys.modules
"""


def assert_postgres_migration_is_independent(settings: DatabaseSettings) -> None:
    result = run_python(
        ["-c", POSTGRES_ORDINARY_MIGRATION],
        {"KORA_DATABASE_URL": settings.url.render_as_string(hide_password=False)},
    )
    assert result.code == 0, result.stderr.decode()


@pytest.mark.asyncio
async def test_run_event_upgrade_refuses_exact_private_0034_and_preserves_database(
    empty_database_settings: DatabaseSettings,
) -> None:
    database = Database(empty_database_settings)
    try:
        await populate_predecessor(database)
        async with database.transaction() as writer:
            await writer.execute(
                text("UPDATE alembic_version SET version_num = '0034'")
            )
        async with database.read_snapshot() as reader:
            before = await native_catalog(reader)
            original = (await reader.execute(select(attempt_dispatcher))).one()

        await close_idle_sqlite_connections(database)
        result = await asyncio.to_thread(
            upgrade,
            {
                "KORA_DATABASE_URL": empty_database_settings.url.render_as_string(
                    hide_password=False
                ),
            },
        )
        async with database.read_snapshot() as reader:
            state = await native_catalog(reader)
            revision = await reader.run_sync(current_revision)
            current = (await reader.execute(select(attempt_dispatcher))).one()
            with pytest.raises(
                ClaimSourcesRejected, match="claim sources are unavailable"
            ):
                await first_claim_basis_available(reader)

        migration_failure = next(
            record
            for record in records(result)
            if record["event"] == "db.migration.failed"
        )
        chain = cast(list[dict[str, object]], migration_failure["exception"])
        refusal = (
            "SqliteOrdinaryUpgradeRefused"
            if database.dialect is Dialect.SQLITE
            else "ResolutionError"
        )
        assert any(item["type"] == refusal for item in chain)
        assert "db.migration.finished" not in events(result)
        assert result.code == 70
        assert result.stdout == b""
        assert revision == "0034"
        assert state == before
        assert current == original
    finally:
        await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("database_kind", "statement"),
    database_cases(
        sqlite=("ALTER TABLE event DROP COLUMN actor", None),
        postgresql=(
            "ALTER TABLE event DROP COLUMN actor",
            "DROP INDEX ix_event_run_id_id",
            "ALTER TABLE event DROP CONSTRAINT ck_event_namespace_scope",
        ),
    ),
    ids=lambda value: "drop-page-index" if value is None else None,
)
async def test_run_event_successor_claim_refuses_wrong_native_shape(
    database: Database,
    statement: str | None,
) -> None:
    async with database.read_snapshot() as reader:
        assert await reader.run_sync(current_revision) == STATE_ROTATION_REVISION
        assert await first_claim_basis_available(reader)
    async with database.transaction() as writer:
        if database.dialect is Dialect.SQLITE:
            await writer.execute(text("DROP INDEX ix_event_run_page_bounded"))
        if statement is not None:
            await writer.execute(text(statement))

    async with database.read_snapshot() as reader:
        with pytest.raises(ClaimSourcesRejected, match="claim sources are unavailable"):
            await first_claim_basis_available(reader)

        assert await reader.run_sync(current_revision) == STATE_ROTATION_REVISION
