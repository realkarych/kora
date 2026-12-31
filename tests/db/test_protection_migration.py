from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import insert, select

from kora.db.artifact_reads_v1 import ARTIFACT_READS_REVISION
from kora.db.connection import (
    Database,
    DatabaseSettings,
    Dialect,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.graph_defaults import clear_graph_default
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.protection import (
    GRAPH_PROTECTION,
    LATEST_PROTECTION,
    GraphProtected,
    protection,
)
from kora.db.protection_v1 import PROTECTION_REVISION
from kora.db.run_list_v1 import RUN_LIST_REVISION
from kora.db.tables import (
    graph_default,
    graph_protection,
    graph_version,
    release_candidate,
)
from tests.db.seed import DIGEST, START, Seeder
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.support.databases import sqlite_settings


@pytest.mark.asyncio
async def test_protection_upgrade_preserves_release_and_explicit_default(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, RUN_LIST_REVISION)
    before = Database(settings)
    try:
        async with before.transaction() as writer:
            seed = Seeder(writer)
            namespace = await seed.namespace()
            graph = await seed.graph(namespace)
            await seed.graph_version(graph)
            await writer.execute(
                insert(graph_default).values(graph_id=graph, number=1, **seed.stamps())
            )
            version = (await writer.execute(select(graph_version))).one()
            default = (await writer.execute(select(graph_default))).one()
        with pytest.raises(
            RuntimeError, match="restore a compatible backup to downgrade run lists"
        ):
            async with before.migration_connection() as migrator:
                await migrator.run_sync(
                    lambda sync: command.downgrade(
                        alembic_config(sync), ARTIFACT_READS_REVISION
                    )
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
                        alembic_config(sync), RUN_LIST_REVISION
                    )
                )
        ready = await database_is_at_head(after)
        async with after.read_snapshot() as reader:
            saved = (await reader.execute(select(graph_version))).one()
            pinned = (await reader.execute(select(graph_default))).one()
            history = await protection(reader)
            trials = (await reader.execute(select(release_candidate))).all()
    finally:
        await after.close()

    assert (report.from_revision, report.to_revision, report.steps) == (
        RUN_LIST_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        9,
    )
    assert repeat.steps == 0
    assert ready
    assert saved == version
    assert pinned == default
    assert history is None
    assert trials == []


@pytest.mark.asyncio
async def test_unleased_sqlite_cannot_install_protection(tmp_path: Path) -> None:
    settings = sqlite_settings(tmp_path / "metadata.db")
    await prepare_revision(settings, RUN_LIST_REVISION)
    database = Database(settings)

    try:
        with pytest.raises(SqliteOrdinaryUpgradeRefused):
            async with database.migration_connection() as writer:
                await writer.run_sync(
                    lambda sync: command.upgrade(
                        alembic_config(sync), PROTECTION_REVISION
                    )
                )
        async with database.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
    finally:
        await database.close()

    assert revision == RUN_LIST_REVISION


@pytest.mark.asyncio
@pytest.mark.parametrize("table", ["graph_protection", "release_candidate"])
async def test_unexpected_shape_refuses_startup_and_writes(
    database: Database, table: str
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        graph = await seed.graph(await seed.namespace())
        await writer.exec_driver_sql(
            f"ALTER TABLE {table} ADD COLUMN unexpected INTEGER"
        )

    ready = await database_is_at_head(database)
    with pytest.raises(GraphProtected):
        async with database.transaction() as writer:
            await clear_graph_default(writer, graph)

    assert not ready


@pytest.mark.asyncio
async def test_latest_protection_uses_index_across_long_inactive_history(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder.at(writer, START)
        namespace = await seed.namespace()
        first = await seed.graph(namespace)
        gap = await seed.graph(namespace, "unprotected")
        second = await seed.graph(namespace, "other")
        baseline = await seed.graph_version(first)
        other = await seed.graph_version(second)
        await writer.execute(
            insert(graph_protection),
            [
                {
                    "namespace_id": namespace,
                    "graph_id": first if revision <= 512 else second,
                    "baseline_id": baseline if revision <= 512 else other,
                    "revision": revision,
                    "baseline_digest": DIGEST,
                    "shape_digest": DIGEST,
                    "prompt_digest": DIGEST,
                    "suite_digest": DIGEST,
                    "rules_digest": DIGEST,
                    "settings_digest": DIGEST,
                    "enabled": revision != 512,
                    "created_at": START,
                }
                for revision in range(1, 2049)
            ],
        )
        await writer.exec_driver_sql("ANALYZE graph_protection")
    sqlite = database.dialect is Dialect.SQLITE
    prefix = "EXPLAIN QUERY PLAN " if sqlite else "EXPLAIN (COSTS OFF) "

    async with database.read_snapshot() as reader:
        latest = await protection(reader)
        disabled = await protection(reader, first)
        absent = await protection(reader, gap)
        enabled = await protection(reader, second)
        plans: list[str] = []
        for query in (GRAPH_PROTECTION.params(graph_id=first), LATEST_PROTECTION):
            sql = query.compile(
                dialect=reader.dialect, compile_kwargs={"literal_binds": True}
            )
            rows = await reader.exec_driver_sql(prefix + str(sql))
            plans.append("\n".join(str(row[-1]) for row in rows))

    assert latest == enabled
    assert latest is not None
    assert latest.revision == 2048
    assert disabled is not None
    assert disabled.revision == 512
    assert not disabled.enabled
    assert absent is None
    lookup, global_lookup = plans
    if sqlite:
        assert "SEARCH graph_protection" in lookup
        assert "graph_id<?" in lookup
        assert "TEMP B-TREE" not in lookup + global_lookup
    else:
        assert (
            "Index Scan Backward using uq_graph_protection_graph_id_revision" in lookup
        )
        assert "Index Cond:" in lookup
        assert "Index Scan Backward using pk_graph_protection" in global_lookup
        assert "Sort" not in lookup + global_lookup


@pytest.mark.asyncio
async def test_evaluation_upgrade_preserves_guard_and_refuses_index_loss(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, PROTECTION_REVISION)
    before = Database(settings)
    try:
        async with before.transaction() as writer:
            seed = Seeder.at(writer, START)
            namespace = await seed.namespace()
            graph = await seed.graph(namespace)
            baseline = await seed.graph_version(graph)
            await writer.execute(
                insert(graph_protection).values(
                    revision=1,
                    namespace_id=namespace,
                    graph_id=graph,
                    baseline_id=baseline,
                    baseline_digest=DIGEST,
                    shape_digest=DIGEST,
                    prompt_digest=DIGEST,
                    suite_digest=DIGEST,
                    rules_digest=DIGEST,
                    settings_digest=DIGEST,
                    enabled=True,
                    created_at=START,
                )
            )
            expected = await protection(writer, graph)
    finally:
        await before.close()

    report = await upgrade_database(settings)
    after = Database(settings)
    try:
        ready = await database_is_at_head(after)
        async with after.transaction() as writer:
            current = await protection(writer, graph)
            await writer.exec_driver_sql("DROP INDEX ix_graph_version_released")
        unsafe = await database_is_at_head(after)
    finally:
        await after.close()

    assert (report.from_revision, report.to_revision, report.steps) == (
        PROTECTION_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        8,
    )
    assert current == expected
    assert ready
    assert not unsafe
