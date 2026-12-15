import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from threading import Event
from typing import Literal, cast

import aiosqlite
import pytest
from sqlalchemy import Result, event, select, text

from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    Dialect,
    Lifecycle,
)
from kora.db.graph_physical_work import (
    PhysicalWorkLimit,
    PhysicalWorkRejected,
    read_graph_physical_work,
)
from kora.db.graph_run_observation import read_graph_run_observations
from kora.db.known_run_observation import (
    read_known_run_observation,
    read_known_run_usage,
)
from kora.db.run_scope_usage import read_checked_scope_usage
from tests.db.closing import CONDITION_DEADLINE_SECONDS, ConnectionLedger, until
from tests.db.native_read_support import SqliteTraceControl, owned_reader
from tests.db.seed import Seeder
from tests.db.test_graph_physical_work import Allowance, select_runs, snapshot

BlockedTable = Literal["attempt", "wait", "run"]


@asynccontextmanager
async def block_postgres_read(
    database: Database, table: BlockedTable
) -> AsyncGenerator[None]:
    if database.dialect is Dialect.SQLITE:
        yield
    else:
        async with database.transaction() as writer:
            locks = {
                "run": text("LOCK TABLE run IN ACCESS EXCLUSIVE MODE"),
                "wait": text("LOCK TABLE wait IN ACCESS EXCLUSIVE MODE"),
                "attempt": text("LOCK TABLE attempt IN ACCESS EXCLUSIVE MODE"),
            }
            (await writer.execute(locks[table])).close()
            yield


async def wait_for_postgres_lock(database: Database, pid: int) -> None:
    async with database.read_transaction() as observer:
        async with asyncio.timeout(CONDITION_DEADLINE_SECONDS):
            while not await observer.scalar(
                text("""
                    SELECT state = 'active' AND wait_event_type = 'Lock'
                    FROM pg_stat_activity WHERE pid = :pid
                    """),
                {"pid": pid},
            ):
                (
                    await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                ).close()
                await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancel", "deadline", "shutdown"])
async def test_graph_physical_work_releases_snapshot(
    database: Database,
    ending: str,
) -> None:
    await exercise_release(database, ending, "attempt")


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancel", "deadline", "shutdown"])
async def test_graph_run_observation_releases_snapshot(
    database: Database, ending: str
) -> None:
    await exercise_release(database, ending, "wait")


async def exercise_release(
    database: Database,
    ending: str,
    table: BlockedTable,
    *,
    usage: bool = False,
    include_admission_reasons: bool = False,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        runs = await select_runs(seed, namespace, 102 if usage else 1)
        if table == "wait":
            await seed.node(runs[0].run_id, "root", "waiting")
        elif table == "attempt" and usage:
            for sibling in runs[1:]:
                await seed.node(sibling.run_id, "queued")
        elif table == "attempt":
            await seed.attempt(await seed.node(runs[0].run_id, "queued"))
    checked = None
    if usage and table == "run":
        async with snapshot(database) as (source, initial):
            checked = await read_known_run_observation(
                source, namespace, runs[0].run_id, initial
            )
    native_started = asyncio.Event()
    release_sqlite = Event()
    read_gate = asyncio.Event()
    admitted = asyncio.Event()
    loop = asyncio.get_running_loop()
    pid = 0
    deadline = 0.0
    driver: object = None

    fragment = "FROM run AS r" if table == "run" else f"FROM main.{table} INDEXED BY"
    if usage and table == "run":
        fragment = "FROM main.run AS r INDEXED BY"

    def hold_sqlite(statement: str) -> None:
        if fragment in statement:
            loop.call_soon_threadsafe(native_started.set)
            release_sqlite.wait(CONDITION_DEADLINE_SECONDS)

    async with owned_reader(database.settings) as owner:
        ledger = ConnectionLedger(owner)
        rollbacks: list[object] = []
        event.listen(owner.reader_engine.sync_engine, "rollback", rollbacks.append)

        async def read() -> None:
            nonlocal pid, deadline, driver
            allowance = 2.0 if ending == "deadline" else 5.0
            deadline = loop.time() + allowance
            async with owner.read_snapshot(deadline=deadline) as connection:
                native = (await connection.get_raw_connection()).driver_connection
                driver = native
                if isinstance(native, aiosqlite.Connection):
                    await cast(SqliteTraceControl, native).set_trace_callback(
                        hold_sqlite
                    )
                else:
                    stored_pid: object = await connection.scalar(
                        text("SELECT pg_backend_pid()")
                    )
                    assert isinstance(stored_pid, int)
                    pid = stored_pid
                admitted.set()
                await read_gate.wait()
                budget = Allowance(100_000, deadline)
                if usage and table in ("attempt", "wait"):
                    await read_known_run_usage(
                        connection,
                        namespace,
                        runs[0].run_id,
                        budget,
                        include_admission_reasons=include_admission_reasons,
                    )
                elif usage:
                    assert checked is not None
                    await read_checked_scope_usage(connection, (checked,), budget)
                elif table == "run":
                    await read_known_run_observation(
                        connection, namespace, runs[0].run_id, budget
                    )
                elif table == "wait":
                    await read_graph_run_observations(
                        connection, namespace, runs, budget
                    )
                else:
                    await read_graph_physical_work(connection, namespace, runs, budget)

        reading = asyncio.create_task(read())
        close_task: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(admitted.wait(), CONDITION_DEADLINE_SECONDS)
            async with block_postgres_read(database, table):
                read_gate.set()
                if database.dialect is Dialect.SQLITE:
                    await asyncio.wait_for(
                        native_started.wait(), CONDITION_DEADLINE_SECONDS
                    )
                else:
                    await wait_for_postgres_lock(database, pid)
                assert ledger.outstanding == owner.units_in_flight() == 1
                if ending == "shutdown":
                    close_task = asyncio.create_task(owner.close())
                    await until(lambda: owner.lifecycle is Lifecycle.CLOSING)
                if ending == "deadline":
                    if database.dialect is Dialect.SQLITE:
                        await until(lambda: reading.cancelling() > 0)
                        assert ledger.outstanding == 1
                        release_sqlite.set()
                    with pytest.raises(DatabaseSnapshotRejected) as refusal:
                        await asyncio.wait_for(reading, CONDITION_DEADLINE_SECONDS)
                    assert refusal.value.reason in (
                        DatabaseSnapshotFailure.DEADLINE,
                        DatabaseSnapshotFailure.UNAVAILABLE,
                    )
                    assert refusal.value.__cause__ is None
                else:
                    reading.cancel("reader cancelled in native query")
                    release_sqlite.set()
                    with pytest.raises(
                        asyncio.CancelledError, match="reader cancelled"
                    ):
                        await asyncio.wait_for(reading, CONDITION_DEADLINE_SECONDS)
                    if usage:
                        assert loop.time() < deadline
        finally:
            release_sqlite.set()
            if not reading.done():
                reading.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await reading

        assert rollbacks
        assert ledger.outstanding == owner.units_in_flight() == 0
        if close_task is None:
            async with owner.read_transaction() as reused:
                assert await reused.scalar(select(1)) == 1
                if usage:
                    assert (
                        await reused.get_raw_connection()
                    ).driver_connection is driver
                    if database.dialect is Dialect.POSTGRESQL:
                        assert (
                            await reused.scalar(
                                text("SELECT count(*) FROM pg_cursors WHERE name <> ''")
                            )
                            == 0
                        )
            assert ledger.outstanding == 0
        else:
            await close_task
            assert owner.lifecycle is Lifecycle.CLOSED
            assert ledger.closed == ledger.opened


@pytest.mark.asyncio
@pytest.mark.parametrize("observation", [False, True])
async def test_graph_physical_work_leaves_snapshot_with_the_caller(
    database: Database, observation: bool
) -> None:
    reader = read_graph_run_observations if observation else read_graph_physical_work
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        runs = await select_runs(seed, namespace, 1)
        await seed.attempt(await seed.node(runs[0].run_id, "root", "waiting"))
        missing = seed.new_id()
    async with owned_reader(database.settings) as owner:
        ledger = ConnectionLedger(owner)
        results: list[Result[object]] = []

        def observed(
            conn: object,
            clauseelement: object,
            multiparams: object,
            params: object,
            execution_options: object,
            result: Result[object],
        ) -> None:
            results.append(result)

        async with snapshot(owner) as (connection, budget):
            event.listen(connection.sync_connection, "after_execute", observed)
            first = await reader(connection, namespace, runs, budget)
            with pytest.raises(PhysicalWorkRejected):
                await reader(connection, missing, runs, budget)
            budget.remaining = 3
            with pytest.raises(PhysicalWorkLimit):
                await reader(connection, namespace, runs, budget)
            event.remove(connection.sync_connection, "after_execute", observed)
            encoding_reads = 2 if database.dialect is Dialect.SQLITE else 0
            assert len(results) == (6 if observation else 5) + encoding_reads
            assert all(result.closed for result in results)
            assert ledger.outstanding == owner.units_in_flight() == 1
            assert await connection.scalar(select(1)) == 1

        if observation:
            decision = first[runs[0].run_id]
            assert not isinstance(decision, bool)
            assert decision.physical_work
            assert decision.admission_waits == 0
        else:
            assert first == {runs[0].run_id: True}
        assert ledger.outstanding == owner.units_in_flight() == 0
        assert ledger.checkouts == 1
