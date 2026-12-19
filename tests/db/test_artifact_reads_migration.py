from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import text

from kora.db.artifact_reads_schema import artifact_reads_available
from kora.db.artifact_reads_v1 import (
    ARTIFACT_LINEAGE_DOWNSTREAM_INDEX,
    ARTIFACT_READS_REVISION,
    ARTIFACT_RUN_STATUS_INDEX,
)
from kora.db.connection import Database, DatabaseSettings, SqliteOrdinaryUpgradeRefused
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.team_authorization_schema import team_authorization_available
from kora.db.webhook_binding_schema import webhook_binding_available
from kora.db.webhook_binding_v1 import WEBHOOK_BINDING_REVISION
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.support.databases import sqlite_settings


@pytest.mark.asyncio
async def test_artifact_reads_migration_upgrades_downgrades_and_reupgrades(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, WEBHOOK_BINDING_REVISION)
    before = Database(settings)
    try:
        async with before.read_snapshot() as reader:
            pre_rev = await reader.run_sync(current_revision)
            pre_previous = await reader.run_sync(
                lambda sync: artifact_reads_available(sync, previous=True)
            )
            pre_webhook = await reader.run_sync(webhook_binding_available)
            pre_team = await team_authorization_available(reader)
        pre_head = await database_is_at_head(before)
    finally:
        await before.close()

    report = await upgrade_database(settings)
    repeat = await upgrade_database(settings)
    after = Database(settings)
    try:
        head_up = await database_is_at_head(after)
        async with after.read_snapshot() as reader:
            up_rev = await reader.run_sync(current_revision)
            up_available = await reader.run_sync(artifact_reads_available)
            up_team = await team_authorization_available(reader)
        async with after.migration_connection() as migrator:
            await migrator.run_sync(
                lambda sync: command.downgrade(alembic_config(sync), "-1")
            )
        head_down = await database_is_at_head(after)
        async with after.read_snapshot() as reader:
            down_rev = await reader.run_sync(current_revision)
            down_previous = await reader.run_sync(
                lambda sync: artifact_reads_available(sync, previous=True)
            )
            down_webhook = await reader.run_sync(webhook_binding_available)
    finally:
        await after.close()

    reupgraded = await upgrade_database(settings)
    final_db = Database(settings)
    try:
        final_head = await database_is_at_head(final_db)
        async with final_db.read_snapshot() as reader:
            final_available = await reader.run_sync(artifact_reads_available)
    finally:
        await final_db.close()

    assert pre_rev == WEBHOOK_BINDING_REVISION
    assert pre_previous is True
    assert pre_webhook is True
    assert pre_team is True
    assert pre_head is False
    assert (report.from_revision, report.to_revision, report.steps) == (
        WEBHOOK_BINDING_REVISION,
        ARTIFACT_READS_REVISION,
        1,
    )
    assert repeat.steps == 0
    assert head_up is True
    assert up_rev == ARTIFACT_READS_REVISION
    assert up_available is True
    assert up_team is True
    assert head_down is False
    assert down_rev == WEBHOOK_BINDING_REVISION
    assert down_previous is True
    assert down_webhook is True
    assert (reupgraded.from_revision, reupgraded.to_revision, reupgraded.steps) == (
        WEBHOOK_BINDING_REVISION,
        ARTIFACT_READS_REVISION,
        1,
    )
    assert final_head is True
    assert final_available is True


@pytest.mark.asyncio
async def test_unleased_sqlite_cannot_add_artifact_read_indexes(tmp_path: Path) -> None:
    settings = sqlite_settings(tmp_path / "metadata.db")
    await prepare_revision(settings, WEBHOOK_BINDING_REVISION)
    database = Database(settings)
    try:
        with pytest.raises(SqliteOrdinaryUpgradeRefused):
            async with database.migration_connection() as writer:
                await writer.run_sync(
                    lambda sync: command.upgrade(alembic_config(sync), "head")
                )

        async with database.read_snapshot() as reader:
            rev = await reader.run_sync(current_revision)
    finally:
        await database.close()

    assert rev == WEBHOOK_BINDING_REVISION


@pytest.mark.asyncio
async def test_refused_artifact_reads_upgrade_preserves_predecessor(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, WEBHOOK_BINDING_REVISION)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            await writer.execute(
                text(
                    f"CREATE INDEX {ARTIFACT_RUN_STATUS_INDEX} "
                    "ON artifact_version (run_id)"
                )
            )
    finally:
        await database.close()

    with pytest.raises(RuntimeError, match="incompatible artifact reads predecessor"):
        await upgrade_database(settings)

    database = Database(settings)
    try:
        async with database.read_snapshot() as reader:
            rev = await reader.run_sync(current_revision)
    finally:
        await database.close()

    assert rev == WEBHOOK_BINDING_REVISION


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dropped", "replacement"),
    [
        (
            ARTIFACT_RUN_STATUS_INDEX,
            f"CREATE INDEX {ARTIFACT_RUN_STATUS_INDEX} "
            "ON artifact_version (run_id, id)",
        ),
        (
            ARTIFACT_LINEAGE_DOWNSTREAM_INDEX,
            f"CREATE INDEX {ARTIFACT_LINEAGE_DOWNSTREAM_INDEX} "
            "ON artifact_lineage (consumed_artifact_version_id, artifact_version_id)",
        ),
    ],
)
async def test_invalid_artifact_reads_schema_is_unavailable(
    database: Database, dropped: str, replacement: str
) -> None:
    initial_head = await database_is_at_head(database)

    async with database.transaction() as writer:
        await writer.execute(text(f"DROP INDEX {dropped}"))
        await writer.execute(text(replacement))

    corrupted_head = await database_is_at_head(database)

    assert initial_head is True
    assert corrupted_head is False
