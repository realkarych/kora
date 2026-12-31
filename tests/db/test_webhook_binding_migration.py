from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from kora.db.connection import Database, DatabaseSettings, SqliteOrdinaryUpgradeRefused
from kora.db.cron import DueCron, DueCronSweep, occurrence_key
from kora.db.graph_default_v1 import GRAPH_DEFAULT_REVISION
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.tables import graph_default, trigger_binding
from tests.db.seed import START, Seeder
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.support.databases import sqlite_settings


@pytest.mark.asyncio
async def test_weekly_binding_retains_its_version_and_cursor(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, GRAPH_DEFAULT_REVISION)
    before = Database(settings)
    try:
        async with before.transaction() as writer:
            seed = Seeder(writer)
            ns = await seed.namespace()
            graph = await seed.graph(ns)
            await seed.graph_version(graph)
            pinned = await seed.graph_version(graph, number=2, value_encoding_version=1)
            await writer.execute(
                insert(graph_default).values(graph_id=graph, number=1, **seed.stamps())
            )
            await writer.execute(
                insert(trigger_binding).values(
                    id=graph,
                    graph_id=graph,
                    kind="cron",
                    spec={
                        "version": 1,
                        "namespace_id": ns,
                        "graph_id": graph,
                        "owner": "author",
                        "token_id": seed.new_id(),
                        "team": False,
                        "schedule": {
                            "graph_version": f"gv_{pinned}",
                            "day": "tue",
                            "time": "12:00",
                            "timezone": "UTC",
                        },
                        "params_json": "{}",
                        "request_digest": "a" * 64,
                    },
                    binding_revision=3,
                    last_fired_key=occurrence_key(pinned, START - timedelta(weeks=1)),
                    observation={"version": 1, "event_id": seed.new_id()},
                    next_fire_at=START,
                    **seed.stamps(),
                )
            )
            previous = (
                await writer.execute(select(*tuple(trigger_binding.c)[:-1]))
            ).one()
        assert not await database_is_at_head(before)
        with pytest.raises(
            RuntimeError,
            match="restore a compatible backup to downgrade graph defaults",
        ):
            async with before.migration_connection() as migrator:
                await migrator.run_sync(
                    lambda sync: command.downgrade(alembic_config(sync), "-1")
                )
    finally:
        await before.close()

    report = await upgrade_database(settings)
    repeat = await upgrade_database(settings)
    after = Database(settings)
    try:
        ready = await database_is_at_head(after)
        async with after.read_snapshot() as reader:
            current = (await reader.execute(select(trigger_binding))).one()
            due = await DueCronSweep().next_due(reader, START)
            default = await reader.scalar(select(graph_default.c.number))
    finally:
        await after.close()

    assert (report.from_revision, report.to_revision, report.steps) == (
        GRAPH_DEFAULT_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        12,
    )
    assert repeat.steps == 0
    assert ready
    assert current == (*previous, None)
    assert due == DueCron(ns, graph, graph, 3, START)
    assert default == 1


@pytest.mark.asyncio
async def test_webhook_names_are_unique_within_one_graph(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        first = await seed.graph(ns)
        second = await seed.graph(ns, "other")
        webhook = insert(trigger_binding).values(
            kind="webhook", spec={}, binding_revision=1, **seed.stamps()
        )
        for graph, name in ((first, "push"), (first, "issue"), (second, "push")):
            await writer.execute(
                webhook.values(id=seed.new_id(), graph_id=graph, webhook_name=name)
            )
        duplicate = webhook.values(
            id=seed.new_id(), graph_id=first, webhook_name="push"
        )

    with pytest.raises(IntegrityError):
        async with database.transaction() as writer:
            await writer.execute(duplicate)

    async with database.read_snapshot() as reader:
        assert (
            await reader.scalars(
                select(trigger_binding.c.webhook_name).order_by(
                    trigger_binding.c.webhook_name
                )
            )
        ).all() == ["issue", "push", "push"]


@pytest.mark.asyncio
async def test_unleased_sqlite_cannot_add_webhook_bindings(tmp_path: Path) -> None:
    settings = sqlite_settings(tmp_path / "metadata.db")
    await prepare_revision(settings, GRAPH_DEFAULT_REVISION)
    database = Database(settings)
    try:
        with pytest.raises(SqliteOrdinaryUpgradeRefused):
            async with database.migration_connection() as writer:
                await writer.run_sync(
                    lambda sync: command.upgrade(alembic_config(sync), "head")
                )

        async with database.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == GRAPH_DEFAULT_REVISION
    finally:
        await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "DROP INDEX ix_trigger_binding_next_fire_at",
        "ALTER TABLE graph_default ADD COLUMN extra INTEGER",
    ],
)
async def test_refused_binding_upgrade_preserves_the_predecessor(
    empty_database_settings: DatabaseSettings, change: str
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, GRAPH_DEFAULT_REVISION)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            await writer.exec_driver_sql(change)
    finally:
        await database.close()

    with pytest.raises(RuntimeError, match="incompatible webhook binding predecessor"):
        await upgrade_database(settings)

    database = Database(settings)
    try:
        async with database.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == GRAPH_DEFAULT_REVISION
    finally:
        await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "ALTER TABLE trigger_binding ADD COLUMN extra INTEGER",
        "CREATE INDEX ix_trigger_binding_webhook_name ON trigger_binding "
        "(graph_id, webhook_name)",
        "CREATE UNIQUE INDEX ix_trigger_binding_webhook_name ON trigger_binding "
        "(graph_id, webhook_name) WHERE webhook_name IS NULL",
    ],
)
async def test_invalid_webhook_binding_schema_is_unavailable(
    database: Database, change: str
) -> None:
    assert await database_is_at_head(database)

    async with database.transaction() as writer:
        if change.startswith("CREATE"):
            await writer.exec_driver_sql("DROP INDEX ix_trigger_binding_webhook_name")
        await writer.exec_driver_sql(change)

    assert not await database_is_at_head(database)
