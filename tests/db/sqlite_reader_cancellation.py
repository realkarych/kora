import asyncio
import sys
import threading
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import event, text

from kora.db.connection import Database, Lifecycle
from tests.db.closing import CONDITION_DEADLINE_SECONDS, ConnectionLedger
from tests.db.native_read_support import SqliteTraceControl
from tests.db.test_read_snapshot import assert_native_closed, physical_handle
from tests.support.databases import sqlite_settings
from tests.support.event_loop import turn


async def cancel_reader(path: Path, next_step: str) -> None:
    database = Database(sqlite_settings(path), observe_sqlite_serving=True)
    ledger = ConnectionLedger(database)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    closing = asyncio.Event()
    release = threading.Event()
    expired = threading.Event()
    workers: list[threading.Thread] = []
    handles: list[object] = []
    shutdown: asyncio.Task[None] | None = None
    before = asyncio.all_tasks()

    def hold(statement: str) -> None:
        if statement == "SELECT 41":
            workers.append(threading.current_thread())
            loop.call_soon_threadsafe(started.set)
            if not release.wait(CONDITION_DEADLINE_SECONDS):
                expired.set()

    def observe_close(*args: object) -> None:
        closing.set()

    async def read() -> None:
        async with database.read_transaction() as reader:
            driver = (await reader.get_raw_connection()).driver_connection
            handles.append(physical_handle(database, driver))
            await cast(SqliteTraceControl, driver).set_trace_callback(hold)
            try:
                await reader.exec_driver_sql("SELECT 41")
            except asyncio.CancelledError:
                assert reader.invalidated
                raise

    engine = database.reader_engine.sync_engine
    event.listen(engine, "close", observe_close)
    try:
        task = asyncio.create_task(read())
        try:
            async with asyncio.timeout(CONDITION_DEADLINE_SECONDS):
                await started.wait()
                assert task.cancel("reader cancellation")
                await closing.wait()
                assert task.cancel("during termination")
                if next_step == "shutdown":
                    shutdown = asyncio.create_task(database.close_sqlite_serving())
                await turn()
                outstanding = ledger.outstanding
                if shutdown is not None:
                    assert database.lifecycle is Lifecycle.CLOSING
                    assert not shutdown.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await asyncio.wait_for(task, CONDITION_DEADLINE_SECONDS)
        [worker] = workers
        joined = not worker.is_alive()
        if not joined:
            await asyncio.to_thread(worker.join, CONDITION_DEADLINE_SECONDS)
            assert not worker.is_alive()
        [original] = handles
        assert_native_closed(original)
        if shutdown is None:
            assert next_step == "read"
            async with database.read_transaction() as successor:
                driver = (await successor.get_raw_connection()).driver_connection
                replacement = physical_handle(database, driver)
                assert replacement is not original
                handles.append(replacement)
                assert await successor.scalar(text("SELECT 42")) == 42
            await database.close_sqlite_serving()
        else:
            await shutdown
    finally:
        event.remove(engine, "close", observe_close)
        if database.lifecycle is not Lifecycle.CLOSED:
            await database.close()

    assert not expired.is_set()
    assert joined
    assert outstanding == 1
    assert cancelled.value.args == ("reader cancellation",)
    for handle in handles:
        assert_native_closed(handle)
    assert ledger.opened == ledger.closed == len(handles)
    assert ledger.outstanding == database.units_in_flight() == 0
    assert database.lifecycle is Lifecycle.CLOSED
    assert asyncio.all_tasks() <= before


if __name__ == "__main__":
    asyncio.run(cancel_reader(Path(sys.argv[1]), sys.argv[2]))
