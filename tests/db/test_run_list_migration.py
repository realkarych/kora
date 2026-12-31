from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import select, text

from kora.db.artifact_reads_v1 import ARTIFACT_READS_REVISION
from kora.db.connection import (
    Database,
    DatabaseSettings,
    Dialect,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.run_list_schema import run_list_available
from kora.db.run_list_v1 import RUN_LIST_INDEX, RUN_LIST_REVISION
from kora.db.tables import run
from tests.db.seed import START, Seeder
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.support.databases import sqlite_settings


@pytest.mark.asyncio
async def test_run_list_upgrade_preserves_existing_runs_and_refuses_downgrade(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, ARTIFACT_READS_REVISION)
    before = Database(settings)
    try:
        async with before.transaction() as writer:
            seed = Seeder(writer)
            namespace = await seed.namespace()
            graph = await seed.graph(namespace)
            version = await seed.graph_version(graph)
            await seed.run(namespace, graph, version)
            original = (await writer.execute(select(run))).one()
            absent = await writer.run_sync(
                lambda sync: run_list_available(sync, previous=True)
            )
    finally:
        await before.close()

    report = await upgrade_database(settings)
    repeat = await upgrade_database(settings)
    after = Database(settings)
    try:
        with pytest.raises(
            RuntimeError,
            match="^restore a compatible backup to downgrade personal publication$",
        ):
            async with after.migration_connection() as migrator:
                await migrator.run_sync(
                    lambda sync: command.downgrade(
                        alembic_config(sync), ARTIFACT_READS_REVISION
                    )
                )
        ready = await database_is_at_head(after)
        async with after.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            present = await reader.run_sync(run_list_available)
            preserved = (await reader.execute(select(run))).one()
    finally:
        await after.close()

    assert absent
    assert (report.from_revision, report.to_revision, report.steps) == (
        ARTIFACT_READS_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        10,
    )
    assert repeat.steps == 0
    assert ready
    assert present
    assert revision == PERSONAL_PUBLICATION_REVISION
    assert preserved == original


@pytest.mark.asyncio
async def test_unleased_sqlite_cannot_add_run_list_index(tmp_path: Path) -> None:
    settings = sqlite_settings(tmp_path / "metadata.db")
    await prepare_revision(settings, ARTIFACT_READS_REVISION)
    database = Database(settings)

    try:
        with pytest.raises(SqliteOrdinaryUpgradeRefused):
            async with database.migration_connection() as writer:
                await writer.run_sync(
                    lambda sync: command.upgrade(
                        alembic_config(sync), RUN_LIST_REVISION
                    )
                )
        async with database.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            present = await reader.run_sync(run_list_available)
    finally:
        await database.close()

    assert revision == ARTIFACT_READS_REVISION
    assert not present


@pytest.mark.asyncio
async def test_run_list_upgrade_refuses_conflicting_index(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, ARTIFACT_READS_REVISION)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            await writer.exec_driver_sql(
                f"CREATE INDEX {RUN_LIST_INDEX} ON run (namespace_id, id)"
            )
    finally:
        await database.close()

    with pytest.raises(RuntimeError, match="incompatible run list predecessor"):
        await upgrade_database(settings)
    reopened = Database(settings)
    try:
        async with reopened.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
    finally:
        await reopened.close()

    assert revision == ARTIFACT_READS_REVISION


@pytest.mark.asyncio
async def test_run_list_rejects_wrong_index_order_at_head(database: Database) -> None:
    async with database.transaction() as writer:
        await writer.exec_driver_sql(f"DROP INDEX {RUN_LIST_INDEX}")
        await writer.exec_driver_sql(
            f"CREATE INDEX {RUN_LIST_INDEX} ON run (namespace_id, id, created_at)"
        )

    ready = await database_is_at_head(database)

    assert not ready


@pytest.mark.asyncio
async def test_bounded_namespace_run_list_uses_index_without_sort(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder.at(writer, START)
        namespace = await seed.namespace()
        graph = await seed.graph(namespace)
        version = await seed.graph_version(graph)
        await seed.runs(namespace, graph, version, 512)
        seed.clock.advance(1)
        newest = await seed.runs(namespace, graph, version, 16)
        other = await seed.namespace("other")
        other_graph = await seed.graph(other)
        other_version = await seed.graph_version(other_graph)
        await seed.runs(other, other_graph, other_version, 512)
        await writer.exec_driver_sql("ANALYZE run")
    sqlite = database.dialect is Dialect.SQLITE
    prefix = "EXPLAIN QUERY PLAN " if sqlite else "EXPLAIN (COSTS OFF) "
    query = (
        "SELECT id, created_at, status FROM run WHERE namespace_id = :namespace "
        "ORDER BY created_at DESC, id DESC LIMIT 10"
    )
    parameters = {"namespace": namespace}

    async with database.read_snapshot() as reader:
        rows = await reader.execute(text(prefix + query), parameters)
        plan = "\n".join(str(row[-1]) for row in rows)
        page = (await reader.scalars(text(query), parameters)).all()

    assert page == sorted(newest, reverse=True)[:10]
    assert RUN_LIST_INDEX in plan
    if sqlite:
        assert "SEARCH run" in plan
        assert "namespace_id=?" in plan
        assert "TEMP B-TREE" not in plan
    else:
        assert "Index Scan Backward" in plan
        assert "Index Cond:" in plan
        assert "Sort" not in plan
