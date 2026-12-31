from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import insert, inspect, select, text

from kora.db.artifact_reads_schema import artifact_reads_available
from kora.db.artifact_reads_v1 import (
    ARTIFACT_LINEAGE_DOWNSTREAM_INDEX,
    ARTIFACT_READS_REVISION,
    ARTIFACT_RUN_STATUS_INDEX,
)
from kora.db.connection import Database, DatabaseSettings, SqliteOrdinaryUpgradeRefused
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.tables import artifact_lineage, artifact_version
from kora.db.team_authorization_schema import team_authorization_available
from kora.db.webhook_binding_schema import webhook_binding_available
from kora.db.webhook_binding_v1 import WEBHOOK_BINDING_REVISION
from tests.db.seed import DIGEST, Seeder
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.support.databases import sqlite_settings


@pytest.mark.asyncio
async def test_artifact_reads_migration_upgrades_and_refuses_downgrade(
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
        async with after.transaction() as writer:
            seed = Seeder(writer)
            ns = await seed.namespace("default")
            graph = await seed.graph(ns)
            gv = await seed.graph_version(graph)
            run_id = await seed.run(ns, graph, gv)
            node_a = await seed.node(run_id, "step_a")
            node_b = await seed.node(run_id, "step_b")
            att_a = await seed.attempt(node_a)
            att_b = await seed.attempt(node_b)
            up_id = seed.new_id()
            down_id = seed.new_id()
            stamps = seed.stamps()
            for artifact_id, node_id, att_id, output_name in (
                (up_id, node_a, att_a, "summary"),
                (down_id, node_b, att_b, "report"),
            ):
                await writer.execute(
                    insert(artifact_version).values(
                        id=artifact_id,
                        run_id=run_id,
                        node_instance_id=node_id,
                        attempt_id=att_id,
                        output_name=output_name,
                        type_name="StructuredOutput",
                        contract_digest=DIGEST,
                        validation_result={"outcome": "valid"},
                        digest_selection={"fields": [""]},
                        derived_payload=None,
                        cel_projection=None,
                        cel_projection_set=None,
                        digest=DIGEST,
                        storage_ref=f"blob://{output_name}",
                        size=12,
                        inline={"ok": True},
                        payload_digest=DIGEST,
                        status="published",
                        payload_state="present",
                        worker_id="worker-1",
                        image_digest=None,
                        **stamps,
                    )
                )
            await writer.execute(
                insert(artifact_lineage).values(
                    artifact_version_id=down_id,
                    input_name="groups",
                    consumed_artifact_version_id=up_id,
                    relation="consumed",
                    **stamps,
                )
            )
        with pytest.raises(RuntimeError, match="restore a compatible backup"):
            async with after.migration_connection() as migrator:
                await migrator.run_sync(
                    lambda sync: command.downgrade(alembic_config(sync), "-1")
                )
        post_head = await database_is_at_head(after)
        async with after.read_snapshot() as reader:
            post_rev = await reader.run_sync(current_revision)
            post_available = await reader.run_sync(artifact_reads_available)
            post_webhook = await reader.run_sync(webhook_binding_available)
            post_artifact_indexes = await reader.run_sync(
                lambda sync: {
                    index["name"]
                    for index in inspect(sync).get_indexes("artifact_version")
                }
            )
            post_lineage_indexes = await reader.run_sync(
                lambda sync: {
                    index["name"]
                    for index in inspect(sync).get_indexes("artifact_lineage")
                }
            )
            post_artifacts = (
                await reader.scalars(
                    select(artifact_version.c.id).order_by(artifact_version.c.id.asc())
                )
            ).all()
            post_edges = (
                await reader.execute(
                    select(
                        artifact_lineage.c.artifact_version_id,
                        artifact_lineage.c.input_name,
                        artifact_lineage.c.consumed_artifact_version_id,
                        artifact_lineage.c.relation,
                    )
                )
            ).all()
    finally:
        await after.close()

    assert pre_rev == WEBHOOK_BINDING_REVISION
    assert pre_previous is True
    assert pre_webhook is True
    assert pre_team is True
    assert pre_head is False
    assert (report.from_revision, report.to_revision, report.steps) == (
        WEBHOOK_BINDING_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        11,
    )
    assert repeat.steps == 0
    assert head_up is True
    assert up_rev == PERSONAL_PUBLICATION_REVISION
    assert up_available is True
    assert up_team is True
    assert post_head is True
    assert post_rev == PERSONAL_PUBLICATION_REVISION
    assert post_available is True
    assert post_webhook is True
    assert ARTIFACT_RUN_STATUS_INDEX in post_artifact_indexes
    assert "ix_artifact_lineage_consumed" in post_lineage_indexes
    assert ARTIFACT_LINEAGE_DOWNSTREAM_INDEX in post_lineage_indexes
    assert sorted([up_id, down_id]) == list(post_artifacts)
    assert post_edges == [(down_id, "groups", up_id, "consumed")]


@pytest.mark.asyncio
async def test_artifact_reads_revision_still_refuses_downgrade(
    empty_database_settings: DatabaseSettings,
) -> None:
    await prepare_revision(empty_database_settings, ARTIFACT_READS_REVISION)
    database = Database(empty_database_settings)

    try:
        with pytest.raises(
            RuntimeError,
            match="^restore a compatible backup to downgrade artifact reads$",
        ):
            async with database.migration_connection() as migrator:
                await migrator.run_sync(
                    lambda sync: command.downgrade(
                        alembic_config(sync), WEBHOOK_BINDING_REVISION
                    )
                )
        async with database.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            present = await reader.run_sync(artifact_reads_available)
    finally:
        await database.close()

    assert revision == ARTIFACT_READS_REVISION
    assert present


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
