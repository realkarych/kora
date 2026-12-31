import asyncio
import os
import socket
import sqlite3
import subprocess
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Literal

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, event, func, select
from sqlalchemy.util import await_

from kora.cel_eval.thread import Evaluator
from kora.db.artifact_reads_v1 import ARTIFACT_READS_REVISION
from kora.db.attempt_patches_v1 import ATTEMPT_PATCHES_REVISION
from kora.db.attempt_traces_v1 import ATTEMPT_TRACES_REVISION
from kora.db.completion import complete, wait_through_cancellations
from kora.db.connection import Database, DatabaseSettings
from kora.db.evaluations_v1 import EVALUATIONS_REVISION
from kora.db.experiments_v1 import EXPERIMENTS_REVISION
from kora.db.first_claim_catalog_v1 import FIRST_CLAIM_CATALOG_REVISION
from kora.db.graph_default_v1 import GRAPH_DEFAULT_REVISION
from kora.db.judge_preferences_v1 import JUDGE_PREFERENCES_REVISION
from kora.db.migrations import current_revision
from kora.db.migrations.environment import alembic_config
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.protection_v1 import PROTECTION_REVISION
from kora.db.run_event_page_v1 import (
    RUN_EVENT_REVISION,
    SQLITE_EVENT_PAGE_INDEX,
    sqlite_run_event_page_available,
)
from kora.db.run_list_v1 import RUN_LIST_REVISION
from kora.db.run_reviews_v1 import RUN_REVIEWS_REVISION
from kora.db.run_revisions import RUNTIME_FOUNDATIONS_REVISION
from kora.db.state_rotation_v1 import STATE_ROTATION_REVISION
from kora.db.tables import (
    attempt_dispatcher,
    attempt_first_claim_basis,
    first_claim_catalog_tables,
    namespace,
)
from kora.db.team_authorization_v1 import TEAM_AUTHORIZATION_REVISION
from kora.db.webhook_binding_v1 import WEBHOOK_BINDING_REVISION
from tests.api.deployment_cases import evaluator as evaluator
from tests.db.closing import sqlite_contender
from tests.db.seed import Seeder
from tests.db.test_db_upgrade_process import events, records, upgrade
from tests.engine.claim_support import claim_case
from tests.support.databases import sqlite_settings
from tests.support.observability import ProcessResult


async def prepare_revision(settings: DatabaseSettings, revision: str) -> None:
    database = Database(settings)
    try:
        async with database.migration_connection(
            ordinary_upgrade=revision
            in (
                FIRST_CLAIM_CATALOG_REVISION,
                TEAM_AUTHORIZATION_REVISION,
                GRAPH_DEFAULT_REVISION,
                WEBHOOK_BINDING_REVISION,
                ARTIFACT_READS_REVISION,
                RUN_LIST_REVISION,
                PROTECTION_REVISION,
                EVALUATIONS_REVISION,
                EXPERIMENTS_REVISION,
                ATTEMPT_TRACES_REVISION,
                RUN_REVIEWS_REVISION,
                JUDGE_PREFERENCES_REVISION,
                ATTEMPT_PATCHES_REVISION,
                RUNTIME_FOUNDATIONS_REVISION,
                PERSONAL_PUBLICATION_REVISION,
                STATE_ROTATION_REVISION,
            )
        ) as writer:
            await writer.run_sync(
                lambda sync: command.upgrade(alembic_config(sync), revision)
            )
    finally:
        await database.close()


def release_peer(
    process: subprocess.Popen[bytes], control: socket.socket, *, interrupt: bool
) -> None:
    try:
        if interrupt:
            process.kill()
        else:
            control.sendall(b"L")
    finally:
        try:
            status = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if not interrupt and process.poll() is None:
                try:
                    process.terminate()
                finally:
                    process.wait(timeout=5)
            raise
        assert status == (-9 if interrupt else 0)


async def finish_peer(
    process: subprocess.Popen[bytes],
    control: socket.socket,
    original: BaseException | None,
    *,
    interrupt: bool,
) -> None:
    task = asyncio.create_task(
        asyncio.to_thread(release_peer, process, control, interrupt=interrupt)
    )
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        await wait_through_cancellations(task)
        if task.exception() is not None:
            failure = original if original is not None else cancelled
            failure.add_note("SQLite peer cleanup failed during cancellation")
        if original is None:
            raise
        original.add_note("SQLite peer cleanup received cancellation")
    except (AssertionError, OSError, subprocess.TimeoutExpired) as error:
        if original is None:
            raise
        original.add_note(f"SQLite peer cleanup failed: {type(error).__name__}")


@asynccontextmanager
async def upgrade_peer(
    mode: Literal["reader", "writer", "rollback"], path: Path, revision: str
) -> AsyncGenerator[None]:
    control, child = socket.socketpair()
    with control, child:
        control.setblocking(False)
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tests.db.ordinary_sqlite_upgrade_peer",
                mode,
                str(path),
                revision,
                str(child.fileno()),
            ],
            cwd=Path(__file__).resolve().parents[2],
            env={"PATH": os.environ["PATH"]},
            stdin=subprocess.DEVNULL,
            pass_fds=(child.fileno(),),
        )
        original = None
        try:
            child.close()
            async with asyncio.timeout(5):
                ready = await asyncio.get_running_loop().sock_recv(control, 2)
            assert ready == b"R"
            assert process.poll() is None
            yield
        except BaseException as error:
            original = error
            raise
        finally:
            await finish_peer(process, control, original, interrupt=mode == "rollback")
        assert control.recv(1) == b""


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
    async with upgrade_peer("reader", main, before):
        if foreign:
            with closing(sqlite3.connect(main)) as writer, writer:
                writer.execute("UPDATE alembic_version SET version_num=?", (after,))
        elif before == after:
            database = Database(settings)
            try:
                async with database.transaction() as writer:
                    await Seeder(writer).namespace("retained-head")
            finally:
                await complete(database.close())
        else:
            await complete(prepare_revision(settings, after))
    assert main.read_bytes() == original
    files = sqlite_files(main)
    assert set(files) == {main.name, f"{main.name}-wal", f"{main.name}-shm"}
    assert files[f"{main.name}-wal"][2]


async def run_upgrade_cli(settings: DatabaseSettings) -> ProcessResult:
    return await asyncio.to_thread(
        upgrade,
        {"KORA_DATABASE_URL": settings.url.render_as_string(hide_password=False)},
    )


async def expect_upgrade(settings: DatabaseSettings, before: str, steps: int) -> None:
    result = await run_upgrade_cli(settings)
    assert (result.code, result.stdout) == (
        0,
        f"{STATE_ROTATION_REVISION}\n".encode(),
    )
    observed = {record["event"]: record for record in records(result)}
    assert observed["db.migration.started"]["from_revision"] == before
    assert observed["db.migration.finished"]["steps"] == steps
    assert "db.migration.failed" not in events(result)


def test_ordinary_upgrade_head_retains_the_exact_contiguous_ancestry() -> None:
    script = ScriptDirectory.from_config(alembic_config())
    assert script.get_heads() == [STATE_ROTATION_REVISION]
    assert [migration.revision for migration in script.walk_revisions()] == [
        STATE_ROTATION_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        RUNTIME_FOUNDATIONS_REVISION,
        ATTEMPT_PATCHES_REVISION,
        JUDGE_PREFERENCES_REVISION,
        RUN_REVIEWS_REVISION,
        ATTEMPT_TRACES_REVISION,
        EXPERIMENTS_REVISION,
        EVALUATIONS_REVISION,
        PROTECTION_REVISION,
        RUN_LIST_REVISION,
        ARTIFACT_READS_REVISION,
        WEBHOOK_BINDING_REVISION,
        GRAPH_DEFAULT_REVISION,
        TEAM_AUTHORIZATION_REVISION,
        FIRST_CLAIM_CATALOG_REVISION,
        RUN_EVENT_REVISION,
        *(f"{number:04}" for number in range(33, 0, -1)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["0033", RUN_EVENT_REVISION])
async def test_ordinary_upgrade_cli_preserves_receipt_from_wal(
    tmp_path: Path, evaluator: Evaluator, source: str
) -> None:
    settings = sqlite_settings(tmp_path / "claim.db")
    await prepare_revision(settings, "0032")
    main = settings.sqlite_path
    original = main.read_bytes()
    async with upgrade_peer("reader", main, "0032"):
        database = Database(settings)
        try:
            await complete(prepare_revision(settings, "0033"))
            claim = await claim_case(database, evaluator)
            first = await claim.claim(database)
            assert first.delivery is not None
            async with database.read_snapshot() as snapshot:
                assert await snapshot.run_sync(current_revision) == "0033"
                receipt = (await snapshot.execute(select(attempt_dispatcher))).one()
                basis = (
                    await snapshot.execute(select(attempt_first_claim_basis))
                ).one()
        finally:
            await complete(database.close())
    assert main.read_bytes() == original
    assert main.with_name(f"{main.name}-wal").stat().st_size > 0
    if source == RUN_EVENT_REVISION:
        await retain_upgrade_wal(settings, "0033", RUN_EVENT_REVISION)
    await expect_upgrade(settings, source, 17 if source == "0033" else 16)
    after = sqlite_files(main)
    await expect_upgrade(settings, STATE_ROTATION_REVISION, 0)
    assert sqlite_files(main) == after
    reopened = Database(settings)
    try:
        assert (await claim.replay(reopened)).delivery == first.delivery
        async with reopened.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == STATE_ROTATION_REVISION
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
    tmp_path: Path, journal_mode: str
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
    await expect_upgrade(settings, "0031", 19)
    after = sqlite_files(main)
    await expect_upgrade(settings, STATE_ROTATION_REVISION, 0)
    assert sqlite_files(main) == after
    assert after[main.name][:2] == identities[main.name][:2]
    reopened = Database(settings)
    try:
        async with reopened.read_snapshot() as reader:
            assert await reader.run_sync(current_revision) == STATE_ROTATION_REVISION
            assert await sqlite_run_event_page_available(reader)
            assert (
                await reader.execute(
                    select(namespace).where(namespace.c.id == namespace_id)
                )
            ).one() == saved
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("revision", "steps"),
    [
        ("0031", 19),
        (RUN_EVENT_REVISION, 16),
        (FIRST_CLAIM_CATALOG_REVISION, 15),
        (TEAM_AUTHORIZATION_REVISION, 14),
        (GRAPH_DEFAULT_REVISION, 13),
        (WEBHOOK_BINDING_REVISION, 12),
        (ARTIFACT_READS_REVISION, 11),
        (RUN_LIST_REVISION, 10),
        (PROTECTION_REVISION, 9),
        (EVALUATIONS_REVISION, 8),
        (EXPERIMENTS_REVISION, 7),
        (ATTEMPT_TRACES_REVISION, 6),
        (RUN_REVIEWS_REVISION, 5),
        (JUDGE_PREFERENCES_REVISION, 4),
        (ATTEMPT_PATCHES_REVISION, 3),
        (RUNTIME_FOUNDATIONS_REVISION, 2),
        (PERSONAL_PUBLICATION_REVISION, 1),
    ],
)
async def test_ordinary_upgrade_cli_refuses_a_held_predecessor_writer(
    tmp_path: Path, revision: str, steps: int
) -> None:
    settings = sqlite_settings(tmp_path / "maintenance.db")
    await prepare_revision(settings, revision)
    main = settings.sqlite_path
    async with upgrade_peer("writer", main, revision):
        before = sqlite_files(main)
        refusal = await complete(run_upgrade_cli(settings))
        assert (refusal.code, refusal.stdout) == (70, b"")
        assert sqlite_files(main) == before

    closed = Database(settings)
    try:
        async with closed.read_transaction() as reader:
            assert await reader.run_sync(current_revision) == revision
    finally:
        await closed.close()

    await expect_upgrade(settings, revision, steps)
    await expect_upgrade(settings, STATE_ROTATION_REVISION, 0)
    assert (main.stat().st_dev, main.stat().st_ino) == before[main.name][:2]
    reopened = Database(settings)
    try:
        async with reopened.read_transaction() as reader:
            assert await reader.run_sync(current_revision) == STATE_ROTATION_REVISION
            assert await sqlite_run_event_page_available(reader)
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "revision",
    [
        "run_event_position_0035",
        "run_event_position_0036",
        "run_event_position_0037",
        "run_event_position_0038",
        "foreign_revision",
    ],
)
async def test_ordinary_upgrade_cli_refuses_a_foreign_wal_without_file_effects(
    tmp_path: Path, revision: str
) -> None:
    settings = sqlite_settings(tmp_path / "foreign.db")
    await prepare_revision(settings, RUN_EVENT_REVISION)
    await retain_upgrade_wal(settings, RUN_EVENT_REVISION, revision, foreign=True)
    before = sqlite_files(settings.sqlite_path)
    result = await run_upgrade_cli(settings)
    assert (result.code, result.stdout) == (70, b"")
    assert revision.encode() not in result.stderr
    assert sqlite_files(settings.sqlite_path) == before
    with sqlite_contender(settings.sqlite_path) as contender:
        contender.execute("BEGIN IMMEDIATE").close()
        contender.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("companion", ["-wal", "-shm", "-journal"])
async def test_ordinary_upgrade_cli_refuses_orphaned_companion(
    tmp_path: Path, companion: str
) -> None:
    settings = sqlite_settings(tmp_path / "absent.db")
    path = settings.sqlite_path
    path.with_name(path.name + companion).write_bytes(b"orphan")
    before = sqlite_files(path)
    refusal = await run_upgrade_cli(settings)
    assert (refusal.code, refusal.stdout) == (70, b"")
    assert sqlite_files(path) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["delete", "retained"])
async def test_ordinary_upgrade_cli_current_files_are_physically_unchanged(
    tmp_path: Path, mode: str
) -> None:
    settings = sqlite_settings(tmp_path / "current.db")
    main = settings.sqlite_path
    await expect_upgrade(settings, "base", 50)
    if mode == "retained":
        await retain_upgrade_wal(
            settings, STATE_ROTATION_REVISION, STATE_ROTATION_REVISION
        )
    else:
        with closing(sqlite3.connect(main)) as previous:
            assert previous.execute("PRAGMA journal_mode=delete").fetchone() == (
                "delete",
            )
    frozen = sqlite_files(main)
    await expect_upgrade(settings, STATE_ROTATION_REVISION, 0)
    assert sqlite_files(main) == frozen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wal", [None, b"", bytes(32)], ids=["absent", "empty", "invalid-header"]
)
async def test_ordinary_upgrade_cli_refuses_shm_without_committed_wal(
    tmp_path: Path, wal: bytes | None
) -> None:
    settings = sqlite_settings(tmp_path / "ambiguous.db")
    await prepare_revision(settings, "0033")
    main = settings.sqlite_path
    if wal is not None:
        main.with_name(f"{main.name}-wal").write_bytes(wal)
    main.with_name(f"{main.name}-shm").write_bytes(b"orphaned index")
    frozen = sqlite_files(main)
    refusal = await run_upgrade_cli(settings)
    assert (refusal.code, refusal.stdout) == (70, b"")
    assert sqlite_files(main) == frozen


@pytest.mark.asyncio
async def test_ordinary_upgrade_cli_refuses_hot_rollback_until_recovered(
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
    async with upgrade_peer("rollback", main, "0033"):
        assert main.read_bytes() != original_main
        assert journal.read_bytes().startswith(bytes.fromhex("d9d505f920a163d7"))
    frozen = sqlite_files(main)
    result = await run_upgrade_cli(settings)
    assert (result.code, result.stdout) == (70, b"")
    assert sqlite_files(main) == frozen
    with closing(sqlite3.connect(main)) as previous:
        assert previous.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone() == ("0033",)
        payloads = previous.execute("SELECT DISTINCT contents FROM legacy_payload")
        assert payloads.fetchall() == [(b"original" * 512,)]
    assert not journal.exists()
    await expect_upgrade(settings, "0033", 17)


@pytest.mark.asyncio
async def test_ordinary_upgrade_cli_refuses_unversioned_nonempty_database(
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
    refusal = await run_upgrade_cli(settings)
    assert (refusal.code, refusal.stdout) == (70, b"")
    assert sqlite_files(path) == before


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
        async with database.migration_connection(ordinary_upgrade=True) as writer:
            assert await writer.run_sync(current_revision) == "0033"
            await writer.commit()
            await writer.run_sync(
                lambda sync: command.upgrade(alembic_config(sync), "head")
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
