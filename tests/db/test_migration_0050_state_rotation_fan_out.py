import asyncio

import pytest
from sqlalchemy import Connection, event, insert, inspect
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.util import await_

from kora.db.connection import Database, DatabaseSettings
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.state_rotation_v1 import STATE_ROTATION_REVISION, TABLES
from kora.db.tables import fan_out_item, graph_rotation_state, graph_state_entry
from kora.db.team_authorization_schema import state_rotation_available
from tests.db.cancel_cause_support import migration_lock_count
from tests.db.closing import CONDITION_DEADLINE_SECONDS, ConnectionLedger
from tests.db.seed import Seeder
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.db.test_postgres_migration_settings import owned_database


@pytest.mark.asyncio
async def test_upgrade_from_personal_publication(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, PERSONAL_PUBLICATION_REVISION)

    report = await upgrade_database(settings)
    rerun = await upgrade_database(settings)
    async with owned_database(settings) as database:
        current = await database_is_at_head(database)
        async with database.read_snapshot() as reader:
            names = await reader.run_sync(lambda sync: inspect(sync).get_table_names())
            valid = await reader.run_sync(state_rotation_available)

    assert current
    assert valid
    assert (report.from_revision, report.to_revision, report.steps) == (
        PERSONAL_PUBLICATION_REVISION,
        STATE_ROTATION_REVISION,
        1,
    )
    assert rerun.steps == 0
    assert {name for name, _ in TABLES} <= set(names)


@pytest.mark.asyncio
async def test_conflicting_state_preserves_0049(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, PERSONAL_PUBLICATION_REVISION)
    async with owned_database(settings) as database, database.transaction() as writer:
        await writer.exec_driver_sql("CREATE TABLE graph_state_entry (id TEXT)")

    with pytest.raises(RuntimeError, match="incompatible state rotation predecessor"):
        await upgrade_database(settings)
    async with owned_database(settings) as database, database.read_snapshot() as reader:
        revision = await reader.run_sync(current_revision)
        available = await reader.run_sync(state_rotation_available)

    assert revision == PERSONAL_PUBLICATION_REVISION
    assert not available


@pytest.mark.asyncio
async def test_cancel_during_item_creation_rolls_back_all_tables(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, PERSONAL_PUBLICATION_REVISION)
    migrating = Database(settings)
    ledger = ConnectionLedger(migrating)
    created = asyncio.Event()
    release = asyncio.Event()

    def pause(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.lstrip().startswith("CREATE TABLE fan_out_item "):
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
            absent = await reader.run_sync(state_rotation_available, previous=True)
        held = await migration_lock_count(reopened)
    retry = await upgrade_database(settings)

    assert task.cancelled()
    assert ledger.opened == ledger.closed
    assert held == ledger.outstanding == migrating.units_in_flight() == 0
    assert revision == PERSONAL_PUBLICATION_REVISION
    assert absent
    assert retry.steps == 1
    assert retry.to_revision == STATE_ROTATION_REVISION


@pytest.mark.asyncio
async def test_state_and_item_constraints(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph = await seed.graph(ns)
        version = await seed.graph_version(graph)
        run_id = await seed.run(ns, graph, version)
        owner = await seed.node(run_id, "batch")
        entry = insert(graph_state_entry).values(
            namespace_id=ns,
            graph_id=graph,
            state_key="seen",
            entry_key="key",
            value_json={"ok": True},
            **seed.stamps(),
        )
        item = insert(fan_out_item).values(
            run_id=run_id,
            fan_out_node_instance_id=owner,
            item_index=0,
            item_digest="f" * 64,
            child_node_prefix="a",
            status="pending",
            attempts=0,
            **seed.stamps(),
        )
        rotation = insert(graph_rotation_state).values(
            namespace_id=ns,
            graph_id=graph,
            selection_count=0,
            updated_at=seed.clock.now(),
        )

        invalid = (
            entry.values(state_key="s" * 65),
            entry.values(entry_key="x" * 257),
            entry.values(value_json={"x": "a" * 65536}),
            item.values(item_index=64),
            item.values(attempts=-1),
            item.values(status="unknown"),
            rotation.values(selection_count=-1),
        )
        for statement in invalid:
            with pytest.raises((IntegrityError, DBAPIError)):
                async with writer.begin_nested():
                    await writer.execute(statement)
        for valid in (entry, item, rotation):
            await writer.execute(valid)

        for duplicate in (entry, item, rotation):
            with pytest.raises(IntegrityError):
                async with writer.begin_nested():
                    await writer.execute(duplicate)
