import asyncio

import pytest
from sqlalchemy import Connection, event, inspect
from sqlalchemy.util import await_

from kora.db.connection import Database, DatabaseSettings
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.personal_publication_v1 import TABLES
from kora.db.run_revisions import RUNTIME_FOUNDATIONS_REVISION
from kora.db.state_rotation_v1 import STATE_ROTATION_REVISION
from kora.db.team_authorization_schema import personal_publication_available
from tests.db.cancel_cause_support import migration_lock_count
from tests.db.closing import CONDITION_DEADLINE_SECONDS, ConnectionLedger
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.db.test_postgres_migration_settings import owned_database


@pytest.mark.asyncio
async def test_upgrade_from_runtime_foundations(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, RUNTIME_FOUNDATIONS_REVISION)

    report = await upgrade_database(settings)
    rerun = await upgrade_database(settings)
    async with owned_database(settings) as database:
        current = await database_is_at_head(database)
        async with database.read_snapshot() as reader:
            names = await reader.run_sync(lambda sync: inspect(sync).get_table_names())
            valid = await reader.run_sync(personal_publication_available)

    assert current
    assert valid
    assert (report.from_revision, report.to_revision, report.steps) == (
        RUNTIME_FOUNDATIONS_REVISION,
        STATE_ROTATION_REVISION,
        2,
    )
    assert rerun.steps == 0
    assert {name for name, _ in TABLES} <= set(names)


@pytest.mark.asyncio
async def test_conflicting_inbox_preserves_0048(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, RUNTIME_FOUNDATIONS_REVISION)
    async with owned_database(settings) as database, database.transaction() as writer:
        await writer.exec_driver_sql("CREATE TABLE personal_inbox_item (id TEXT)")

    with pytest.raises(
        RuntimeError, match="incompatible personal publication predecessor"
    ):
        await upgrade_database(settings)
    async with owned_database(settings) as database, database.read_snapshot() as reader:
        revision = await reader.run_sync(current_revision)
        available = await reader.run_sync(personal_publication_available)

    assert revision == RUNTIME_FOUNDATIONS_REVISION
    assert not available


@pytest.mark.asyncio
async def test_cancel_during_outbox_creation_rolls_back_all_tables(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, RUNTIME_FOUNDATIONS_REVISION)
    migrating = Database(settings)
    ledger = ConnectionLedger(migrating)
    created = asyncio.Event()
    release = asyncio.Event()

    def pause(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.lstrip().startswith(
            "CREATE TABLE personal_notification_delivery "
        ):
            created.set()
            await_(release.wait())

    engine = migrating.writer_engine.sync_engine
    event.listen(engine, "after_cursor_execute", pause)

    try:
        async with (
            asyncio.timeout(CONDITION_DEADLINE_SECONDS),
            asyncio.TaskGroup() as group,
        ):
            task = group.create_task(upgrade_database(settings, lambda _: migrating))
            await created.wait()
            task.cancel()
    finally:
        release.set()
        event.remove(engine, "after_cursor_execute", pause)
    async with owned_database(settings) as reopened:
        async with reopened.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            absent = await reader.run_sync(
                personal_publication_available, previous=True
            )
        held = await migration_lock_count(reopened)
    retry = await upgrade_database(settings)

    assert task.cancelled()
    assert ledger.opened == ledger.closed
    assert held == ledger.outstanding == migrating.units_in_flight() == 0
    assert revision == RUNTIME_FOUNDATIONS_REVISION
    assert absent
    assert retry.steps == 2
    assert retry.to_revision == STATE_ROTATION_REVISION
