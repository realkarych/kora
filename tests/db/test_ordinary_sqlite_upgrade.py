import asyncio
import sqlite3
from contextlib import closing
from multiprocessing import get_context
from multiprocessing.synchronize import Event as ProcessEvent
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, event, func, select
from sqlalchemy.util import await_

from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database, DatabaseSettings
from kora.db.first_claim_catalog_v1 import FIRST_CLAIM_CATALOG_REVISION
from kora.db.migrations import current_revision
from kora.db.migrations.environment import alembic_config
from kora.db.run_event_page_v1 import (
    RUN_EVENT_REVISION,
    SQLITE_EVENT_PAGE_INDEX,
    sqlite_run_event_page_available,
)
from kora.db.run_event_position_v1 import POSITION_REVISION
from kora.db.tables import (
    attempt_dispatcher,
    attempt_first_claim_basis,
    first_claim_catalog_tables,
    namespace,
)
from tests.api.deployment_cases import evaluator as evaluator
from tests.db.closing import sqlite_contender
from tests.db.predecessor import PredecessorDbUpgrade
from tests.db.seed import Seeder
from tests.db.test_db_upgrade_process import events, records, upgrade
from tests.engine.claim_support import claim_case
from tests.support.databases import sqlite_settings
from tests.support.observability import ProcessResult


async def prepare_revision(settings: DatabaseSettings, revision: str) -> None:
    database = Database(settings)
    try:
        async with database.migration_connection(target=revision) as writer:
            await writer.run_sync(
                lambda sync: command.upgrade(alembic_config(sync), revision)
            )
    finally:
        await database.close()


def hold_upgrade_reader(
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


def hold_upgrade_writer(
    settings: DatabaseSettings,
    revision: str,
    entered: ProcessEvent,
    release: ProcessEvent,
) -> None:
    async def keep_writer() -> None:
        previous = Database(settings)
        try:
            async with previous.transaction() as writer:
                assert await writer.run_sync(current_revision) == revision
                entered.set()
                assert await asyncio.to_thread(release.wait, 20)
                assert await writer.run_sync(current_revision) == revision
        finally:
            await previous.close()

    asyncio.run(keep_writer())


def leave_uncommitted_rollback(
    path: Path, changed: ProcessEvent, release: ProcessEvent
) -> None:
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA cache_size=8").close()
        writer.execute("PRAGMA synchronous=FULL").close()
        writer.execute("BEGIN IMMEDIATE").close()
        writer.execute("UPDATE legacy_payload SET contents = zeroblob(4096)").close()
        changed.set()
        assert release.wait(20)
        writer.execute("ROLLBACK").close()


def sqlite_files(path: Path) -> dict[str, tuple[int, int, bytes]]:
    files: dict[str, tuple[int, int, bytes]] = {}
    for file in path.parent.glob(f"{path.name}*"):
        identity = file.stat()
        files[file.name] = (identity.st_dev, identity.st_ino, file.read_bytes())
    return files


async def retain_upgrade_wal(
    settings: DatabaseSettings, before: str, after: str, *, foreign: bool = False
) -> None:
    main = settings.sqlite_path
    original = main.read_bytes()
    context = get_context("spawn")
    entered, release = context.Event(), context.Event()
    reader = context.Process(
        target=hold_upgrade_reader, args=(main, before, entered, release)
    )
    reader.start()
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        if foreign:
            with closing(sqlite3.connect(main)) as writer, writer:
                writer.execute("UPDATE alembic_version SET version_num=?", (after,))
        elif before == after:
            database = Database(settings)
            try:
                async with database.transaction() as writer:
                    await Seeder(writer).namespace("retained-head")
            finally:
                await database.close()
        else:
            await prepare_revision(settings, after)
    finally:
        release.set()
        await asyncio.to_thread(reader.join, 5)
        if reader.is_alive():
            reader.terminate()
            await asyncio.to_thread(reader.join, 5)
        assert reader.exitcode == 0
        reader.close()
    assert main.read_bytes() == original
    files = sqlite_files(main)
    assert set(files) == {main.name, f"{main.name}-wal", f"{main.name}-shm"}
    assert files[f"{main.name}-wal"][2]


async def run_upgrade_cli(
    settings: DatabaseSettings, command_line: PredecessorDbUpgrade
) -> ProcessResult:
    return await asyncio.to_thread(
        command_line,
        {"KORA_DATABASE_URL": settings.url.render_as_string(hide_password=False)},
    )


async def expect_refusal(
    settings: DatabaseSettings,
    installed: PredecessorDbUpgrade,
    before: dict[str, tuple[int, int, bytes]],
    *,
    hidden: bytes | None = None,
) -> None:
    for executable, code in ((installed, 70), (upgrade, 78)):
        refusal = await run_upgrade_cli(settings, executable)
        assert (refusal.code, refusal.stdout) == (code, b"")
        if hidden is not None:
            assert hidden not in refusal.stderr
        assert sqlite_files(settings.sqlite_path) == before


async def expect_upgrade(
    settings: DatabaseSettings, before: str, steps: int, installed: PredecessorDbUpgrade
) -> None:
    result = await run_upgrade_cli(settings, installed)
    assert (result.code, result.stdout) == (
        0,
        f"{FIRST_CLAIM_CATALOG_REVISION}\n".encode(),
    )
    observed = {record["event"]: record for record in records(result)}
    assert observed["db.migration.started"]["from_revision"] == before
    assert observed["db.migration.finished"]["steps"] == steps
    assert "db.migration.failed" not in events(result)


def test_ordinary_upgrade_head_retains_the_exact_contiguous_ancestry() -> None:
    script = ScriptDirectory.from_config(alembic_config())
    assert script.get_heads() == [POSITION_REVISION]
    assert [migration.revision for migration in script.walk_revisions()] == [
        POSITION_REVISION,
        FIRST_CLAIM_CATALOG_REVISION,
        RUN_EVENT_REVISION,
        *(f"{number:04}" for number in range(33, 0, -1)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["0033", RUN_EVENT_REVISION])
async def test_ordinary_upgrade_cli_preserves_receipt_from_wal(
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade,
    tmp_path: Path,
    evaluator: Evaluator,
    source: str,
) -> None:
    settings = sqlite_settings(tmp_path / "claim.db")
    await prepare_revision(settings, "0032")
    main = settings.sqlite_path
    original = main.read_bytes()
    context = get_context("spawn")
    entered, release = context.Event(), context.Event()
    reader = context.Process(
        target=hold_upgrade_reader, args=(main, "0032", entered, release)
    )
    reader.start()
    database = Database(settings)
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        await prepare_revision(settings, "0033")
        claim = await claim_case(database, evaluator)
        first = await claim.claim(database)
        assert first.delivery is not None
        async with database.read_snapshot() as snapshot:
            assert await snapshot.run_sync(current_revision) == "0033"
            receipt = (await snapshot.execute(select(attempt_dispatcher))).one()
            basis = (await snapshot.execute(select(attempt_first_claim_basis))).one()
    finally:
        try:
            await database.close()
        finally:
            release.set()
            await asyncio.to_thread(reader.join, 5)
            if reader.is_alive():
                reader.terminate()
                await asyncio.to_thread(reader.join, 5)
            assert reader.exitcode == 0
            reader.close()
    assert main.read_bytes() == original
    assert main.with_name(f"{main.name}-wal").stat().st_size > 0
    if source == RUN_EVENT_REVISION:
        await retain_upgrade_wal(settings, "0033", RUN_EVENT_REVISION)
    await expect_upgrade(
        settings, source, 2 if source == "0033" else 1, catalog_predecessor_db_upgrade
    )
    after = sqlite_files(main)
    await expect_upgrade(
        settings, FIRST_CLAIM_CATALOG_REVISION, 0, catalog_predecessor_db_upgrade
    )
    assert sqlite_files(main) == after
    reopened = Database(settings)
    try:
        assert (await claim.replay(reopened)).delivery == first.delivery
        async with reopened.read_snapshot() as reader:
            assert (
                await reader.run_sync(current_revision) == FIRST_CLAIM_CATALOG_REVISION
            )
            assert await sqlite_run_event_page_available(reader)
            assert (await reader.execute(select(attempt_dispatcher))).one() == receipt
            assert (
                await reader.execute(select(attempt_first_claim_basis))
            ).one() == basis
            for table in first_claim_catalog_tables:
                assert await reader.scalar(select(func.count()).select_from(table)) == 0
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("journal_mode", ["delete", "wal", "retained"])
async def test_ordinary_upgrade_cli_accepts_an_original_0031_database(
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade,
    tmp_path: Path,
    journal_mode: str,
) -> None:
    settings = sqlite_settings(tmp_path / "ordinary.db")
    await prepare_revision(settings, "0030" if journal_mode == "retained" else "0031")
    previous = Database(settings)
    try:
        async with previous.transaction() as writer:
            namespace_id = await Seeder(writer).namespace("retained")
            saved = (await writer.execute(select(namespace))).one()
    finally:
        await previous.close()
    main = settings.sqlite_path
    if journal_mode == "retained":
        await retain_upgrade_wal(settings, "0030", "0031")
    else:
        with closing(sqlite3.connect(main)) as previous_native:
            assert previous_native.execute(
                f"PRAGMA journal_mode={journal_mode}"
            ).fetchone() == (journal_mode,)
        assert set(sqlite_files(main)) == {main.name}
    identities = sqlite_files(main)
    await expect_upgrade(settings, "0031", 4, catalog_predecessor_db_upgrade)
    after = sqlite_files(main)
    await expect_upgrade(
        settings, FIRST_CLAIM_CATALOG_REVISION, 0, catalog_predecessor_db_upgrade
    )
    assert sqlite_files(main) == after
    assert after[main.name][:2] == identities[main.name][:2]
    reopened = Database(settings)
    try:
        async with reopened.read_snapshot() as reader:
            assert (
                await reader.run_sync(current_revision) == FIRST_CLAIM_CATALOG_REVISION
            )
            assert await sqlite_run_event_page_available(reader)
            assert (
                await reader.execute(
                    select(namespace).where(namespace.c.id == namespace_id)
                )
            ).one() == saved
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("revision", "steps"), [("0031", 4), (RUN_EVENT_REVISION, 1)])
async def test_ordinary_upgrade_cli_refuses_a_held_predecessor_writer(
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade,
    tmp_path: Path,
    revision: str,
    steps: int,
) -> None:
    settings = sqlite_settings(tmp_path / "maintenance.db")
    await prepare_revision(settings, revision)
    main = settings.sqlite_path
    context = get_context("spawn")
    entered, release = context.Event(), context.Event()
    predecessor = context.Process(
        target=hold_upgrade_writer, args=(settings, revision, entered, release)
    )
    predecessor.start()
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        before = sqlite_files(main)
        await expect_refusal(settings, catalog_predecessor_db_upgrade, before)
    finally:
        release.set()
        await asyncio.to_thread(predecessor.join, 5)
        if predecessor.is_alive():
            predecessor.terminate()
            await asyncio.to_thread(predecessor.join, 5)
        assert predecessor.exitcode == 0
        predecessor.close()

    closed = Database(settings)
    try:
        async with closed.read_transaction() as reader:
            assert await reader.run_sync(current_revision) == revision
    finally:
        await closed.close()

    await expect_upgrade(settings, revision, steps, catalog_predecessor_db_upgrade)
    await expect_upgrade(
        settings, FIRST_CLAIM_CATALOG_REVISION, 0, catalog_predecessor_db_upgrade
    )
    assert (main.stat().st_dev, main.stat().st_ino) == before[main.name][:2]
    reopened = Database(settings)
    try:
        async with reopened.read_transaction() as reader:
            assert (
                await reader.run_sync(current_revision) == FIRST_CLAIM_CATALOG_REVISION
            )
            assert await sqlite_run_event_page_available(reader)
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", ["run_event_position_0035", "foreign_revision"])
async def test_ordinary_upgrade_cli_refuses_a_foreign_wal_without_file_effects(
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade, tmp_path: Path, revision: str
) -> None:
    settings = sqlite_settings(tmp_path / "foreign.db")
    await prepare_revision(settings, RUN_EVENT_REVISION)
    await retain_upgrade_wal(settings, RUN_EVENT_REVISION, revision, foreign=True)
    before = sqlite_files(settings.sqlite_path)
    await expect_refusal(
        settings, catalog_predecessor_db_upgrade, before, hidden=revision.encode()
    )
    with sqlite_contender(settings.sqlite_path) as contender:
        contender.execute("BEGIN IMMEDIATE").close()
        contender.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("companion", ["-wal", "-shm", "-journal"])
async def test_ordinary_upgrade_cli_refuses_orphaned_companion(
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade, tmp_path: Path, companion: str
) -> None:
    settings = sqlite_settings(tmp_path / "absent.db")
    path = settings.sqlite_path
    path.with_name(path.name + companion).write_bytes(b"orphan")
    before = sqlite_files(path)
    await expect_refusal(settings, catalog_predecessor_db_upgrade, before)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["delete", "retained"])
async def test_ordinary_upgrade_cli_current_files_are_physically_unchanged(
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade, tmp_path: Path, mode: str
) -> None:
    settings = sqlite_settings(tmp_path / "current.db")
    main = settings.sqlite_path
    await expect_upgrade(settings, "base", 35, catalog_predecessor_db_upgrade)
    if mode == "retained":
        await retain_upgrade_wal(
            settings, FIRST_CLAIM_CATALOG_REVISION, FIRST_CLAIM_CATALOG_REVISION
        )
    else:
        with closing(sqlite3.connect(main)) as previous:
            assert previous.execute("PRAGMA journal_mode=delete").fetchone() == (
                "delete",
            )
    frozen = sqlite_files(main)
    await expect_upgrade(
        settings, FIRST_CLAIM_CATALOG_REVISION, 0, catalog_predecessor_db_upgrade
    )
    assert sqlite_files(main) == frozen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wal", [None, b"", bytes(32)], ids=["absent", "empty", "invalid-header"]
)
async def test_ordinary_upgrade_cli_refuses_shm_without_committed_wal(
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade,
    tmp_path: Path,
    wal: bytes | None,
) -> None:
    settings = sqlite_settings(tmp_path / "ambiguous.db")
    await prepare_revision(settings, "0033")
    main = settings.sqlite_path
    if wal is not None:
        main.with_name(f"{main.name}-wal").write_bytes(wal)
    main.with_name(f"{main.name}-shm").write_bytes(b"orphaned index")
    frozen = sqlite_files(main)
    await expect_refusal(settings, catalog_predecessor_db_upgrade, frozen)


@pytest.mark.asyncio
async def test_ordinary_upgrade_cli_refuses_hot_rollback_until_recovered(
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade,
    tmp_path: Path,
) -> None:
    settings = sqlite_settings(tmp_path / "recovery.db")
    await prepare_revision(settings, "0033")
    main = settings.sqlite_path
    journal = main.with_name(f"{main.name}-journal")
    with closing(sqlite3.connect(main)) as previous, previous:
        assert previous.execute("PRAGMA journal_mode=delete").fetchone() == ("delete",)
        previous.execute("CREATE TABLE legacy_payload(contents BLOB NOT NULL)").close()
        previous.executemany(
            "INSERT INTO legacy_payload VALUES (?)",
            ((b"original" * 512,) for _ in range(32)),
        ).close()
    original_main = main.read_bytes()
    context = get_context("spawn")
    changed, release = context.Event(), context.Event()
    owner = context.Process(
        target=leave_uncommitted_rollback, args=(main, changed, release)
    )
    owner.start()
    try:
        assert await asyncio.to_thread(changed.wait, 5)
        assert main.read_bytes() != original_main
        assert journal.read_bytes().startswith(bytes.fromhex("d9d505f920a163d7"))
    finally:
        if owner.is_alive():
            owner.kill()
        await asyncio.to_thread(owner.join, 5)
        assert owner.exitcode == -9
        owner.close()
    frozen = sqlite_files(main)
    await expect_refusal(settings, catalog_predecessor_db_upgrade, frozen)
    with closing(sqlite3.connect(main)) as previous:
        assert previous.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone() == ("0033",)
        payloads = previous.execute("SELECT DISTINCT contents FROM legacy_payload")
        assert payloads.fetchall() == [(b"original" * 512,)]
    assert not journal.exists()
    await expect_upgrade(settings, "0033", 2, catalog_predecessor_db_upgrade)


@pytest.mark.asyncio
async def test_ordinary_upgrade_cli_refuses_unversioned_nonempty_database(
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade,
    tmp_path: Path,
) -> None:
    settings = sqlite_settings(tmp_path / "unversioned.db")
    path = settings.sqlite_path
    with closing(sqlite3.connect(path)) as previous, previous:
        previous.execute(
            "CREATE TABLE retained_payload(contents TEXT NOT NULL)"
        ).close()
        previous.execute("INSERT INTO retained_payload VALUES ('content')").close()
    before = sqlite_files(path)
    await expect_refusal(settings, catalog_predecessor_db_upgrade, before)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["error", "cancel"])
async def test_ordinary_ddl_after_an_earlier_commit_releases_the_warm_writer(
    tmp_path: Path, ending: str
) -> None:
    settings = sqlite_settings(tmp_path / "warm.db")
    await prepare_revision(settings, "0033")
    database = Database(settings)
    reached, release = asyncio.Event(), asyncio.Event()
    engine = database.writer_engine.sync_engine

    def after(
        connection: Connection, cursor: object, statement: str, *arguments: object
    ) -> None:
        if statement.lstrip().startswith(f"CREATE INDEX {SQLITE_EVENT_PAGE_INDEX}"):
            reached.set()
            if ending == "error":
                raise ValueError("test interruption after migration DDL")
            await_(release.wait())

    async def migrate() -> None:
        async with database.migration_connection(
            target=FIRST_CLAIM_CATALOG_REVISION
        ) as writer:
            assert await writer.run_sync(current_revision) == "0033"
            await writer.commit()
            await writer.run_sync(
                lambda sync: command.upgrade(
                    alembic_config(sync), FIRST_CLAIM_CATALOG_REVISION
                )
            )

    try:
        async with database.transaction() as writer:
            warm = await writer.run_sync(lambda sync: sync.connection.driver_connection)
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
                    ValueError, match="test interruption after migration DDL"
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
            assert await writer.run_sync(current_revision) == "0033"
            indexes = await writer.exec_driver_sql(
                "SELECT name FROM main.sqlite_schema WHERE name=?",
                (SQLITE_EVENT_PAGE_INDEX,),
            )
            assert indexes.all() == []
        await migrate()
    finally:
        await database.close()
