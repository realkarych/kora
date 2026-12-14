import asyncio

import pytest
from alembic import command
from sqlalchemy import inspect, select
from sqlalchemy.exc import DBAPIError

from kora.db.connection import Database, DatabaseSettings, Dialect
from kora.db.deadline_discovery_v1 import DEADLINE_ROWS
from kora.db.migrations import current_revision
from kora.db.migrations.environment import alembic_config
from kora.db.tables import attempt
from tests.db.cancel_cause_support import migration_lock_count
from tests.db.closing import ConnectionLedger, close_idle_sqlite_connections
from tests.db.predecessor import PredecessorWrite, upgrade_to_run_event_metadata
from tests.db.seed import predecessor_snapshot
from tests.db.test_graph_publication_digest_migration import wait_for_invalid_index


@pytest.mark.asyncio
@pytest.mark.parametrize("retained_index", ["invalid", "valid"])
async def test_deadline_discovery_migration_preserves_attempts_and_recovers_indexes(
    predecessor_write: PredecessorWrite,
    empty_database_settings: DatabaseSettings,
    retained_index: str,
) -> None:
    database = Database(empty_database_settings)
    ledger = ConnectionLedger(database)
    try:
        async with database.migration_connection(target="0024") as migrator:
            await migrator.run_sync(
                lambda sync: command.upgrade(alembic_config(sync), "0024")
            )
        attempt_id = await predecessor_write(empty_database_settings, "deadline")
        async with database.read_transaction() as reader:
            before = await reader.run_sync(
                lambda sync: predecessor_snapshot(
                    sync,
                    {
                        "attempt": tuple(
                            str(field["name"])
                            for field in inspect(sync).get_columns("attempt")
                        )
                    },
                )
            )
        async with database.transaction() as writer:
            await writer.exec_driver_sql(
                "CREATE INDEX ix_attempt_due_deadline ON attempt (id)"
            )
        await close_idle_sqlite_connections(database)
        with pytest.raises(
            (RuntimeError, DBAPIError), match="conflicts|already exists"
        ):
            await upgrade_to_run_event_metadata(empty_database_settings)
        async with database.transaction() as writer:
            assert await writer.run_sync(current_revision) == "0024"
            await writer.exec_driver_sql("DROP INDEX ix_attempt_due_deadline")
        if database.dialect is Dialect.POSTGRESQL:
            if retained_index == "invalid":
                async with database.transaction() as writer:
                    await writer.exec_driver_sql("UPDATE attempt SET status = status")
                    task = asyncio.create_task(
                        upgrade_to_run_event_metadata(empty_database_settings)
                    )
                    try:
                        await wait_for_invalid_index(
                            database, "ix_attempt_due_deadline"
                        )
                    finally:
                        task.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await task
            else:
                async with database.transaction() as writer:
                    await writer.exec_driver_sql(
                        "CREATE INDEX ix_attempt_due_deadline "
                        "ON attempt (deadline, id) WHERE " + DEADLINE_ROWS
                    )

        assert database.units_in_flight() == ledger.outstanding == 0
        await database.close()
        assert ledger.opened == ledger.closed

        report = await upgrade_to_run_event_metadata(empty_database_settings)
        repeated = await upgrade_to_run_event_metadata(empty_database_settings)
        database = Database(empty_database_settings)
        ledger = ConnectionLedger(database)
        async with database.read_transaction() as reader:
            after = await reader.run_sync(
                lambda sync: predecessor_snapshot(sync, before.columns)
            )
            with await reader.execute(select(attempt.c.id)) as result:
                ids = list(result.scalars())

        assert (report.from_revision, report.to_revision, report.steps) == (
            "0024",
            "run_event_metadata_0034",
            10,
        )
        assert repeated.steps == 0
        assert after == before
        assert ids == [attempt_id]
        assert await migration_lock_count(database) == 0
        assert database.units_in_flight() == ledger.outstanding == 0
    finally:
        await database.close()
    assert ledger.opened == ledger.closed
