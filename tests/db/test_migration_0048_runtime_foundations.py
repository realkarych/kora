import asyncio

import pytest
from sqlalchemy import Connection, event, insert, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.util import await_

from kora.db.attempt_patches_v1 import ATTEMPT_PATCHES_REVISION
from kora.db.connection import Database, DatabaseSettings
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.run_revisions import (
    RevisionUnavailable,
    pin_revision,
)
from kora.db.tables import run_repository_revision
from kora.db.team_authorization_schema import run_revisions_available
from tests.db.cancel_cause_support import migration_lock_count
from tests.db.closing import CONDITION_DEADLINE_SECONDS, ConnectionLedger
from tests.db.seed import START, Seeder
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.db.test_postgres_migration_settings import owned_database


@pytest.mark.asyncio
async def test_run_pin_survives_conflicts_and_reopen(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, ATTEMPT_PATCHES_REVISION)
    async with owned_database(settings) as before, before.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph = await seed.graph(ns)
        version = await seed.graph_version(graph)
        run_id = await seed.run(ns, graph, version)

    report = await upgrade_database(settings)
    async with owned_database(settings) as after, after.transaction() as writer:
        first = await pin_revision(writer, run_id, "demo", "HEAD", "a" * 40, START)
        second = await pin_revision(writer, run_id, "demo", "HEAD", "b" * 40, START)
        with pytest.raises(RevisionUnavailable):
            await pin_revision(writer, run_id, "demo", "main", "a" * 40, START)
    async with owned_database(settings) as reopened:
        current = await database_is_at_head(reopened)
        async with reopened.read_snapshot() as reader:
            rows = (await reader.execute(select(run_repository_revision))).all()
        for invalid in ("g" * 40, "a" * 39, "f" * 65, "b" * 41):
            with pytest.raises((IntegrityError, DBAPIError)):
                async with reopened.transaction() as connection:
                    await connection.execute(
                        insert(run_repository_revision).values(
                            run_id=run_id,
                            repo="other",
                            requested_ref="main",
                            resolved_rev=invalid,
                            resolved_at=START,
                        )
                    )

    assert current
    assert (report.from_revision, report.to_revision, report.steps) == (
        ATTEMPT_PATCHES_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        2,
    )
    assert first == second == "a" * 40
    assert rows == [(run_id, "demo", "HEAD", "a" * 40, START)]


@pytest.mark.asyncio
async def test_conflicting_run_revision_table_preserves_0047(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, ATTEMPT_PATCHES_REVISION)
    async with owned_database(settings) as database, database.transaction() as writer:
        await writer.exec_driver_sql(
            "CREATE TABLE run_repository_revision (run_id TEXT)"
        )

    with pytest.raises(RuntimeError, match="incompatible run revision predecessor"):
        await upgrade_database(settings)
    async with owned_database(settings) as database, database.read_snapshot() as reader:
        revision = await reader.run_sync(current_revision)
        available = await reader.run_sync(run_revisions_available)

    assert revision == ATTEMPT_PATCHES_REVISION
    assert not available


@pytest.mark.asyncio
async def test_cancellation_while_creating_revision_table_releases_lease(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, ATTEMPT_PATCHES_REVISION)
    migrating = Database(settings)
    ledger = ConnectionLedger(migrating)
    created = asyncio.Event()
    release = asyncio.Event()

    def pause(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.lstrip().startswith("CREATE TABLE run_repository_revision "):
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
            absent = await reader.run_sync(run_revisions_available, previous=True)
        held = await migration_lock_count(reopened)
    retry = await upgrade_database(settings)

    assert task.cancelled()
    assert ledger.opened == ledger.closed
    assert held == ledger.outstanding == migrating.units_in_flight() == 0
    assert revision == ATTEMPT_PATCHES_REVISION
    assert absent
    assert retry.steps == 2
    assert retry.to_revision == PERSONAL_PUBLICATION_REVISION
