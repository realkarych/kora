import asyncio
import sqlite3
from threading import Event
from typing import cast

import aiosqlite
import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from kora.db.connection import (
    Database,
    DatabaseSettings,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    Dialect,
)
from kora.engine.start_replay import raise_start_read_failure
from tests.db.closing import CONDITION_DEADLINE_SECONDS
from tests.db.native_read_support import (
    NativeQuery,
    PostgresReadConnection,
    owned_reader,
)


async def run_trigger_snapshot(probe: NativeQuery, deadline: float) -> None:
    async with probe.database.read_snapshot(deadline=deadline) as connection:
        try:
            await probe.execute(connection)
        except SQLAlchemyError as error:
            raise_start_read_failure(connection, error)


async def sqlite_barrier(driver: aiosqlite.Connection, queued: asyncio.Event) -> None:
    queued.set()
    try:
        async with driver.execute("SELECT 42") as cursor:
            assert await cursor.fetchone() == (42,)
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode != sqlite3.SQLITE_INTERRUPT:
            raise


@pytest.mark.asyncio
async def test_trigger_native_snapshot_preserves_failure_attribution(
    database_settings: DatabaseSettings, database: Database
) -> None:
    loop = asyncio.get_running_loop()
    sqlite = database.dialect is Dialect.SQLITE
    native_settled = Event()

    def observe(statement: str) -> None:
        if statement == "SELECT 42":
            native_settled.set()

    async with owned_reader(database_settings) as reader:
        probe = NativeQuery(reader, observe)
        deadline = loop.time() + (1.0 if sqlite else CONDITION_DEADLINE_SECONDS)
        task = asyncio.create_task(run_trigger_snapshot(probe, deadline))
        await probe.wait_started(database)
        sentinel: asyncio.Task[None] | None = None

        try:
            if sqlite:
                driver = probe.driver
                assert isinstance(driver, aiosqlite.Connection)
                queued = asyncio.Event()
                sentinel = asyncio.create_task(sqlite_barrier(driver, queued))
                await asyncio.wait_for(queued.wait(), CONDITION_DEADLINE_SECONDS)
                assert loop.time() < deadline
                assert not native_settled.is_set()
                assert native_settled.wait(CONDITION_DEADLINE_SECONDS)
            else:
                assert not task.done()
                assert loop.time() < deadline
                pid = cast(PostgresReadConnection, probe.driver).get_server_pid()
                async with database.read_transaction() as connection:
                    assert await connection.scalar(
                        text("SELECT pg_cancel_backend(:pid)"), {"pid": pid}
                    )

            with pytest.raises(DatabaseSnapshotRejected) as refused:
                await asyncio.wait_for(task, CONDITION_DEADLINE_SECONDS)
        finally:
            if sentinel is not None:
                await asyncio.wait_for(sentinel, CONDITION_DEADLINE_SECONDS)
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        await probe.assert_reused()

    assert refused.value.reason is (
        DatabaseSnapshotFailure.DEADLINE
        if sqlite
        else DatabaseSnapshotFailure.UNAVAILABLE
    )
    assert refused.value.__cause__ is refused.value.__context__ is None
