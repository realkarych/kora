import asyncio

import pytest
from sqlalchemy import Connection, event, text
from sqlalchemy.util import await_

from kora.db.connection import (
    MIGRATION_LOCK_ID,
    Database,
    DatabaseSettings,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    DatabaseWriterFailure,
    DatabaseWriterRejected,
    Dialect,
)
from kora.db.migrations import database_is_at_head, require_installed_schema
from kora.db.shared_migration import MigrationLeaseUnavailable
from tests.db.closing import (
    CONDITION_DEADLINE_SECONDS,
    REFUSAL_DEADLINE_SECONDS,
    ConnectionLedger,
    WriterCutoffLoop,
    narrow_settings,
)

_LOCKS = text("""
    SELECT mode, granted FROM pg_catalog.pg_locks
    WHERE locktype = 'advisory' AND classid = 0
      AND objid = CAST(:key AS pg_catalog.oid) AND objsubid = 1
      AND database = (SELECT oid FROM pg_catalog.pg_database
                      WHERE datname = pg_catalog.current_database())
    ORDER BY mode, granted
    """)


async def locks(database: Database) -> list[tuple[str, bool]]:
    async with database.reader_engine.connect() as observer:
        rows = await observer.execute(_LOCKS, {"key": MIGRATION_LOCK_ID})
        return [(mode, granted) for mode, granted in rows]


def installed(settings: DatabaseSettings) -> Database:
    database = Database(narrow_settings(settings, 1))
    require_installed_schema(database)
    return database


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", [False, True])
async def test_cancel_then_migrate_and_reopen(database: Database, writer: bool) -> None:
    service = installed(database.settings)
    ledger = ConnectionLedger(service)
    entered = asyncio.Event()
    postgres = database.dialect is Dialect.POSTGRESQL

    async def hold() -> None:
        unit = service.transaction() if writer else service.read_snapshot()
        async with unit as connection:
            await connection.execute(text("SELECT 1"))
            entered.set()
            await asyncio.Event().wait()

    try:
        async with asyncio.timeout(CONDITION_DEADLINE_SECONDS):
            async with asyncio.TaskGroup() as group:
                holder = group.create_task(hold())
                await entered.wait()
                held = await locks(database) if postgres else []
                holder.cancel()
            async with database.migration_connection() as migrator:
                value = await migrator.scalar(text("SELECT 1"))
    finally:
        await service.close()
    reopened = installed(database.settings)
    try:
        async with reopened.transaction() as connection:
            again = await connection.scalar(text("SELECT 1"))
    finally:
        await reopened.close()

    assert held == ([("ShareLock", True)] if postgres else [])
    assert holder.cancelled()
    assert value == again == 1
    assert ledger.opened == ledger.closed
    assert ledger.outstanding == 0
    assert not postgres or not await locks(database)


@pytest.mark.asyncio
async def test_queued_and_held_migration_exclude_new_installed_units(
    database: Database,
) -> None:
    if database.dialect is Dialect.SQLITE:
        async with database.migration_connection() as migration:
            active = migration.in_transaction()

        assert active
        return
    reader, writer, later = (installed(database.settings) for _ in range(3))
    granted, leave = asyncio.Event(), asyncio.Event()

    async def migrate() -> None:
        async with database.migration_connection():
            granted.set()
            await leave.wait()

    try:
        async with (
            asyncio.timeout(CONDITION_DEADLINE_SECONDS),
            asyncio.TaskGroup() as group,
        ):
            async with reader.read_snapshot() as snapshot, writer.transaction():
                isolation = await snapshot.scalar(text("SHOW transaction_isolation"))
                group.create_task(migrate())
                while ("ExclusiveLock", False) not in (queued := await locks(database)):
                    await asyncio.sleep(0)
                async with asyncio.timeout(REFUSAL_DEADLINE_SECONDS):
                    with pytest.raises(MigrationLeaseUnavailable):
                        async with later.read_transaction():
                            pytest.fail("reader bypassed a queued migration")
            await granted.wait()
            deadline = asyncio.get_running_loop().time() + REFUSAL_DEADLINE_SECONDS
            with pytest.raises(DatabaseSnapshotRejected) as snapshot_error:
                async with later.read_snapshot(deadline=deadline):
                    pytest.fail("snapshot bypassed a migration")
            deadline = asyncio.get_running_loop().time() + REFUSAL_DEADLINE_SECONDS
            with pytest.raises(DatabaseWriterRejected) as writer_error:
                async with later.transaction(admission_deadline=deadline):
                    pytest.fail("writer bypassed a migration")
            leave.set()
        async with later.read_transaction() as check:
            value = await check.scalar(text("SELECT 1"))
    finally:
        leave.set()
        await later.close()
        await writer.close()
        await reader.close()

    assert snapshot_error.value.reason is DatabaseSnapshotFailure.UNAVAILABLE
    assert writer_error.value.reason is DatabaseWriterFailure.UNAVAILABLE
    assert isolation == "repeatable read"
    assert queued == [
        ("ExclusiveLock", False),
        ("ShareLock", True),
        ("ShareLock", True),
    ]
    assert value == 1
    assert not await locks(database)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM alembic_version",
        "DROP INDEX ix_run_namespace_created_at_id",
        "ALTER TABLE graph_default ADD COLUMN unexpected INTEGER",
        "ALTER TABLE attempt_trace ADD COLUMN unexpected INTEGER",
        "ALTER TABLE judge_preference ADD COLUMN unexpected INTEGER",
        "ALTER TABLE attempt_patch ADD COLUMN unexpected INTEGER",
        "ALTER TABLE attempt_patch_payload ADD COLUMN unexpected INTEGER",
        "ALTER TABLE personal_inbox_item ADD COLUMN unexpected INTEGER",
        "ALTER TABLE run_repository_revision ADD COLUMN unexpected INTEGER",
        "DROP INDEX ix_attempt_patch_due",
    ],
)
async def test_unlock_does_not_admit_incomplete_schema(
    database: Database, damage: str
) -> None:
    service = installed(database.settings)
    postgres = database.dialect is Dialect.POSTGRESQL
    try:
        async with database.migration_connection() as migration:
            await migration.exec_driver_sql(damage)
            if postgres:
                await migration.commit()

        ready = await database_is_at_head(database)
        if postgres:
            with pytest.raises(MigrationLeaseUnavailable):
                async with service.read_snapshot():
                    pytest.fail("snapshot admitted a damaged schema")
            with pytest.raises(MigrationLeaseUnavailable):
                async with service.transaction():
                    pytest.fail("writer admitted a damaged schema")
    finally:
        await service.close()

    assert not ready
    assert not postgres or not await locks(database)


@pytest.mark.asyncio
async def test_cancellation_during_native_entry_releases_before_return(
    database: Database,
) -> None:
    service = installed(database.settings)
    postgres = service.dialect is Dialect.POSTGRESQL
    entered, leave = asyncio.Event(), asyncio.Event()
    engine = service.reader_engine.sync_engine
    ledger = ConnectionLedger(service)

    def pause(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        if (
            "pg_try_advisory_lock_shared" if postgres else "BEGIN DEFERRED"
        ) in statement:
            entered.set()
            await_(leave.wait())

    async def read() -> None:
        async with service.read_snapshot():
            pytest.fail("cancelled snapshot was handed off")

    event.listen(engine, "after_cursor_execute", pause)

    try:
        async with (
            asyncio.timeout(CONDITION_DEADLINE_SECONDS),
            asyncio.TaskGroup() as group,
        ):
            task = group.create_task(read())
            await entered.wait()
            task.cancel()
            await asyncio.sleep(0)
            outstanding = ledger.outstanding
            held = await locks(database) if postgres else []
            leave.set()
    finally:
        leave.set()
        event.remove(engine, "after_cursor_execute", pause)
        await service.close()

    assert task.cancelled()
    assert outstanding == 1
    assert held == ([("ShareLock", True)] if postgres else [])
    assert not postgres or not await locks(database)
    assert ledger.outstanding == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", [True, False])
async def test_session_with_extra_migration_hold_is_retired(
    database: Database, prior: bool
) -> None:
    if database.dialect is Dialect.SQLITE:
        ready = await database_is_at_head(database)

        assert ready
        return
    service = installed(database.settings)
    acquire = text(
        "SELECT pg_catalog.pg_try_advisory_lock_shared(CAST(:key AS pg_catalog.int8))"
    )

    async def use_session() -> None:
        async with service.read_transaction() as connection:
            if prior:
                pytest.fail("pre-existing lock was accepted")
            await connection.execute(acquire, {"key": MIGRATION_LOCK_ID})

    try:
        async with service.reader_engine.connect() as original:
            pid = await original.scalar(text("SELECT pg_catalog.pg_backend_pid()"))
            if prior:
                await original.execute(acquire, {"key": MIGRATION_LOCK_ID})

        with pytest.raises(MigrationLeaseUnavailable):
            await use_session()
        async with service.read_snapshot() as replacement:
            after = await replacement.scalar(text("SELECT pg_catalog.pg_backend_pid()"))
    finally:
        await service.close()

    assert pid != after
    assert not await locks(database)


def test_cutoff_during_preflight_preserves_deadline(
    database_settings: DatabaseSettings,
) -> None:
    loop = WriterCutoffLoop()
    service = installed(database_settings)
    deadline = loop.time() + CONDITION_DEADLINE_SECONDS
    observed: list[str] = []

    def cut(connection: Connection, cursor: object, sql: str, *args: object) -> None:
        observed.append(sql)
        if "pg_catalog.pg_locks" in sql or "BEGIN DEFERRED" in sql:
            loop.advance_to(deadline)

    async def exercise() -> DatabaseSnapshotFailure:
        engine = service.reader_engine.sync_engine
        event.listen(engine, "after_cursor_execute", cut)
        try:
            with pytest.raises(DatabaseSnapshotRejected) as error:
                async with service.read_snapshot(deadline=deadline):
                    pytest.fail("late snapshot")
            return error.value.reason
        finally:
            event.remove(engine, "after_cursor_execute", cut)
            await service.close()

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        reason = runner.run(exercise())

    assert reason is DatabaseSnapshotFailure.DEADLINE
    assert all("pg_try_advisory_lock_shared" not in sql for sql in observed)
    assert service.units_in_flight() == 0
