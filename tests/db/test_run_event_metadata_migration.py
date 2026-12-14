import asyncio
import fcntl
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest
from alembic import command
from sqlalchemy import Connection, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import Database, DatabaseSettings, Dialect, parse_database_url
from kora.db.first_claim_basis import first_claim_basis_available
from kora.db.first_claim_catalog_v1 import (
    CATALOG_TABLE_NAMES,
    FIRST_CLAIM_CATALOG_REVISION,
)
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.run_event_maintenance_admission import (
    PositionMaintenanceRefused,
    sqlite_main_admit,
    sqlite_snapshot,
)
from kora.db.run_event_page_v1 import (
    RUN_EVENT_REVISION,
    sqlite_run_event_page_available,
)
from kora.db.run_event_position_v1 import POSITION_REVISION
from kora.db.tables import attempt_dispatcher
from kora.sqlite.driver import Connection as NativeConnection
from kora.sqlite.driver import NativeRetirement
from tests.db.closing import close_idle_sqlite_connections
from tests.db.predecessor import PredecessorDbUpgrade
from tests.db.test_db_upgrade_process import events, records, upgrade
from tests.engine.test_grant_history import legacy, seed
from tests.support.observability import run_python


async def populate_predecessor(database: Database) -> None:
    async with database.migration_connection(target="0033") as connection:
        await connection.run_sync(
            lambda sync: command.upgrade(alembic_config(sync), "0033")
        )
    await legacy(database, await seed(database), range(1, 2))


async def native_catalog(connection: AsyncConnection) -> tuple[tuple[str, ...], bool]:
    tables = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
    index = (
        connection.dialect.name == "sqlite"
        and await sqlite_run_event_page_available(connection)
    )
    return tuple(sorted(tables)), index


@pytest.mark.asyncio
async def test_event_metadata_still_refuses_downgrade_at_0034(
    empty_database_settings: DatabaseSettings,
) -> None:
    database = Database(empty_database_settings)
    try:
        async with database.migration_connection(target=RUN_EVENT_REVISION) as migrator:
            await migrator.run_sync(
                lambda sync: command.upgrade(alembic_config(sync), RUN_EVENT_REVISION)
            )
        with pytest.raises(
            RuntimeError,
            match="^restore a compatible backup to downgrade event metadata$",
        ):
            async with database.migration_connection(
                target=RUN_EVENT_REVISION
            ) as migrator:
                await migrator.run_sync(
                    lambda sync: command.downgrade(alembic_config(sync), "0033")
                )
        async with database.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == RUN_EVENT_REVISION
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_run_event_metadata_upgrade_preserves_claim_receipt_and_qualifies(
    empty_database_settings: DatabaseSettings,
) -> None:
    database = Database(empty_database_settings)
    try:
        await populate_predecessor(database)
        assert not await database_is_at_head(database)
        async with database.read_snapshot() as reader:
            predecessor = await first_claim_basis_available(reader)
            original = (await reader.execute(select(attempt_dispatcher))).one()
            old_catalog = await native_catalog(reader)

        await database.close()
        if empty_database_settings.dialect is Dialect.POSTGRESQL:
            await asyncio.to_thread(
                assert_postgres_migration_is_independent, empty_database_settings
            )
        else:
            migrated = await upgrade_database(
                empty_database_settings, target=FIRST_CLAIM_CATALOG_REVISION
            )
            repeated = await upgrade_database(
                empty_database_settings, target=FIRST_CLAIM_CATALOG_REVISION
            )
            assert (migrated.from_revision, migrated.to_revision, migrated.steps) == (
                "0033",
                FIRST_CLAIM_CATALOG_REVISION,
                2,
            )
            assert repeated.steps == 0
        database = Database(empty_database_settings)
        assert not await database_is_at_head(database)
        async with database.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            available = await first_claim_basis_available(reader)
            current = (await reader.execute(select(attempt_dispatcher))).one()
            new_catalog = await native_catalog(reader)

        assert predecessor is available is True
        assert revision == FIRST_CLAIM_CATALOG_REVISION
        assert current == original
        assert old_catalog[1] is False
        assert set(old_catalog[0]) <= set(new_catalog[0])
        added = set(new_catalog[0]) - set(old_catalog[0])
        expected: set[str] = (
            set(CATALOG_TABLE_NAMES) if database.dialect is Dialect.SQLITE else set()
        )
        assert added == expected
        assert new_catalog[1] is (database.dialect is Dialect.SQLITE)
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_run_event_metadata_0034_retains_original_receipt(
    empty_database_settings: DatabaseSettings,
) -> None:
    database = Database(empty_database_settings)
    try:
        await populate_predecessor(database)
        async with database.read_snapshot() as reader:
            original = (await reader.execute(select(attempt_dispatcher))).one()
            old_tables, old_index = await native_catalog(reader)
        async with database.migration_connection(
            target=RUN_EVENT_REVISION
        ) as migration:
            await migration.run_sync(
                lambda sync: command.upgrade(alembic_config(sync), RUN_EVENT_REVISION)
            )
    finally:
        await database.close()

    database = Database(empty_database_settings)
    try:
        assert not await database_is_at_head(database)
        async with database.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == RUN_EVENT_REVISION
            assert await first_claim_basis_available(reader)
            assert (await reader.execute(select(attempt_dispatcher))).one() == original
            tables, index = await native_catalog(reader)
            assert tables == old_tables
            assert not old_index
            assert index is (database.dialect is Dialect.SQLITE)
    finally:
        await database.close()


POSTGRES_ORDINARY_MIGRATION = """
import asyncio
import os
import sys

import kora.__main__
from kora.db.connection import Database, Dialect, read_database_settings
from kora.db.first_claim_catalog_v1 import FIRST_CLAIM_CATALOG_REVISION
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database

async def exercise() -> None:
    settings = read_database_settings(os.environ)
    assert settings.dialect is Dialect.POSTGRESQL
    database = Database(settings)
    try:
        assert not await database_is_at_head(database)
        report = await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
        assert (report.from_revision, report.to_revision, report.steps) == (
            "0033", FIRST_CLAIM_CATALOG_REVISION, 2,
        )
        repeat = await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
        assert repeat.steps == 0
        async with database.read_transaction() as reader:
            revision = await reader.run_sync(current_revision)
            assert revision == FIRST_CLAIM_CATALOG_REVISION
    finally:
        await database.close()

assert "kora.db.custody_native" not in sys.modules
asyncio.run(exercise())
assert "kora.db.custody_native" not in sys.modules
"""


def assert_postgres_migration_is_independent(settings: DatabaseSettings) -> None:
    result = run_python(
        ["-c", POSTGRES_ORDINARY_MIGRATION],
        {"KORA_DATABASE_URL": settings.url.render_as_string(hide_password=False)},
    )
    assert result.code == 0, result.stderr.decode()


def sqlite_images(path: Path) -> dict[str, tuple[bytes, int, int, int, int]]:
    return {
        item.name: (
            item.read_bytes(),
            native.st_ctime_ns,
            native.st_mode,
            native.st_dev,
            native.st_ino,
        )
        for item in path.parent.iterdir()
        if item.name
        in {path.name, *(path.name + suffix for suffix in ("-wal", "-shm", "-journal"))}
        for native in (item.stat(),)
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("refuse", [False, True])
async def test_ownerless_probe_retains_scope_until_incumbent_releases(
    tmp_path: Path, refuse: bool
) -> None:
    path = tmp_path.resolve() / "original.db"
    await upgrade_database(parse_database_url(f"sqlite+aiosqlite:///{path}"))
    admit = sqlite_main_admit(path)
    admissions: list[tuple[int, int]] = []

    def observe(descriptor: int, empty: int) -> bool:
        admissions.append((descriptor, empty))
        return not refuse and admit(descriptor, empty)

    def revision(
        connection: Connection, _descriptor: int, _sidecars: bool
    ) -> str | None:
        return current_revision(connection)

    with closing(NativeConnection()) as incumbent:
        incumbent.open(path, False, 0, admit, snapshot="exclusive")
        with pytest.raises(PositionMaintenanceRefused):
            sqlite_snapshot(path, observe, revision)
        assert len(admissions) == 1
        assert not NativeRetirement.drain(path)
    assert NativeRetirement.drain(path)
    assert sqlite_snapshot(path, admit, revision) is not None
    assert NativeRetirement.drain(path)


@pytest.mark.parametrize("checkpointed_wal", [False, True])
def test_classified_snapshot_selects_immutable_without_creating_shm(
    tmp_path: Path, checkpointed_wal: bool
) -> None:
    path = tmp_path.resolve() / "original.db"
    wal = path.with_name(path.name + "-wal")
    wal_image = b""
    with closing(sqlite3.connect(path)) as writer:
        if checkpointed_wal:
            assert writer.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        writer.execute("CREATE TABLE witness(value INTEGER)").close()
        writer.execute("INSERT INTO witness VALUES (7)").close()
        writer.commit()
        if checkpointed_wal:
            wal_image = wal.read_bytes()
            assert wal_image
            checkpoint = writer.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
            assert checkpoint is not None
            busy, frames, copied = checkpoint
            assert busy == 0
            assert frames == copied
            assert frames > 0
    assert set(sqlite_images(path)) == {path.name}
    if checkpointed_wal:
        wal.write_bytes(wal_image)
        wal.chmod(0o600)
    expected = sqlite_images(path)
    admit = sqlite_main_admit(path)
    access: list[int] = []
    inspected: list[bool] = []

    def observe(descriptor: int, empty: int) -> bool:
        access.append(fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE)
        assert not path.with_name(path.name + "-shm").exists()
        return admit(descriptor, empty)

    def value(connection: Connection, descriptor: int, sidecars: bool) -> object:
        assert fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
        inspected.append(sidecars)
        assert not path.with_name(path.name + "-shm").exists()
        return connection.scalar(text("SELECT value FROM witness"))

    assert sqlite_snapshot(path, observe, value, inspect_live=value) == 7
    assert access == [os.O_RDONLY, os.O_RDWR, os.O_RDONLY]
    assert inspected == [checkpointed_wal]
    assert sqlite_images(path) == expected
    assert NativeRetirement.drain(path)


HOLD_ORDINARY_WAL_WRITER = """
import sqlite3
import sys
from contextlib import closing

with closing(sqlite3.connect(sys.argv[1])) as writer:
    assert writer.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("CREATE TABLE witness(value INTEGER)")
    writer.execute("INSERT INTO witness VALUES (17)")
    writer.commit()
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO witness VALUES (23)")
    print("writer held", flush=True)
    assert sys.stdin.buffer.read(1) == b"r"
    writer.rollback()
"""


@pytest.mark.asyncio
async def test_classified_live_snapshot_reuses_reader_with_a_healthy_wal_writer(
    tmp_path: Path,
) -> None:
    path = tmp_path.resolve() / "original.db"
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        HOLD_ORDINARY_WAL_WRITER,
        str(path),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert child.stdout is not None
    try:
        async with asyncio.timeout(10):
            assert await child.stdout.readline() == b"writer held\n"
            expected = sqlite_images(path)
            assert set(expected) == {path.name, path.name + "-wal", path.name + "-shm"}
            admit = sqlite_main_admit(path)
            opened: list[int] = []

            def observe(descriptor: int, empty: int) -> bool:
                opened.append(descriptor)
                return admit(descriptor, empty)

            def values(
                connection: Connection, descriptor: int, sidecars: bool
            ) -> list[object]:
                assert sidecars
                assert opened == [descriptor]
                with connection.execute(text("SELECT value FROM witness")) as rows:
                    return list(rows.scalars())

            assert sqlite_snapshot(path, observe, values) == [17]
            assert NativeRetirement.drain(path)
            assert child.returncode is None
            assert sqlite_images(path) == expected
            stdout, stderr = await child.communicate(b"r")
            assert (child.returncode, stdout, stderr) == (0, b"", b"")
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


@pytest.mark.asyncio
async def test_refusing_legacy_preflight_preserves_existing_empty_companions(
    tmp_path: Path,
) -> None:
    path = tmp_path.resolve() / "original.db"
    address = f"sqlite+aiosqlite:///{path}"
    await upgrade_database(parse_database_url(address), target="0033")
    for suffix in ("-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        sidecar.touch(mode=0o640, exist_ok=False)
        sidecar.chmod(0o640)
    before = sqlite_images(path)
    refusal = await asyncio.to_thread(upgrade, {"KORA_DATABASE_URL": address})
    assert refusal.code == 78
    assert refusal.stdout == b""
    assert sqlite_images(path) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("predecessor", ["0032", "0033", RUN_EVENT_REVISION])
async def test_position_target_refuses_earlier_catalog_before_native_effects(
    empty_database_settings: DatabaseSettings,
    predecessor: str,
) -> None:
    settings = empty_database_settings
    await upgrade_database(settings, target=predecessor)
    database = Database(settings)
    try:
        await legacy(database, await seed(database), range(1, 2))
        async with database.read_snapshot() as reader:
            original = (await reader.execute(select(attempt_dispatcher))).all()
            catalog = await native_catalog(reader)
    finally:
        await database.close()

    sqlite = settings.sqlite_path if settings.dialect is Dialect.SQLITE else None
    images = None if sqlite is None else sqlite_images(sqlite)
    result = await asyncio.to_thread(
        upgrade,
        {"KORA_DATABASE_URL": settings.url.render_as_string(hide_password=False)},
    )
    assert result.code == 78
    assert not result.stdout
    assert "db.migration.finished" not in events(result)
    database = Database(settings)
    try:
        with pytest.raises(PositionMaintenanceRefused):
            async with database.migration_connection() as connection:
                await connection.run_sync(
                    lambda sync: command.upgrade(alembic_config(sync), "head")
                )
        if sqlite is not None:
            assert sqlite_images(sqlite) == images
        async with database.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == predecessor
            assert await native_catalog(reader) == catalog
            assert (await reader.execute(select(attempt_dispatcher))).all() == original
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_run_event_upgrade_refuses_exact_private_0034_and_preserves_database(
    empty_database_settings: DatabaseSettings,
    predecessor_db_upgrade: PredecessorDbUpgrade,
) -> None:
    await check_private_refusal(
        empty_database_settings, predecessor_db_upgrade, "ResolutionError"
    )


@pytest.mark.asyncio
async def test_catalog_upgrade_refuses_exact_private_0034_and_preserves_database(
    empty_database_settings: DatabaseSettings,
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade,
) -> None:
    refusal = (
        "SqliteOrdinaryUpgradeRefused"
        if empty_database_settings.dialect is Dialect.SQLITE
        else "ResolutionError"
    )
    await check_private_refusal(
        empty_database_settings, catalog_predecessor_db_upgrade, refusal
    )


async def check_private_refusal(
    empty_database_settings: DatabaseSettings,
    command_line: PredecessorDbUpgrade,
    refusal: str,
) -> None:
    database = Database(empty_database_settings)
    try:
        await populate_predecessor(database)
        async with database.transaction() as writer:
            await writer.execute(
                text("UPDATE alembic_version SET version_num = '0034'")
            )
        async with database.read_snapshot() as reader:
            before = await native_catalog(reader)
            original = (await reader.execute(select(attempt_dispatcher))).one()

        await close_idle_sqlite_connections(database)
        result = await asyncio.to_thread(
            command_line,
            {
                "KORA_DATABASE_URL": empty_database_settings.url.render_as_string(
                    hide_password=False
                ),
            },
        )
        async with database.read_snapshot() as reader:
            state = await native_catalog(reader)
            revision = await reader.scalar(
                text("SELECT version_num FROM alembic_version")
            )
            current = (await reader.execute(select(attempt_dispatcher))).one()
            with pytest.raises(
                PositionMaintenanceRefused,
                match=r"^Run-event position state was not admitted\.$",
            ):
                await reader.run_sync(current_revision)
            with pytest.raises(
                ClaimSourcesRejected, match="claim sources are unavailable"
            ):
                await first_claim_basis_available(reader)

        migration_failure = next(
            record
            for record in records(result)
            if record["event"] == "db.migration.failed"
        )
        chain = cast(list[dict[str, object]], migration_failure["exception"])
        assert any(item["type"] == refusal for item in chain)
        assert "db.migration.finished" not in events(result)
        assert result.code == 70
        assert result.stdout == b""
        assert revision == "0034"
        assert state == before
        assert current == original
    finally:
        await database.close()


WRONG_SHAPE_CASES = pytest.mark.parametrize(
    ("sqlite", "postgresql"),
    [
        (
            "ALTER TABLE event DROP COLUMN actor",
            "ALTER TABLE event DROP COLUMN actor",
        ),
        (
            "DROP INDEX ix_event_run_page_bounded",
            "DROP INDEX ix_event_run_id_id",
        ),
        (
            "DROP INDEX ix_event_run_page_bounded",
            "ALTER TABLE event DROP CONSTRAINT ck_event_namespace_scope",
        ),
    ],
)


@pytest.mark.asyncio
@WRONG_SHAPE_CASES
async def test_run_event_successor_claim_refuses_wrong_native_shape(
    database: Database,
    sqlite: str,
    postgresql: str,
) -> None:
    await check_rejected_shape(database, POSITION_REVISION, sqlite, postgresql)


@pytest.mark.asyncio
@WRONG_SHAPE_CASES
@pytest.mark.parametrize("revision", [RUN_EVENT_REVISION, FIRST_CLAIM_CATALOG_REVISION])
async def test_historical_claim_refuses_wrong_native_shape(
    empty_database_settings: DatabaseSettings,
    revision: str,
    sqlite: str,
    postgresql: str,
) -> None:
    await upgrade_database(empty_database_settings, target=revision)
    database = Database(empty_database_settings)
    try:
        await check_rejected_shape(database, revision, sqlite, postgresql)
    finally:
        await database.close()


async def check_rejected_shape(
    database: Database,
    revision: str,
    sqlite: str,
    postgresql: str,
) -> None:
    async with database.read_snapshot() as reader:
        assert await reader.run_sync(current_revision) == revision
        assert await first_claim_basis_available(reader)
    async with database.transaction() as writer:
        if database.dialect is Dialect.SQLITE:
            await writer.execute(text("DROP INDEX ix_event_run_page_bounded"))
        if database.dialect is Dialect.POSTGRESQL or sqlite.startswith("ALTER"):
            await writer.execute(
                text(sqlite if database.dialect is Dialect.SQLITE else postgresql)
            )

    async with database.read_snapshot() as reader:
        with pytest.raises(ClaimSourcesRejected, match="claim sources are unavailable"):
            await first_claim_basis_available(reader)

        assert await reader.run_sync(current_revision) == revision
