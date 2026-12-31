import asyncio
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import Connection, event, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.util import await_

from kora.db.attempt_patches import read_patch_chunk, read_patches
from kora.db.attempt_patches_v1 import ATTEMPT_PATCHES_REVISION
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
from kora.db.run_reviews_v1 import RUN_REVIEWS_REVISION
from kora.db.tables import attempt_patch, attempt_patch_payload
from kora.db.team_authorization_schema import attempt_patches_available
from tests.db.cancel_cause_support import migration_lock_count
from tests.db.closing import CONDITION_DEADLINE_SECONDS, ConnectionLedger
from tests.db.seed import DIGEST, START, Seeder
from tests.db.test_attempt_patches import (
    BASE,
    LIMIT,
    PAGE,
    save_bytes,
    seed_patch_scope,
)
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.db.test_postgres_migration_settings import owned_database
from tests.support.databases import encoded_sqlite_settings


@pytest.mark.asyncio
async def test_upgrade_from_0046_preserves_preferences_and_adds_no_patches(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, JUDGE_PREFERENCES_REVISION)
    value = StoredPreference("a" * 64, '{"enabled":true}')
    async with owned_database(settings) as before:
        ready_before = await database_is_at_head(before)
        async with before.transaction() as writer:
            seed = Seeder(writer)
            version = await seed.graph_version(await seed.graph(await seed.namespace()))
            await save_preference(writer, version, DIGEST, None, value)

    report = await upgrade_database(settings)
    repeated = await upgrade_database(settings)
    async with owned_database(settings) as after:
        ready_after = await database_is_at_head(after)
        async with after.read_snapshot() as reader:
            saved = await read_preference(reader, version, DIGEST)
            receipts = (await reader.execute(select(attempt_patch))).all()
            payloads = (await reader.execute(select(attempt_patch_payload))).all()

    assert not ready_before
    assert ready_after
    assert (report.from_revision, report.to_revision, report.steps) == (
        JUDGE_PREFERENCES_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        3,
    )
    assert repeated.steps == 0
    assert saved == value
    assert receipts == payloads == []


@pytest.mark.asyncio
async def test_0046_refuses_downgrade_and_requires_lease_to_advance(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, JUDGE_PREFERENCES_REVISION)
    refusal = (
        pytest.raises(SqliteOrdinaryUpgradeRefused)
        if settings.dialect is Dialect.SQLITE
        else pytest.raises(RuntimeError, match="dedicated migration lease")
    )

    async with owned_database(settings) as database:
        with pytest.raises(
            RuntimeError,
            match="^restore a compatible backup to downgrade judge preferences$",
        ):
            async with database.migration_connection() as migrator:
                await migrator.run_sync(
                    lambda sync: command.downgrade(
                        alembic_config(sync), RUN_REVIEWS_REVISION
                    )
                )
        with refusal:
            async with database.transaction() as writer:
                await writer.run_sync(
                    lambda sync: command.upgrade(
                        alembic_config(sync), ATTEMPT_PATCHES_REVISION
                    )
                )
        async with database.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            absent = await reader.run_sync(attempt_patches_available, previous=True)

    assert revision == JUDGE_PREFERENCES_REVISION
    assert absent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    [
        "ALTER TABLE judge_preference ADD COLUMN unexpected INTEGER",
        "ALTER TABLE run_review ADD COLUMN unexpected INTEGER",
        "CREATE TABLE attempt_patch (attempt_id VARCHAR(26))",
        "CREATE VIEW attempt_patch_payload AS SELECT 1 AS fake",
        "CREATE INDEX ix_attempt_patch_due ON run (id)",
    ],
)
async def test_conflicting_catalog_refuses_upgrade_without_advancing(
    empty_database_settings: DatabaseSettings, damage: str
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, JUDGE_PREFERENCES_REVISION)
    async with owned_database(settings) as database:
        async with database.transaction() as writer:
            await writer.exec_driver_sql(damage)

    with pytest.raises(RuntimeError, match="incompatible attempt patch predecessor"):
        await upgrade_database(settings)
    async with owned_database(settings) as database:
        async with database.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            available = await reader.run_sync(attempt_patches_available)

    assert revision == JUDGE_PREFERENCES_REVISION
    assert not available


@pytest.mark.asyncio
async def test_cancelled_0047_rolls_back_both_tables_and_releases_lease(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, JUDGE_PREFERENCES_REVISION)
    migrating = Database(settings)
    ledger = ConnectionLedger(migrating)
    created = asyncio.Event()
    release = asyncio.Event()

    def pause(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.lstrip().startswith("CREATE TABLE attempt_patch_payload "):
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
            absent = await reader.run_sync(attempt_patches_available, previous=True)
        held = await migration_lock_count(reopened)
    retry = await upgrade_database(settings)

    assert task.cancelled()
    assert ledger.opened == ledger.closed
    assert held == ledger.outstanding == migrating.units_in_flight() == 0
    assert revision == JUDGE_PREFERENCES_REVISION
    assert absent
    assert retry.steps == 3
    assert retry.to_revision == PERSONAL_PUBLICATION_REVISION


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-16le", "UTF-16be"])
async def test_utf16_upgrade_reads_by_byte_and_rejects_changed_due_index(
    tmp_path: Path, encoding: str
) -> None:
    settings = encoded_sqlite_settings(tmp_path / "patch.db", encoding)
    await prepare_revision(settings, JUDGE_PREFERENCES_REVISION)
    data = (b"\x00\xff" * (PAGE // 2)) + b"\x01\x00"
    path = "a" * 64 + "@123." + "b" * 64

    report = await upgrade_database(settings)
    async with owned_database(settings) as database:
        initial = await database_is_at_head(database)
        async with database.transaction() as writer:
            seed = Seeder(writer)
            namespace, run_id, _ = await seed_patch_scope(seed)
            node = await seed.node(run_id, path)
            identity = await seed.attempt(node, "succeeded")
            await save_bytes(writer, identity, data, base=DIGEST)
        async with database.read_snapshot() as reader:
            (record,) = await read_patches(reader, namespace, run_id)
            last = await read_patch_chunk(reader, record, PAGE)
        async with database.transaction() as writer:
            await writer.exec_driver_sql("DROP INDEX ix_attempt_patch_due")
            await writer.exec_driver_sql(
                "CREATE INDEX ix_attempt_patch_due ON attempt_patch "
                "(next_check_at, namespace_id, attempt_id)"
            )
        damaged = await database_is_at_head(database)

    assert report.steps == 3
    assert initial
    assert record.node_path == path
    assert last == b"\x01\x00"
    assert not damaged


@pytest.mark.asyncio
async def test_database_rejects_orphans_duplicates_and_out_of_bounds_values(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace, run_id, node = await seed_patch_scope(seed)
        identity = await seed.attempt(node, "succeeded")
        missing = seed.new_id()
    metadata = insert(attempt_patch).values(
        attempt_id=identity,
        namespace_id=namespace,
        run_id=run_id,
        base_rev=BASE,
        size_bytes=LIMIT,
        sha256=DIGEST,
        stored=True,
        next_check_at=START,
    )
    content = insert(attempt_patch_payload).values(
        attempt_id=identity, payload=b"x", page_hashes=b"y" * 32
    )

    for invalid in (
        metadata.values(attempt_id=missing),
        metadata.values(namespace_id=missing),
        metadata.values(run_id=missing),
        metadata.values(base_rev="a" * 41),
        metadata.values(base_rev="x" * 40),
        metadata.values(sha256="X" * 64),
        metadata.values(sha256="a" * 63),
        metadata.values(size_bytes=-1),
        metadata.values(size_bytes=LIMIT + 1),
        metadata.values(stored=False),
        content,
    ):
        with pytest.raises(IntegrityError):
            async with database.transaction() as writer:
                await writer.execute(invalid)
    async with database.transaction() as writer:
        await writer.execute(metadata)
    for invalid in (
        metadata,
        content.values(page_hashes=b"y" * 31),
        content.values(page_hashes=b"y" * 1377),
        content.values(payload=b"x" * (LIMIT + 1)),
    ):
        with pytest.raises(IntegrityError):
            async with database.transaction() as writer:
                await writer.execute(invalid)
    async with database.read_snapshot() as reader:
        saved = (await reader.execute(select(attempt_patch))).one()
        empty = (await reader.execute(select(attempt_patch_payload))).all()

    assert saved.size_bytes == LIMIT
    assert empty == []
