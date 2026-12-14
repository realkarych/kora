import asyncio
import sqlite3
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager, closing
from multiprocessing import get_context
from multiprocessing.synchronize import Event as ProcessEvent
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from sqlalchemy import Connection, event, insert, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.util import await_

from kora.cel_eval.thread import Evaluator
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import Database, DatabaseSettings, Dialect
from kora.db.first_claim_basis import (
    first_claim_basis_available,
    require_sqlite_claim_catalog,
)
from kora.db.first_claim_catalog_v1 import (
    FIRST_CLAIM_CATALOG_REVISION,
    INSTALLATION,
    PROVIDERS,
    RENDERER,
)
from kora.db.identifiers import encode
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.run_event_maintenance_admission import PositionMaintenanceRefused
from kora.db.run_event_page_v1 import RUN_EVENT_REVISION
from kora.db.tables import attempt_dispatcher, metadata, run_event_position_transition
from tests.api.deployment_cases import evaluator as evaluator
from tests.db.closing import sqlite_contender
from tests.engine.claim_support import claim_case, state
from tests.support.databases import encoded_sqlite_settings, sqlite_settings


@pytest_asyncio.fixture
async def catalog_database(
    empty_database_settings: DatabaseSettings,
) -> AsyncIterator[Database]:
    await upgrade_database(empty_database_settings, target=FIRST_CLAIM_CATALOG_REVISION)
    database = Database(empty_database_settings)
    try:
        yield database
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_first_claim_catalog_refuses_downgrade_without_changing_its_revision(
    catalog_database: Database,
) -> None:
    with pytest.raises(RuntimeError, match="restore a compatible backup"):
        async with catalog_database.migration_connection(
            target=RUN_EVENT_REVISION
        ) as migrator:
            await migrator.run_sync(
                lambda sync: command.downgrade(alembic_config(sync), RUN_EVENT_REVISION)
            )
    async with catalog_database.read_snapshot() as reader:
        assert await reader.run_sync(current_revision) == FIRST_CLAIM_CATALOG_REVISION
        assert await first_claim_basis_available(reader)


@pytest.mark.asyncio
async def test_first_claim_catalog_rejects_extra_native_objects(
    catalog_database: Database,
) -> None:
    schema_damage = (
        f"CREATE INDEX extra_renderer_lookup ON {RENDERER} (descriptor)"
        if catalog_database.dialect is Dialect.SQLITE
        else f"CREATE TABLE {RENDERER} (descriptor bytea)"
    )
    async with catalog_database.read_snapshot() as reader:
        assert await first_claim_basis_available(reader)
    async with catalog_database.transaction() as writer:
        await writer.exec_driver_sql(schema_damage)

    reopened = Database(catalog_database.settings)
    try:
        for composition in (catalog_database, reopened):
            if composition.dialect is Dialect.SQLITE:
                assert not await database_is_at_head(composition)
            async with composition.read_snapshot() as reader:
                with pytest.raises(ClaimSourcesRejected):
                    await first_claim_basis_available(reader)
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", ["0032", "0033", RUN_EVENT_REVISION])
async def test_first_claim_catalog_does_not_belong_to_predecessor(
    empty_database_settings: DatabaseSettings,
    revision: str,
) -> None:
    await upgrade_database(empty_database_settings, target=revision)
    database = Database(empty_database_settings)
    try:
        async with database.transaction() as writer:
            await writer.exec_driver_sql(
                f"CREATE TABLE {RENDERER} (descriptor_sha256 TEXT PRIMARY KEY)"
            )
    finally:
        await database.close()

    reopened = Database(empty_database_settings)
    try:
        async with reopened.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == revision
            with pytest.raises(ClaimSourcesRejected):
                await first_claim_basis_available(reader)
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_first_claim_catalog_rejects_temp_shadow_on_own_checkout(
    tmp_path: Path,
) -> None:
    settings = sqlite_settings(tmp_path / "claim.db")
    await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            assert await first_claim_basis_available(writer)
            await writer.exec_driver_sql(
                f"CREATE TEMP TABLE {RENDERER} (descriptor_sha256 TEXT PRIMARY KEY)"
            )
            with pytest.raises(ClaimSourcesRejected):
                await first_claim_basis_available(writer)
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_cold_writer_cannot_join_catalog_acquisition_at_replaced_main(
    tmp_path: Path,
) -> None:
    original = sqlite_settings(tmp_path / "claim.db")
    successor = sqlite_settings(tmp_path / "replacement.db")
    await upgrade_database(original, target=FIRST_CLAIM_CATALOG_REVISION)
    await upgrade_database(successor, target=FIRST_CLAIM_CATALOG_REVISION)
    with closing(sqlite3.connect(successor.sqlite_path)) as connection:
        assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == (
            "delete",
        )
    replacement = successor.sqlite_path.read_bytes()
    acquired = Database(original)
    try:
        async with acquired.read_snapshot() as reader:
            assert await first_claim_basis_available(reader)
        await acquired.reader_engine.dispose()
        successor.sqlite_path.replace(original.sqlite_path)
        with pytest.raises(OperationalError, match="unable to open"):
            async with acquired.transaction():
                pytest.fail("a replacement main entered the old writer")
        with pytest.raises(OperationalError, match="unable to open"):
            async with acquired.read_snapshot():
                pytest.fail("a replacement main entered the old reader")
        assert original.sqlite_path.read_bytes() == replacement
        assert list(tmp_path.iterdir()) == [original.sqlite_path.resolve()]
    finally:
        await acquired.close()

    restarted = Database(original)
    try:
        async with restarted.read_snapshot() as reader:
            assert await first_claim_basis_available(reader)
        async with restarted.transaction() as writer:
            assert await first_claim_basis_available(writer)
    finally:
        await restarted.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
async def test_sqlite_catalog_enforces_binary_widths_and_immediate_domain_references(
    tmp_path: Path, encoding: str
) -> None:
    settings = encoded_sqlite_settings(tmp_path / "claim.db", encoding)
    await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
    database = Database(settings)
    providers = metadata.tables[PROVIDERS]
    renderer = metadata.tables[RENDERER]
    installation = metadata.tables[INSTALLATION]
    digest = bytes(range(32))
    domain, runtime, vcs, other_domain = (encode(value) for value in range(1, 5))
    provider: dict[str, object] = {
        "role": "runtime",
        "selection_id": runtime,
        "selection_revision": 1,
        "execution_domain_id": domain,
        "provider_name": "local",
        "implementation_version": " " + "~" * 63,
        "descriptor": b"v" * 16_384,
        "descriptor_sha256": digest,
    }
    active: dict[str, object] = {
        "execution_domain_id": domain,
        "generation": 1,
        "host_id": b"host",
        "state_root_device": bytes(8),
        "state_root_inode": bytes([255]) * 8,
        "state_root_owner_uid": 2**32 - 1,
        "runtime_role": "runtime",
        "runtime_selection_id": runtime,
        "runtime_selection_revision": 1,
        "vcs_role": "vcs",
        "vcs_selection_id": vcs,
        "vcs_selection_revision": 1,
        "renderer_behavior_sha256": digest,
    }

    try:
        async with database.transaction() as writer:
            await writer.execute(insert(providers).values(provider))
            await writer.execute(
                insert(providers).values(
                    provider | {"role": "vcs", "selection_id": vcs}
                )
            )
            await writer.execute(
                insert(renderer).values(descriptor_sha256=digest, descriptor=b"v")
            )
        for values in (
            {"provider_name": "Upper"},
            {"selection_id": runtime + "\x00"},
            {"implementation_version": "é"},
            {"descriptor": b"v" * 16_385},
            {"descriptor_sha256": bytes(31)},
            {"selection_revision": 0},
        ):
            with pytest.raises(IntegrityError, match="CHECK constraint failed"):
                async with database.transaction() as writer:
                    await writer.execute(
                        insert(providers).values(
                            provider | {"selection_revision": 2} | values
                        )
                    )
        for values, reason in (
            ({"execution_domain_id": other_domain}, "FOREIGN KEY"),
            ({"renderer_behavior_sha256": bytes(32)}, "FOREIGN KEY"),
            ({"harness_role": "harness"}, "CHECK"),
            ({"state_root_device": bytes(7)}, "CHECK"),
            ({"state_root_owner_uid": 2**32}, "CHECK"),
        ):
            with pytest.raises(IntegrityError, match=f"{reason} constraint failed"):
                async with database.transaction() as writer:
                    await writer.execute(insert(installation).values(active | values))
        async with database.transaction() as writer:
            await writer.execute(insert(installation).values(active))
        async with database.read_snapshot() as reader:
            assert await first_claim_basis_available(reader)
            row = (await reader.execute(select(installation))).mappings().one()
            assert row == active | {
                "harness_role": None,
                "harness_selection_id": None,
                "harness_selection_revision": None,
            }
    finally:
        await database.close()


def hold_ordinary_catalog_reader(
    path: Path, revision: str, entered: ProcessEvent, release: ProcessEvent
) -> None:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT version_num FROM alembic_version").fetchone() == (
            revision,
        )
        entered.set()
        assert release.wait(10)
        reader.rollback()


def ordinary_catalog_files(path: Path) -> dict[str, tuple[int, int, bytes]]:
    files: dict[str, tuple[int, int, bytes]] = {}
    for file in path.parent.glob(f"{path.name}*"):
        identity = file.stat()
        files[file.name] = (identity.st_dev, identity.st_ino, file.read_bytes())
    return files


@asynccontextmanager
async def retain_catalog_reader(path: Path, revision: str) -> AsyncGenerator[None]:
    context = get_context("spawn")
    entered, release = context.Event(), context.Event()
    reader = context.Process(
        target=hold_ordinary_catalog_reader, args=(path, revision, entered, release)
    )
    reader.start()
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        yield
    finally:
        release.set()
        await asyncio.to_thread(reader.join, 5)
        if reader.is_alive():
            reader.terminate()
            await asyncio.to_thread(reader.join, 5)
        assert reader.exitcode == 0
        reader.close()


async def make_retained_catalog_source(
    settings: DatabaseSettings, before: str, after: str, *, foreign: bool = False
) -> None:
    main = settings.sqlite_path
    original = main.read_bytes()
    if after == FIRST_CLAIM_CATALOG_REVISION:
        database = Database(settings)
        try:
            async with database.migration_connection(target=after) as writer:
                async with retain_catalog_reader(main, before):
                    await writer.run_sync(
                        lambda sync: command.upgrade(alembic_config(sync), after)
                    )
                    await writer.commit()
                    await database.writer_engine.dispose()
        finally:
            await database.close()
    else:
        async with retain_catalog_reader(main, before):
            if foreign:
                with closing(sqlite3.connect(main)) as writer, writer:
                    writer.execute("UPDATE alembic_version SET version_num=?", (after,))
            else:
                report = await upgrade_database(settings, target=after)
                assert report.from_revision == before
    assert main.read_bytes() == original
    files = ordinary_catalog_files(main)
    assert set(files) == {main.name, f"{main.name}-wal", f"{main.name}-shm"}
    assert files[f"{main.name}-wal"][2]


@pytest.mark.asyncio
async def test_positioned_claim_and_replay_use_the_acquired_catalog(
    tmp_path: Path, evaluator: Evaluator
) -> None:
    settings = sqlite_settings(tmp_path / "positioned.db")
    await upgrade_database(settings)
    database = Database(settings)
    engines = {database.writer_engine.sync_engine, database.reader_engine.sync_engine}
    statements: list[str] = []

    def observe(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        statements.append(statement)

    try:
        claim = await claim_case(database, evaluator)
        for engine in engines:
            event.listen(engine, "before_cursor_execute", observe)
        try:
            first = await claim.claim(database)
            assert first.delivery is not None
            boundary = len(statements)
            assert (await claim.replay(database)).delivery == first.delivery
        finally:
            for engine in engines:
                event.remove(engine, "before_cursor_execute", observe)
        for phase in (statements[:boundary], statements[boundary:]):
            assert any("FROM run_event_position_transition" in sql for sql in phase)
            assert not any(
                "coalesce(max(type = 'table' AND sql =" in sql for sql in phase
            )
    finally:
        await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("replay", [False, True])
async def test_positioned_claim_cannot_issue_or_replay_during_preparation(
    tmp_path: Path, evaluator: Evaluator, replay: bool
) -> None:
    settings = sqlite_settings(tmp_path / "preparing.db")
    await upgrade_database(settings)
    database = Database(settings)
    try:
        claim = await claim_case(database, evaluator)
        if replay:
            assert (await claim.claim(database)).delivery is not None
        async with database.transaction() as writer:
            await writer.execute(
                update(run_event_position_transition).values(
                    operation="2" * 32, proof="a" * 64, ready=False
                )
            )
        before = await state(database)
        with pytest.raises(ClaimSourcesRejected):
            await claim.claim(database)
        assert await state(database) == before
        assert database.units_in_flight() == 0
        assert database.writer_is_free()
    finally:
        await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["shape", "cookie", "shadow", "readiness"])
async def test_positioned_claim_requires_the_original_shape_and_live_transition(
    tmp_path: Path, change: str
) -> None:
    settings = sqlite_settings(tmp_path / "positioned.db")
    await upgrade_database(settings)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            assert await first_claim_basis_available(writer)
            if change == "readiness":
                await writer.execute(
                    update(run_event_position_transition).values(
                        operation="2" * 32, proof="a" * 64, ready=False
                    )
                )
            else:
                statements = {
                    "shape": "CREATE INDEX extra ON run_event_position(event_id)",
                    "cookie": "CREATE TABLE unrelated (id INTEGER)",
                    "shadow": "CREATE TEMP TABLE run_event_position (id INTEGER)",
                }
                (await writer.exec_driver_sql(statements[change])).close()
            with pytest.raises(ClaimSourcesRejected):
                await require_sqlite_claim_catalog(writer)
            with pytest.raises(ClaimSourcesRejected):
                await first_claim_basis_available(writer)
    finally:
        await database.close()
    reopened = Database(settings)
    try:
        async with reopened.read_snapshot() as reader:
            if change in ("shape", "readiness"):
                with pytest.raises(ClaimSourcesRejected):
                    await first_claim_basis_available(reader)
            else:
                assert await first_claim_basis_available(reader)
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_catalog_upgrade_reads_retained_wal_claim_history(
    tmp_path: Path, evaluator: Evaluator
) -> None:
    settings = sqlite_settings(tmp_path / "claim.db")
    await upgrade_database(settings, target="0033")
    original = Database(settings)
    try:
        claim = await claim_case(original, evaluator)
        first = await claim.claim(original)
        assert first.delivery is not None
    finally:
        await original.close()
    await make_retained_catalog_source(settings, "0033", RUN_EVENT_REVISION)
    report = await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
    assert report.from_revision == RUN_EVENT_REVISION
    observed = Database(settings)
    try:
        replay = await claim.replay(observed)
        assert replay.delivery == first.delivery
        async with observed.read_snapshot() as reader:
            assert (
                await reader.run_sync(current_revision) == FIRST_CLAIM_CATALOG_REVISION
            )
            assert (
                len(tuple(await reader.scalars(select(attempt_dispatcher.c.id)))) == 1
            )
    finally:
        await observed.close()


@pytest.mark.asyncio
async def test_catalog_upgrade_refuses_retained_wal_without_changing_files(
    tmp_path: Path,
) -> None:
    settings = sqlite_settings(tmp_path / "claim.db")
    await upgrade_database(settings, target="0031")
    await make_retained_catalog_source(
        settings, "0031", "run_event_position_0035", foreign=True
    )
    before = ordinary_catalog_files(settings.sqlite_path)
    with pytest.raises(PositionMaintenanceRefused):
        await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
    assert ordinary_catalog_files(settings.sqlite_path) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["error", "cancel"])
async def test_catalog_upgrade_returns_warm_claim_writer_on_interruption(
    tmp_path: Path, evaluator: Evaluator, ending: str
) -> None:
    settings = sqlite_settings(tmp_path / "claim.db")
    await upgrade_database(settings, target=RUN_EVENT_REVISION)
    database = Database(settings)
    reached, release = asyncio.Event(), asyncio.Event()
    try:
        claim = await claim_case(database, evaluator)
        original = await claim.claim(database)
        assert original.delivery is not None
        async with database.transaction() as writer:
            warm = await writer.run_sync(lambda sync: sync.connection.driver_connection)

        def after(
            connection: Connection, cursor: object, statement: str, *arguments: object
        ) -> None:
            if statement.lstrip().startswith(f"CREATE TABLE {PROVIDERS}"):
                reached.set()
                if ending == "error":
                    raise ValueError("test interruption after catalog DDL")
                await_(release.wait())

        async def migrate() -> None:
            async with database.migration_connection(
                target=FIRST_CLAIM_CATALOG_REVISION
            ) as writer:
                await writer.run_sync(
                    lambda sync: command.upgrade(
                        alembic_config(sync), FIRST_CLAIM_CATALOG_REVISION
                    )
                )

        engine = database.writer_engine.sync_engine
        event.listen(engine, "after_cursor_execute", after)
        task = asyncio.create_task(migrate())
        try:
            await asyncio.wait_for(reached.wait(), 5)
            if ending == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(
                    ValueError, match="test interruption after catalog DDL"
                ):
                    await task
        finally:
            release.set()
            event.remove(engine, "after_cursor_execute", after)
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        with sqlite_contender(settings.sqlite_path) as contender:
            contender.execute("BEGIN IMMEDIATE").close()
            contender.rollback()
        async with database.transaction() as writer:
            assert (
                await writer.run_sync(lambda sync: sync.connection.driver_connection)
                is warm
            )
            assert await writer.run_sync(current_revision) == RUN_EVENT_REVISION
            catalog_tables = await writer.exec_driver_sql(
                "SELECT name FROM main.sqlite_schema WHERE name=?", (PROVIDERS,)
            )
            assert catalog_tables.all() == []
        await migrate()
    finally:
        await database.close()
    reopened = Database(settings)
    try:
        async with reopened.read_snapshot() as reader:
            assert (
                await reader.run_sync(current_revision) == FIRST_CLAIM_CATALOG_REVISION
            )
        assert (await claim.replay(reopened)).delivery == original.delivery
    finally:
        await reopened.close()


def interrupt_ordinary_rollback_writer(
    path: Path, written: ProcessEvent, hold: ProcessEvent
) -> None:
    connection = sqlite3.connect(path)
    assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA cache_size=1")
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("CREATE TABLE ordinary_uncommitted (payload BLOB)")
    for _ in range(24):
        connection.execute("INSERT INTO ordinary_uncommitted VALUES (zeroblob(8192))")
    written.set()
    assert hold.wait(10)


@pytest.mark.asyncio
async def test_catalog_upgrade_defers_hot_journal_to_predecessor(
    tmp_path: Path,
) -> None:
    settings = sqlite_settings(tmp_path / "claim.db")
    await upgrade_database(settings, target=RUN_EVENT_REVISION)
    path = settings.sqlite_path
    original = path.read_bytes()
    context = get_context("spawn")
    written, hold = context.Event(), context.Event()
    crashed = context.Process(
        target=interrupt_ordinary_rollback_writer, args=(path, written, hold)
    )
    crashed.start()
    try:
        assert await asyncio.to_thread(written.wait, 5)
        crashed.terminate()
        await asyncio.to_thread(crashed.join, 5)
        assert crashed.exitcode == -15
    finally:
        if crashed.is_alive():
            crashed.terminate()
            await asyncio.to_thread(crashed.join, 5)
        crashed.close()
    before = ordinary_catalog_files(path)
    assert before[path.name][2] != original
    assert before[f"{path.name}-journal"][2].startswith(
        bytes.fromhex("d9d505f920a163d7")
    )
    with pytest.raises(PositionMaintenanceRefused):
        await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
    assert ordinary_catalog_files(path) == before
    recovered = await upgrade_database(settings, target=RUN_EVENT_REVISION)
    assert recovered.from_revision == recovered.to_revision == RUN_EVENT_REVISION
    assert recovered.steps == 0
    report = await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
    assert report.from_revision == RUN_EVENT_REVISION


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", ["0001", "0031", "0033", RUN_EVENT_REVISION])
async def test_catalog_accepts_the_contiguous_ordinary_ancestry(
    tmp_path: Path, revision: str
) -> None:
    settings = sqlite_settings(tmp_path / "historical.db")
    await upgrade_database(settings, target=revision)
    original = settings.sqlite_path.stat()
    report = await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
    assert (report.from_revision, report.to_revision) == (
        revision,
        FIRST_CLAIM_CATALOG_REVISION,
    )
    resulting = settings.sqlite_path.stat()
    assert (resulting.st_dev, resulting.st_ino) == (original.st_dev, original.st_ino)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["delete", "retained"])
async def test_catalog_current_preserves_the_original_files(
    tmp_path: Path, mode: str
) -> None:
    settings = sqlite_settings(tmp_path / "current.db")
    path = settings.sqlite_path
    if mode == "retained":
        await upgrade_database(settings, target=RUN_EVENT_REVISION)
        await make_retained_catalog_source(
            settings, RUN_EVENT_REVISION, FIRST_CLAIM_CATALOG_REVISION
        )
    else:
        await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
        with closing(sqlite3.connect(path)) as current:
            assert current.execute("PRAGMA journal_mode=DELETE").fetchone() == (
                "delete",
            )
    before = ordinary_catalog_files(path)
    report = await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
    assert (report.from_revision, report.to_revision, report.steps) == (
        FIRST_CLAIM_CATALOG_REVISION,
        FIRST_CLAIM_CATALOG_REVISION,
        0,
    )
    assert ordinary_catalog_files(path) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wal", [None, b"", bytes(32)], ids=["absent", "empty", "invalid-header"]
)
async def test_catalog_refuses_shm_without_committed_wal(
    tmp_path: Path, wal: bytes | None
) -> None:
    settings = sqlite_settings(tmp_path / "ambiguous.db")
    path = settings.sqlite_path
    await upgrade_database(settings, target="0033")
    if wal is not None:
        path.with_name(f"{path.name}-wal").write_bytes(wal)
    path.with_name(f"{path.name}-shm").write_bytes(b"orphaned index")
    before = ordinary_catalog_files(path)
    with pytest.raises(PositionMaintenanceRefused):
        await upgrade_database(settings, target=FIRST_CLAIM_CATALOG_REVISION)
    assert ordinary_catalog_files(path) == before
