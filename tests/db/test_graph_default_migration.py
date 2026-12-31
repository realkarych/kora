import pytest
from alembic import command
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from kora.db.connection import Database, DatabaseSettings
from kora.db.graph_catalog import read_graph_entries
from kora.db.graph_deployment_reads import StoredGraphVersion
from kora.db.migrations import database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.tables import graph_default
from kora.db.team_authorization_v1 import TEAM_AUTHORIZATION_REVISION
from tests.db.seed import Seeder
from tests.db.test_graph_read_admission import insert_admission
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.db.test_team_authorization_migration import retained


@pytest.mark.asyncio
async def test_old_graph_keeps_its_latest_version_and_accepted_run(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, TEAM_AUTHORIZATION_REVISION)
    before = Database(settings)
    try:
        async with before.transaction() as writer:
            seed = Seeder(writer)
            ns = await seed.namespace()
            graph = await seed.graph(ns)
            first = await seed.graph_version(graph)
            second = await seed.graph_version(graph, number=2, value_encoding_version=1)
            await insert_admission(writer, second)
            await seed.run(ns, graph, first)
            history = await retained(writer)
        assert not await database_is_at_head(before)
        with pytest.raises(
            RuntimeError,
            match="restore a compatible backup to downgrade team authorization",
        ):
            async with before.migration_connection() as migrator:
                await migrator.run_sync(
                    lambda sync: command.downgrade(alembic_config(sync), "-1")
                )
    finally:
        await before.close()

    report = await upgrade_database(settings)
    after = Database(settings)
    try:
        ready = await database_is_at_head(after)
        async with after.read_snapshot() as reader:
            current = await retained(reader)
            entries = await read_graph_entries(reader, ns, limit=1)
            override = await reader.scalar(select(graph_default.c.number))
    finally:
        await after.close()

    assert (report.from_revision, report.to_revision, report.steps) == (
        TEAM_AUTHORIZATION_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        13,
    )
    assert ready
    assert current == history
    assert override is None
    assert entries[0].version == StoredGraphVersion(second, 2)


@pytest.mark.asyncio
async def test_graph_default_requires_an_existing_release_and_valid_schema(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph = await seed.graph(ns)
        other = await seed.graph(ns, "other")
        await seed.graph_version(other)

    with pytest.raises(IntegrityError):
        async with database.transaction() as writer:
            await writer.execute(
                insert(graph_default).values(graph_id=graph, number=1, **seed.stamps())
            )
    async with database.transaction() as writer:
        await writer.exec_driver_sql(
            "ALTER TABLE graph_default ADD COLUMN extra INTEGER"
        )

    assert not await database_is_at_head(database)
