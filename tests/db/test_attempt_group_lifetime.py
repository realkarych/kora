import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from threading import Event
from traceback import format_exception, walk_tb
from typing import cast

import aiosqlite
import pytest
from sqlalchemy import Result, event, text, update
from sqlalchemy.util import await_

from kora.conformance.capture import captured
from kora.db.attempt_group_reads import VerifiedAttemptGroup, read_attempt_group
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    Dialect,
    Lifecycle,
)
from kora.db.graph_physical_work import PhysicalWorkLimit, PhysicalWorkRejected
from kora.db.tables import attempt
from kora.observability import Level, LoggingSettings
from tests.db.closing import CONDITION_DEADLINE_SECONDS, ConnectionLedger, until
from tests.db.native_read_support import (
    PostgresReadConnection,
    SqliteTraceControl,
    owned_reader,
)
from tests.db.test_attempt_group_reads import (
    allowance,
    borrowed,
    expected,
    members,
    populate_group,
)
from tests.db.test_graph_physical_lifetime import (
    block_postgres_read,
    wait_for_postgres_lock,
)
from tests.db.test_read_snapshot import assert_native_closed, physical_handle
from tests.db.test_read_snapshot_native_boundaries import close_native


def assert_private(error: BaseException, secrets: tuple[str, ...]) -> None:
    assert error.__cause__ is error.__context__ is None
    rendered = "".join(format_exception(error))
    assert all(value not in rendered for value in secrets)
    for frame, _ in walk_tb(error.__traceback__):
        if frame.f_globals.get("__name__", "").startswith("kora.db.attempt_group"):
            assert set(frame.f_locals) <= {"limit"}


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["batch", "release"])
@pytest.mark.parametrize("ending", ["success", "cancel", "deadline"])
async def test_attempt_group_settles_original_read(
    database: Database, phase: str, ending: str
) -> None:
    group = await populate_group(database, count=203)
    saved = await members(database, group)
    gate = asyncio.Event()
    release = asyncio.Event()
    rolling_back = asyncio.Event()
    finish_rollback = asyncio.Event()
    results: list[Result[object]] = []
    checkouts: list[object] = []
    checkins: list[object] = []
    commits: list[object] = []
    rollbacks: list[object] = []
    batches = 0

    def pause() -> None:
        gate.set()
        await_(asyncio.wait_for(release.wait(), CONDITION_DEADLINE_SECONDS))

    def before(connection: object, cursor: object, sql: str, *args: object) -> None:
        nonlocal batches
        assert all(result.closed for result in results)
        if "attempt_key" in sql:
            batches += 1
            if phase == "batch" and batches == 2:
                pause()

    def returned(connection: object, *args: object) -> None:
        if phase == "release" and not gate.is_set():
            pause()
        checkins.append(connection)

    def rollback(connection: object) -> None:
        rollbacks.append(connection)
        if ending == "cancel" and phase == "batch":
            rolling_back.set()
            await_(asyncio.wait_for(finish_rollback.wait(), CONDITION_DEADLINE_SECONDS))

    def checkout(connection: object, *args: object) -> None:
        checkouts.append(connection)

    def observed(
        connection: object,
        stmt: object,
        multi: object,
        params: object,
        options: object,
        result: Result[object],
    ) -> None:
        results.append(result)

    async with owned_reader(database.settings) as reader:
        engine = reader.reader_engine.sync_engine
        event.listen(engine, "checkout", checkout)
        event.listen(engine, "checkin", returned)
        event.listen(engine, "commit", commits.append)
        event.listen(engine, "rollback", rollback)
        ledger = ConnectionLedger(reader)
        budget = allowance(seconds=1.5 if ending == "deadline" else 5.0)

        @asynccontextmanager
        async def original() -> AsyncGenerator[VerifiedAttemptGroup]:
            async with borrowed(reader, group, budget) as source:
                sync = source.connection.sync_connection
                event.listen(sync, "before_cursor_execute", before)
                event.listen(sync, "after_execute", observed)
                try:
                    yield source
                finally:
                    event.remove(sync, "before_cursor_execute", before)
                    event.remove(sync, "after_execute", observed)

        task = asyncio.create_task(read_attempt_group(original(), limit=1))
        try:
            await asyncio.wait_for(gate.wait(), CONDITION_DEADLINE_SECONDS)
            assert not task.done()
            assert ledger.outstanding == reader.units_in_flight() == 1
            assert not checkins
            assert all(result.closed for result in results)
            spent = 100_000 - budget.remaining - group.parent_rows
            probes = 2 if database.dialect is Dialect.SQLITE else 0
            assert spent == probes + (100 if phase == "batch" else len(saved))
            if ending == "cancel":
                assert task.cancel("original cancellation")
                if phase == "batch":
                    await asyncio.wait_for(
                        rolling_back.wait(), CONDITION_DEADLINE_SECONDS
                    )
                    assert ledger.outstanding == reader.units_in_flight() == 1
                    assert not task.done()
                    assert task.cancel("repeated cancellation")
            elif ending == "deadline":
                await until(lambda: task.cancelling() > 0 or task.done())
                if phase == "release":
                    assert not task.done()
                    assert ledger.outstanding == 1
        finally:
            release.set()
            finish_rollback.set()
        if ending == "success":
            assert await task == expected(saved, 1)
        elif ending == "cancel":
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await asyncio.wait_for(task, CONDITION_DEADLINE_SECONDS)
            assert cancelled.value.args == ("original cancellation",)
        else:
            with pytest.raises(DatabaseSnapshotRejected) as refused:
                await task
            assert refused.value.reason is DatabaseSnapshotFailure.DEADLINE
        assert ledger.outstanding == reader.units_in_flight() == 0
        assert len(checkouts) == len(checkins) == 1
        assert checkins[0] is checkouts[0]
        assert all(result.closed for result in results)
        complete = phase == "release" or ending == "success"
        assert len(commits) == int(complete)
        assert len(rollbacks) == int(not complete)
        assert batches == (4 if complete else 2)
        assert await read_attempt_group(borrowed(reader, group)) == expected(saved)
        assert ledger.outstanding == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending", ["bad_id", "quota", "suppressed", "native", "restore"]
)
async def test_attempt_group_discards_provisional_selection(
    database: Database, ending: str
) -> None:
    group = await populate_group(database, count=205)
    marker = "Z" * 26
    probes = 2 if database.dialect is Dialect.SQLITE else 0
    limited = ending in ("quota", "suppressed")
    failure: type[Exception]
    if ending == "quota":
        failure = PhysicalWorkLimit
    elif ending in ("native", "restore"):
        failure = DatabaseSnapshotRejected
    else:
        failure = PhysicalWorkRejected

    async with owned_reader(database.settings) as reader:
        saved = await members(reader, group)
        final = saved[-2].attempt_id
        if ending == "bad_id":
            async with database.transaction() as writer:
                await writer.execute(
                    update(attempt).where(attempt.c.id == final).values(id=marker)
                )
        cost = group.parent_rows + probes + (100 if limited else len(saved))
        initial = cost if limited else 100_000
        ledger = ConnectionLedger(reader)
        rollbacks: list[object] = []
        event.listen(reader.reader_engine.sync_engine, "rollback", rollbacks.append)
        handle: object = None

        @asynccontextmanager
        async def original() -> AsyncGenerator[VerifiedAttemptGroup]:
            nonlocal handle
            if ending == "suppressed":
                with pytest.raises(PhysicalWorkLimit, match="read budget exhausted"):
                    async with borrowed(reader, group, budget) as source:
                        yield source
                return
            async with borrowed(reader, group, budget) as source:
                driver = (
                    await source.connection.get_raw_connection()
                ).driver_connection
                handle = physical_handle(reader, driver)
                yield source
                if ending == "native":
                    await source.connection.exec_driver_sql(
                        "SELECT private_attempt_group_failure"
                    )
                if ending == "restore":
                    sync = source.connection.sync_connection
                    assert sync is not None
                    close_native(reader, sync)

        with captured(
            "db",
            LoggingSettings(
                level=Level.DEBUG,
                third_party={
                    "sqlalchemy.pool": Level.DEBUG,
                    "asyncpg": Level.DEBUG,
                    "aiosqlite": Level.DEBUG,
                },
            ),
            "attempt-group",
            lambda: datetime.now(UTC),
        ) as capture:
            budget = allowance(initial)

            with pytest.raises(failure) as refused:
                await read_attempt_group(original(), limit=1)
            records = json.dumps(capture.finish())

        if isinstance(refused.value, DatabaseSnapshotRejected):
            assert refused.value.reason is DatabaseSnapshotFailure.UNAVAILABLE
        sensitive = (
            marker,
            group.nodes[0],
            saved[0].attempt_id,
            "private_attempt_group_failure",
            "SELECT ",
            "attempt_key",
        )
        assert_private(refused.value, sensitive)
        assert all(value not in records for value in sensitive)
        assert budget.remaining == initial - cost
        assert ledger.opened == 0
        assert ledger.outstanding == reader.units_in_flight() == 0
        assert ledger.checkouts == 1
        if ending != "restore":
            assert len(rollbacks) == 1
        if ending == "restore":
            assert_native_closed(handle)
        if ending == "bad_id":
            async with database.transaction() as writer:
                await writer.execute(
                    update(attempt).where(attempt.c.id == marker).values(id=final)
                )
        if ending != "restore":
            assert await read_attempt_group(borrowed(reader, group)) == expected(saved)
            assert ledger.outstanding == 0
    assert await read_attempt_group(borrowed(database, group)) == expected(saved)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["interrupt", "shutdown"])
async def test_attempt_group_settles_blocked_native_query(
    database: Database, ending: str
) -> None:
    group = await populate_group(database, count=3)
    saved = await members(database, group)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    ready: asyncio.Future[object] = loop.create_future()
    begin = asyncio.Event()
    release = Event()

    def hold(sql: str) -> None:
        if "main.attempt INDEXED BY" in sql:
            loop.call_soon_threadsafe(started.set)
            release.wait(CONDITION_DEADLINE_SECONDS)

    async with owned_reader(database.settings) as reader:
        ledger = ConnectionLedger(reader)
        rollbacks: list[object] = []
        event.listen(reader.reader_engine.sync_engine, "rollback", rollbacks.append)

        @asynccontextmanager
        async def original() -> AsyncGenerator[VerifiedAttemptGroup]:
            async with borrowed(reader, group) as source:
                driver = (
                    await source.connection.get_raw_connection()
                ).driver_connection
                if isinstance(driver, aiosqlite.Connection):
                    await cast(SqliteTraceControl, driver).set_trace_callback(hold)
                ready.set_result(driver)
                await begin.wait()
                yield source

        task = asyncio.create_task(read_attempt_group(original()))
        closing: asyncio.Task[None] | None = None
        try:
            native = await asyncio.wait_for(ready, CONDITION_DEADLINE_SECONDS)
            async with block_postgres_read(database, "attempt"):
                begin.set()
                pid = 0
                if isinstance(native, aiosqlite.Connection):
                    await asyncio.wait_for(started.wait(), CONDITION_DEADLINE_SECONDS)
                else:
                    pid = cast(PostgresReadConnection, native).get_server_pid()
                    await wait_for_postgres_lock(database, pid)
                assert ledger.outstanding == reader.units_in_flight() == 1
                assert not task.done()
                if ending == "shutdown":
                    closing = asyncio.create_task(reader.close())
                    await until(lambda: reader.lifecycle is Lifecycle.CLOSING)
                    task.cancel()
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, CONDITION_DEADLINE_SECONDS)
                else:
                    if isinstance(native, aiosqlite.Connection):
                        await native.interrupt()
                        release.set()
                    else:
                        async with database.read_transaction() as observer:
                            assert await observer.scalar(
                                text("SELECT pg_cancel_backend(:pid)"), {"pid": pid}
                            )
                    with pytest.raises(DatabaseSnapshotRejected) as refused:
                        await asyncio.wait_for(task, CONDITION_DEADLINE_SECONDS)
                    assert refused.value.reason is DatabaseSnapshotFailure.UNAVAILABLE
                    assert_private(refused.value, (group.nodes[0], "attempt_key"))
        finally:
            release.set()
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert len(rollbacks) == 1
        assert reader.units_in_flight() == ledger.outstanding == 0
        if closing is not None:
            await closing
            assert reader.lifecycle is Lifecycle.CLOSED
            assert ledger.opened == ledger.closed
        else:
            async with reader.read_transaction() as connection:
                reused = (await connection.get_raw_connection()).driver_connection
                assert reused is native
                if isinstance(reused, aiosqlite.Connection):
                    await cast(SqliteTraceControl, reused).set_trace_callback(None)
            assert await read_attempt_group(borrowed(reader, group)) == expected(saved)
            assert ledger.outstanding == 0


@pytest.mark.asyncio
async def test_attempt_group_requires_confirmed_return(database: Database) -> None:
    group = await populate_group(database, count=3)
    saved = await members(database, group)
    async with borrowed(database, group) as live:

        @asynccontextmanager
        async def unreturned() -> AsyncGenerator[VerifiedAttemptGroup]:
            yield live

        with pytest.raises(PhysicalWorkRejected) as refused:
            await read_attempt_group(unreturned(), limit=1)
        assert not live.connection.closed
        assert_private(refused.value, (group.nodes[0], saved[0].attempt_id))
    assert live.connection.closed
    assert await read_attempt_group(borrowed(database, group)) == expected(saved)


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [False, True])
async def test_attempt_group_requires_successful_snapshot_exit(
    database: Database, restore: bool
) -> None:
    group = await populate_group(database, count=205)
    saved = await members(database, group)
    async with owned_reader(database.settings) as reader:
        ledger = ConnectionLedger(reader)
        budget = allowance()

        @asynccontextmanager
        async def suppress_exit_failure() -> AsyncGenerator[VerifiedAttemptGroup]:
            source: VerifiedAttemptGroup | None = None
            try:
                async with borrowed(reader, group, budget) as source:
                    yield source
                    if restore:
                        sync = source.connection.sync_connection
                        assert sync is not None
                        close_native(reader, sync)
                    else:
                        await source.connection.exec_driver_sql(
                            "SELECT private_attempt_group_failure"
                        )
            except DatabaseSnapshotRejected as refused_exit:
                reason = refused_exit.reason
            else:
                pytest.fail("the original snapshot unexpectedly succeeded")
            assert reason is DatabaseSnapshotFailure.UNAVAILABLE
            assert source is not None
            assert source.connection.closed
            assert not source.snapshot.settled

        with pytest.raises(PhysicalWorkRejected) as refused:
            await read_attempt_group(suppress_exit_failure(), limit=1)
        assert_private(
            refused.value,
            (group.nodes[0], saved[0].attempt_id, "private_attempt_group_failure"),
        )
        probes = 2 if database.dialect is Dialect.SQLITE else 0
        assert budget.remaining == 100_000 - group.parent_rows - probes - len(saved)
        assert ledger.checkouts == 1
        assert ledger.outstanding == reader.units_in_flight() == 0
    assert await read_attempt_group(borrowed(database, group)) == expected(saved)
