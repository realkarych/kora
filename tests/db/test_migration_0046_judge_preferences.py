import asyncio

import pytest
from alembic import command
from sqlalchemy import Connection, event, select
from sqlalchemy.util import await_

from kora.db.attempt_traces_v1 import ATTEMPT_TRACES_REVISION
from kora.db.connection import (
    Database,
    DatabaseSettings,
    Dialect,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.judge_preferences import StoredPreference, read_preference, save_preference
from kora.db.judge_preferences_v1 import JUDGE_PREFERENCES_REVISION
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.run_reviews import reserve
from kora.db.run_reviews_v1 import RUN_REVIEWS_REVISION
from kora.db.tables import judge_preference, run_review
from kora.db.team_authorization_schema import judge_preferences_available
from tests.db.cancel_cause_support import migration_lock_count
from tests.db.closing import CONDITION_DEADLINE_SECONDS, ConnectionLedger
from tests.db.seed import DIGEST, START, Seeder
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.db.test_postgres_migration_settings import owned_database
from tests.db.test_team_authorization_migration import retained


@pytest.mark.asyncio
async def test_0045_upgrade_preserves_reviews_and_requires_explicit_opt_in(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, RUN_REVIEWS_REVISION)
    async with owned_database(settings) as before:
        prior_ready = await database_is_at_head(before)
        async with before.transaction() as writer:
            seed = Seeder(writer)
            namespace = await seed.namespace()
            graph = await seed.graph(namespace)
            version = await seed.graph_version(graph)
            run = await seed.run(namespace, graph, version)
            await reserve(writer, run, "review", DIGEST, START, None, '{"judge":true}')
            review = (await writer.execute(select(run_review))).one()
            history = await retained(writer)
    value = StoredPreference("a" * 64, '{"enabled":true}')

    upgrade = await upgrade_database(settings)
    async with owned_database(settings) as after:
        ready = await database_is_at_head(after)
        async with after.read_snapshot() as reader:
            current = await retained(reader)
            preserved = (await reader.execute(select(run_review))).one()
            rows = (await reader.execute(select(judge_preference))).all()
            missing = await read_preference(reader, version, DIGEST)
        async with after.transaction() as writer:
            saved = await save_preference(writer, version, DIGEST, None, value)
    repeat = await upgrade_database(settings)
    async with owned_database(settings) as reopened:
        async with reopened.read_snapshot() as reader:
            actual = await read_preference(reader, version, DIGEST)
            revision = await reader.run_sync(current_revision)

    assert not prior_ready
    assert (upgrade.from_revision, upgrade.to_revision, upgrade.steps) == (
        RUN_REVIEWS_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        4,
    )
    assert ready
    assert current == history
    assert preserved == review
    assert rows == []
    assert missing is None
    assert saved
    assert repeat.steps == 0
    assert (
        repeat.from_revision
        == repeat.to_revision
        == revision
        == PERSONAL_PUBLICATION_REVISION
    )
    assert actual == value


@pytest.mark.asyncio
async def test_0045_still_refuses_downgrade_before_upgrading(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, RUN_REVIEWS_REVISION)

    async with owned_database(settings) as database:
        with pytest.raises(
            RuntimeError, match="^restore a compatible backup to downgrade run reviews$"
        ):
            async with database.migration_connection() as migrator:
                await migrator.run_sync(
                    lambda sync: command.downgrade(
                        alembic_config(sync), ATTEMPT_TRACES_REVISION
                    )
                )
        async with database.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)

    assert revision == RUN_REVIEWS_REVISION


@pytest.mark.asyncio
async def test_0046_requires_a_migration_lease(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, RUN_REVIEWS_REVISION)
    refusal = (
        pytest.raises(SqliteOrdinaryUpgradeRefused)
        if settings.dialect is Dialect.SQLITE
        else pytest.raises(RuntimeError, match="dedicated migration lease")
    )

    async with owned_database(settings) as database:
        with refusal:
            async with database.transaction() as writer:
                await writer.run_sync(
                    lambda sync: command.upgrade(
                        alembic_config(sync), JUDGE_PREFERENCES_REVISION
                    )
                )
        async with database.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            absent = await reader.run_sync(judge_preferences_available, previous=True)

    assert revision == RUN_REVIEWS_REVISION
    assert absent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    [
        "ALTER TABLE run_review ADD COLUMN unexpected INTEGER",
        "ALTER TABLE attempt_trace ADD COLUMN unexpected INTEGER",
        "CREATE TABLE judge_preference (graph_version_id VARCHAR(26))",
    ],
)
async def test_0046_refuses_incompatible_catalogs_without_advancing_the_revision(
    empty_database_settings: DatabaseSettings, damage: str
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, RUN_REVIEWS_REVISION)
    async with owned_database(settings) as before:
        async with before.transaction() as writer:
            await writer.exec_driver_sql(damage)

    with pytest.raises(RuntimeError, match="incompatible judge preference predecessor"):
        await upgrade_database(settings)
    async with owned_database(settings) as after:
        async with after.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            available = await reader.run_sync(judge_preferences_available)

    assert revision == RUN_REVIEWS_REVISION
    assert not available


@pytest.mark.asyncio
async def test_cancelled_0046_releases_lease_and_rolls_back_ddl_before_retry(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, RUN_REVIEWS_REVISION)
    migrating = Database(settings)
    ledger = ConnectionLedger(migrating)
    created = asyncio.Event()
    release = asyncio.Event()

    def pause(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.lstrip().startswith("CREATE TABLE judge_preference "):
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
            absent = await reader.run_sync(judge_preferences_available, previous=True)
        held = await migration_lock_count(reopened)
    retry = await upgrade_database(settings)

    assert task.cancelled()
    assert ledger.opened == ledger.closed
    assert held == ledger.outstanding == migrating.units_in_flight() == 0
    assert revision == RUN_REVIEWS_REVISION
    assert absent
    assert retry.steps == 4
    assert retry.to_revision == PERSONAL_PUBLICATION_REVISION
