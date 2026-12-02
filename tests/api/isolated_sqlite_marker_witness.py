import asyncio
import base64
import errno
import fcntl
import hashlib
import os
import select
import sqlite3
import subprocess
import sys
import zlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Thread, current_thread

import pytest
from alembic import command as alembic_command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection as SqlConnection
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.util import await_

from kora.db.connection import IsolatedMetadataMain
from kora.db.custody_models import CustodyUnavailable
from kora.db.custody_native import CustodyLatch
from kora.db.custody_schema import (
    ISOLATED_FRONTIER_REVISION,
    ISOLATED_PARTICIPANT_REVISION,
)
from kora.db.custody_sqlite import CustodySQLiteConnection
from kora.db.custody_writer import CustodyDriverConnection
from kora.db.first_claim_basis import SQLITE_DDL as FIRST_CLAIM_DDL
from kora.db.identifiers import is_identifier
from kora.db.migrations.environment import (
    ISOLATED_ANCESTRY,
    MIGRATIONS_DIRECTORY,
    IsolatedAncestry,
    alembic_config,
    current_revision,
    upgrade_to_head,
)
from kora.db.run_event_maintenance_admission import (
    POSITION_AUTHORITY,
    PositionMaintenanceRefused,
    fresh_position_authority,
)
from kora.db.run_event_page_v1 import SQLITE_EVENT_DDL
from kora.db.run_event_position_v1 import POSITION_REVISION
from kora.sqlite.driver import Connection
from kora.standalone.custody import (
    FirstFrontierCut,
    IsolatedSchema,
    ParticipantCut,
    isolated_marker_owner_retained,
)
from scripts.ci.isolated_sqlite_binding import PRIVATE_MIGRATIONS
from tests.api.guarded_sqlite_prebind_child import (
    API_UID,
    BINDING_LIMIT,
    OTHER_UID,
    WITNESS_TIMEOUT,
    FileIdentity,
    LaunchBinding,
    WitnessCase,
    command,
    fixture_message,
    held_main_descriptors,
    native_identity,
    start_bound_child,
    unprivileged,
)

MODULE: str = "tests.api.guarded_sqlite_marker_child"
NATIVE_PAGE: int = 4096
PRIVATE_CASES: tuple[bytes, ...] = (b"KJT1", b"KMT1")
MIGRATION_CASES: frozenset[WitnessCase] = frozenset(
    (
        WitnessCase.MIGRATION,
        WitnessCase.MIGRATION_CANCELLED,
        WitnessCase.MIGRATION_PRE_CANCEL,
        WitnessCase.MIGRATION_BLOCKED,
        WitnessCase.MIGRATION_UNSETTLED,
        WitnessCase.MIGRATION_PARTIAL_SHM,
        WitnessCase.MIGRATION_UNMAP_UNKNOWN,
        WitnessCase.MIGRATION_ACQUIRE_FAILED,
        WitnessCase.MIGRATION_JOURNAL_UNKNOWN,
        WitnessCase.MIGRATION_JOURNAL_WITHDRAWN,
    )
)
FRONTIER_UNKNOWN = frozenset(
    {
        WitnessCase.FRONTIER_SYNC_UNKNOWN,
        WitnessCase.FRONTIER_READBACK_UNKNOWN,
    }
)
STARTUP_CASES = frozenset(
    {
        WitnessCase.NATIVE_STARTUP,
        WitnessCase.STARTUP_UNCERTAIN,
        WitnessCase.STARTUP_CHECKOUT_WITHDRAWN,
    }
)
PARTICIPANT_CASES = STARTUP_CASES | {
    WitnessCase.PARTICIPANT,
    WitnessCase.PARTICIPANT_WITHDRAWN,
}
FRONTIER_CASES = (
    FRONTIER_UNKNOWN
    | PARTICIPANT_CASES
    | {
        WitnessCase.FRONTIER,
        WitnessCase.FRONTIER_ABORT,
        WitnessCase.FRONTIER_HELD,
        WitnessCase.FRONTIER_CANCELLED,
    }
)
MIGRATED_COPY_LIMIT: int = 2 * 1024 * 1024
MIGRATED_WIRE_LIMIT: int = 128 * 1024


def combined_alembic_config(connection: SqlConnection) -> Config:
    config = alembic_config(connection)
    config.set_main_option("path_separator", "newline")
    config.set_main_option(
        "version_locations",
        f"{MIGRATIONS_DIRECTORY / 'versions'}\n{PRIVATE_MIGRATIONS}",
    )
    return config


def assert_empty_catalog(connection: SqlConnection) -> None:
    assert current_revision(connection) is None
    with connection.exec_driver_sql("SELECT name FROM main.sqlite_schema") as catalog:
        assert catalog.all() == []


def assert_combined_upgrade_refuses_empty_catalog(
    connection: SqlConnection, config: Config, target: str
) -> None:
    original = connection.get_transaction()
    assert original is not None
    assert original.is_active
    assert_empty_catalog(connection)
    with pytest.raises(
        PositionMaintenanceRefused,
        match=r"^Run-event position state was not admitted\.$",
    ):
        alembic_command.upgrade(config, target)
    assert connection.get_transaction() is original
    assert original.is_active
    assert_empty_catalog(connection)


def assert_private_checkout_refusals(
    connection: SqlConnection, original: CustodyDriverConnection, attempt: Connection
) -> None:
    config = combined_alembic_config(connection)
    graph = ScriptDirectory.from_config(config)
    expected = tuple(
        script.revision
        for script in graph.iterate_revisions(ISOLATED_FRONTIER_REVISION, "base")
    )[::-1]
    transaction = connection.get_transaction()
    assert transaction is not None
    proof = IsolatedAncestry(connection, original, attempt, transaction, expected)
    proof.require_checkout(connection)
    assert POSITION_AUTHORITY not in connection.info

    with pytest.raises(PositionMaintenanceRefused):
        fresh_position_authority(connection)
    with pytest.raises(PositionMaintenanceRefused):
        upgrade_to_head(connection, "0001")
    assert_combined_upgrade_refuses_empty_catalog(connection, config, "0001")
    assert_combined_upgrade_refuses_empty_catalog(connection, config, POSITION_REVISION)

    config.attributes[ISOLATED_ANCESTRY] = proof
    assert_combined_upgrade_refuses_empty_catalog(connection, config, POSITION_REVISION)
    assert_combined_upgrade_refuses_empty_catalog(
        connection, config, ISOLATED_PARTICIPANT_REVISION
    )
    assert proof.applied == 0
    proof.require_checkout(connection)

    def end_native_transaction() -> None:
        assert attempt.in_transaction
        attempt.rollback()
        assert not attempt.in_transaction

    await_(original.custody_worker(end_native_transaction))
    assert connection.get_transaction() is transaction
    assert transaction.is_active
    with pytest.raises(CustodyUnavailable):
        proof.require_checkout(connection)
    with pytest.raises(CustodyUnavailable):
        alembic_command.upgrade(config, ISOLATED_FRONTIER_REVISION)
    assert proof.applied == 0
    assert_empty_catalog(connection)


@dataclass(frozen=True)
class ObservedMetadataMain(IsolatedMetadataMain):
    cancel: Callable[[], None] | None

    @staticmethod
    def canceller(case: WitnessCase) -> Callable[[], None] | None:
        if case is not WitnessCase.CANCELLED:
            return None
        task = asyncio.current_task()
        assert task is not None
        loop = asyncio.get_running_loop()

        def cancel() -> None:
            loop.call_soon_threadsafe(task.cancel)

        return cancel

    def require_j_released(self) -> None:
        journal = self.path.parent / "custody-parent" / "custody" / "authority.sqlite3"
        assert not held_main_descriptors(native_identity(journal))
        order = journal.parent / "journal-order.lock"
        assert len(held_main_descriptors(native_identity(order))) == 1

    def open(self, attempt: Connection) -> Connection:
        self.require_j_released()
        return super().open(attempt)

    def mark(self, attempt: Connection) -> None:
        self.require_j_released()
        super().mark(attempt)
        if self.cancel is not None:
            assert not attempt.settled()
            assert len(held_main_descriptors(native_identity(self.path))) == 1
            self.cancel()


def cancel_on_original_loop() -> Callable[[], None]:
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()

    def request() -> None:
        delivered = Event()

        def cancel() -> None:
            task.cancel()
            loop.call_soon(delivered.set)

        loop.call_soon_threadsafe(cancel)
        assert delivered.wait(WITNESS_TIMEOUT)

    return request


def schema_canceller() -> Callable[[str], None]:
    cancel = cancel_on_original_loop()
    called = Event()

    def trace(statement: str) -> None:
        if "CREATE TABLE alembic_version" in statement and not called.is_set():
            called.set()
            cancel()
            barrier(b"MIGRATING")

    return trace


@dataclass(frozen=True)
class NativeStartupTerminal:
    attempt: CustodySQLiteConnection
    transaction: str
    thread: Thread
    held: tuple[FileIdentity, ...]


@dataclass(frozen=True)
class ObservedSchemaMain(ObservedMetadataMain):
    trace: Callable[[str], None] | None
    case: WitnessCase

    workers: list[Thread] = field(default_factory=list[Thread], init=False)
    first_statements: list[str] = field(default_factory=list[str], init=False)
    active_modes: list[bool] = field(default_factory=list[bool], init=False)
    active_attempts: list[CustodySQLiteConnection] = field(
        default_factory=list[CustodySQLiteConnection], init=False
    )
    active_commits: list[Thread] = field(default_factory=list[Thread], init=False)
    startup_terminals: list[NativeStartupTerminal] = field(
        default_factory=list[NativeStartupTerminal], init=False
    )
    withdraw_startup_checkout: Event = field(default_factory=Event, init=False)
    withdrawn_startup_drivers: list[CustodyDriverConnection] = field(
        default_factory=list[CustodyDriverConnection], init=False
    )

    @asynccontextmanager
    async def private_checkout(
        self,
        driver: CustodyDriverConnection,
        require_live: Callable[[], None],
        *,
        readonly: bool = False,
    ) -> AsyncGenerator[AsyncConnection]:
        async with super().private_checkout(
            driver, require_live, readonly=readonly
        ) as connection:
            if not readonly and self.withdraw_startup_checkout.is_set():
                self.withdraw_startup_checkout.clear()
                self.withdrawn_startup_drivers.append(driver)
                barrier(b"STARTUP_WRITER_OPEN")
            yield connection

    def open_private_checkout(
        self,
        attempt: CustodySQLiteConnection,
        require_live: Callable[[], None],
        require_acl: Callable[[int], None],
        *,
        readonly: bool = False,
    ) -> Connection:
        self.require_j_released()
        active = len(self.workers) > 1
        assert not self.workers[0].is_alive()
        assert current_thread() is not self.workers[0]
        if active:
            assert self.case in PARTICIPANT_CASES
            self.active_attempts.append(attempt)
        else:
            self.workers.append(current_thread())
        native = super().open_private_checkout(
            attempt, require_live, require_acl, readonly=readonly
        )
        if active:
            self.active_modes.append(readonly)
        native.set_trace_callback(
            (lambda statement: self.record_active_statement(attempt, statement))
            if active
            else self.record_first_statement
        )
        return native

    def record_active_statement(
        self, attempt: CustodySQLiteConnection, statement: str
    ) -> None:
        if statement == "COMMIT":
            self.active_commits.append(current_thread())
        if self.case in STARTUP_CASES and statement in {"COMMIT", "ROLLBACK"}:
            paths = (
                self.path,
                self.path.with_name("main.db-wal"),
                self.path.with_name("main.db-shm"),
            )
            identities = tuple(native_identity(path) for path in paths)
            assert all(held_main_descriptors(item) for item in identities)
            assert mapped(identities[-1])
            self.startup_terminals.append(
                NativeStartupTerminal(attempt, statement, current_thread(), identities)
            )

    def record_first_statement(self, statement: str) -> None:
        if statement.startswith("RELEASE custody_inner_"):
            self.first_statements.append("inner")
        elif statement.startswith("INSERT INTO main.custody_frontier"):
            self.first_statements.append("insert")
        elif statement.startswith("SELECT format_version, metadata_id"):
            self.first_statements.append("readback")
        elif statement.startswith("RELEASE custody_outer_"):
            self.first_statements.append("outer")
        elif statement == "COMMIT":
            self.require_j_released()
            self.first_statements.append("commit")
        elif statement == "ROLLBACK":
            self.first_statements.append("rollback")

    async def verify_migration_checkout(
        self,
        connection: AsyncConnection,
        original: CustodyDriverConnection,
        creator: Callable[[], Awaitable[CustodyDriverConnection]],
    ) -> None:
        await super().verify_migration_checkout(connection, original, creator)
        with pytest.raises(CustodyUnavailable):
            await creator()
        candidate = original.native_candidate
        assert candidate is not None
        with pytest.raises(sqlite3.ProgrammingError) as refusal:
            await original.custody_worker(
                lambda: candidate.checkpoint_isolated_migration(True)
            )
        assert refusal.value.sqlite_errorcode == sqlite3.SQLITE_MISUSE
        if self.case is WitnessCase.MIGRATION:
            probe = await connection.begin()
            try:
                await connection.run_sync(
                    assert_private_checkout_refusals, original, candidate
                )
            finally:
                await probe.rollback()

    def mark(self, attempt: Connection) -> None:
        super().mark(attempt)
        self.workers.append(current_thread())
        if self.trace is not None:
            attempt.set_trace_callback(self.trace)
        if self.case is WitnessCase.MIGRATION_ACQUIRE_FAILED:
            stop_during_acquire(attempt)

    def observe_migration(self, descriptor: int, stage: int) -> bool:
        super().observe_migration(descriptor, stage)
        shm = self.path.with_name("main.db-shm")
        selected = native_identity(shm)
        if self.case is WitnessCase.MIGRATION_PARTIAL_SHM and stage == 1:
            assert held_main_descriptors(selected) == (descriptor,)
            assert not mapped(selected)
            barrier(b"SHM_ACQUIRED")
            return False
        if self.case is WitnessCase.MIGRATION_UNMAP_UNKNOWN and stage == 2:
            assert not held_main_descriptors(selected)
            assert not mapped(selected)
            return False
        return True


def stop_during_acquire(attempt: Connection) -> None:
    armed = Event()
    interrupted = Event()

    def trace(statement: str) -> None:
        if statement.strip().upper() == "PRAGMA MAIN.JOURNAL_MODE=WAL":
            armed.set()

    def progress() -> int:
        if not armed.is_set() or interrupted.is_set():
            return 0
        interrupted.set()
        barrier(b"ACQUIRE_INTERRUPTED")
        return 1

    attempt.set_trace_callback(trace)
    attempt.set_progress_handler(progress, 1)


def mapped(identity: FileIdentity) -> bool:
    expected_device, expected_inode = identity
    for line in Path("/proc/self/maps").read_text().splitlines():
        fields = line.split(maxsplit=5)
        major, minor = (int(piece, 16) for piece in fields[3].split(":"))
        if (
            os.makedev(major, minor) == expected_device
            and int(fields[4]) == expected_inode
        ):
            return True
    return False


def observe_schema(
    original: ObservedSchemaMain,
    journal: Path,
    case: WitnessCase,
    refuse_repeat: Callable[[], Awaitable[None]],
) -> IsolatedSchema:
    main = original.path
    sidecars = tuple(main.with_name(main.name + suffix) for suffix in ("-wal", "-shm"))
    captured: list[FileIdentity] = []
    held = (
        journal.parent / name
        for name in ("recovery.lock", "lifetime.lock", "commit.lock")
    )
    locks = tuple(held)
    cancel = (
        cancel_on_original_loop() if case is WitnessCase.MIGRATION_CANCELLED else None
    )

    def require_scope() -> None:
        assert all(
            len(held_main_descriptors(native_identity(path))) == 2 for path in locks
        )
        assert (journal.parent / "recovery.lock").read_bytes() == b"\x5a"
        assert not held_main_descriptors(native_identity(journal))

    def checkpoint_done() -> None:
        require_scope()
        captured.extend(native_identity(path) for path in (main, *sidecars))
        assert len(set(captured)) == 3
        assert all(len(held_main_descriptors(key)) == 1 for key in captured)
        assert mapped(captured[2])
        barrier(b"CHECKPOINT")

    def metadata_retired() -> None:
        require_scope()
        assert len(captured) == 3
        assert all(not held_main_descriptors(key) for key in captured)
        assert not mapped(captured[2])
        assert all(not path.exists() for path in sidecars)
        barrier(b"MAIN_RETIRED")

    lock_bindings: tuple[tuple[int, ...], ...] = ()

    def journal_retired() -> None:
        nonlocal lock_bindings
        require_scope()
        lock_bindings = tuple(
            held_main_descriptors(native_identity(path)) for path in locks
        )
        barrier(b"JOURNAL_RETIRED")

    def require_active_journal() -> None:
        assert all(
            len(held_main_descriptors(native_identity(path))) == 2 for path in locks
        )
        assert len(held_main_descriptors(native_identity(journal))) == 1
        assert (
            len(
                held_main_descriptors(
                    native_identity(journal.parent / "journal-order.lock")
                )
            )
            == 2
        )

    def journal_dispatch() -> None:
        require_active_journal()
        if cancel is not None:
            cancel()
        barrier(b"JOURNAL_PENDING")

    def journal_committed() -> None:
        require_active_journal()
        barrier(b"JOURNAL_COMMITTED")
        if case is WitnessCase.MIGRATION_JOURNAL_UNKNOWN:
            raise CustodyUnavailable

    original_requester = asyncio.current_task()
    requester_interrupted = asyncio.Event()
    writer_files: tuple[FileIdentity, ...] = ()
    observed: list[FirstFrontierCut] = []
    repeat: asyncio.Future[None] | None = None

    def first_frontier(cut: FirstFrontierCut) -> None:
        nonlocal writer_files, repeat
        assert isolated_marker_owner_retained()
        assert cut not in observed
        observed.append(cut)
        assert not held_main_descriptors(native_identity(journal))
        assert (
            len(
                held_main_descriptors(
                    native_identity(journal.parent / "journal-order.lock")
                )
            )
            == 1
        )
        opening = cut in {
            FirstFrontierCut.WRITTEN,
            FirstFrontierCut.SYNCHRONIZED,
            FirstFrontierCut.READBACK,
            FirstFrontierCut.OPENED,
        }
        latch = CustodyLatch.OPEN if opening else CustodyLatch.ARMED
        assert locks[0].read_bytes() == latch.value
        assert (
            tuple(held_main_descriptors(native_identity(path)) for path in locks[:2])
            == lock_bindings[:2]
        )
        assert [
            len(held_main_descriptors(native_identity(path))) for path in locks
        ] == [
            2,
            2,
            1 if opening or cut is FirstFrontierCut.JOURNAL_CLOSED else 2,
        ]
        assert len(original.workers) == 2
        if cut is FirstFrontierCut.PREPARED:
            writer_files = tuple(native_identity(path) for path in (main, *sidecars))
            assert len(set(writer_files)) == 3
            assert original.first_statements == ["readback"]
        if cut in {FirstFrontierCut.PREPARED, FirstFrontierCut.COMMITTED}:
            assert original.workers[1].is_alive()
            assert all(len(held_main_descriptors(key)) == 1 for key in writer_files)
            assert mapped(writer_files[2])
        else:
            assert not original.workers[1].is_alive()
            assert all(not held_main_descriptors(key) for key in writer_files)
            assert not mapped(writer_files[2])
            assert all(not path.exists() for path in sidecars)
        if cut is FirstFrontierCut.COMMITTED:
            if case is WitnessCase.FRONTIER_HELD:
                repeat = asyncio.ensure_future(refuse_repeat())
            assert original.first_statements == [
                "readback",
                "inner",
                "insert",
                "readback",
                "outer",
                "commit",
            ]
        if cut is FirstFrontierCut.RETIRED and case is WitnessCase.FRONTIER_HELD:
            assert repeat is not None
            assert repeat.done()
            repeat.result()
        if cut is FirstFrontierCut.RETIRED and case is WitnessCase.FRONTIER_ABORT:
            assert original.first_statements == ["readback", "rollback"]
        if cut is FirstFrontierCut.ACTIVE and case is WitnessCase.FRONTIER_CANCELLED:
            assert original_requester is not None
            original_requester.cancel()
        barrier(cut.value.encode("ascii"))
        if (case, cut) in {
            (WitnessCase.FRONTIER_ABORT, FirstFrontierCut.PREPARED),
            (WitnessCase.FRONTIER_SYNC_UNKNOWN, FirstFrontierCut.SYNCHRONIZED),
            (WitnessCase.FRONTIER_READBACK_UNKNOWN, FirstFrontierCut.READBACK),
        }:
            raise CustodyUnavailable

    async def require_interruption() -> None:
        await asyncio.wait_for(requester_interrupted.wait(), timeout=WITNESS_TIMEOUT)
        require_scope()
        barrier(b"FIRST_CANCEL_DELIVERED")

    return IsolatedSchema(
        PRIVATE_MIGRATIONS,
        checkpoint_done,
        metadata_retired,
        journal_dispatch,
        journal_committed,
        journal_retired,
        first_frontier if case in FRONTIER_CASES else None,
        before_open=require_interruption
        if case is WitnessCase.FRONTIER_CANCELLED
        else None,
        requester_interrupted=requester_interrupted
        if case is WitnessCase.FRONTIER_CANCELLED
        else None,
    )


def observe_participant(
    main: ObservedSchemaMain, journal: Path
) -> Callable[[ParticipantCut], None]:
    directory = journal.parent
    keys = ("recovery.lock", "lifetime.lock", "commit.lock", "journal-order.lock")
    names = (main.path.with_name("main.db-wal"), main.path.with_name("main.db-shm"))
    files: tuple[FileIdentity, ...] = ()
    original_rl: tuple[tuple[int, ...], ...] = ()
    closure_c: tuple[int, ...] = ()

    def observe(cut: ParticipantCut) -> None:
        nonlocal files, original_rl, closure_c
        held = tuple(
            held_main_descriptors(native_identity(directory / name)) for name in keys
        )
        journal_fd = held_main_descriptors(native_identity(journal))
        main_fd = held_main_descriptors(native_identity(main.path))
        assert (directory / keys[0]).read_bytes() == CustodyLatch.OPEN.value
        assert bool(journal_fd) == (cut is ParticipantCut.REGISTRAR_COMMITTED)
        if cut is ParticipantCut.CLOSED:
            assert held == ((), (), (), ())
            assert main.active_modes == [True, False, True, False]
            assert len(main.active_commits) == 2
            assert all(not worker.is_alive() for worker in main.active_commits)
            assert all(not held_main_descriptors(key) for key in files)
            assert not mapped(files[-1])
        else:
            assert tuple(map(len, held)) == (
                2,
                2,
                2,
                2 if cut is ParticipantCut.REGISTRAR_COMMITTED else 1,
            )
        if cut is ParticipantCut.BEFORE_REGISTRATION:
            original_rl = held[:2]
        elif cut is not ParticipantCut.CLOSED:
            assert original_rl == held[:2]
        if cut in {
            ParticipantCut.BEFORE_REGISTRATION,
            ParticipantCut.REGISTRAR_COMMITTED,
            ParticipantCut.REGISTRAR_RETIRED,
        }:
            assert main.active_attempts == []
        if cut is ParticipantCut.CLOSING:
            closure_c = held[2]
            assert len(main.active_commits) == 1
        if cut in {
            ParticipantCut.FRONTIER_LIVE,
            ParticipantCut.PROJECTION_LIVE,
            ParticipantCut.ENROLLMENT_COMMITTED,
            ParticipantCut.CLOSURE_COMMITTED,
        }:
            assert len(main_fd) == 1
            read = cut in {ParticipantCut.FRONTIER_LIVE, ParticipantCut.PROJECTION_LIVE}
            assert fcntl.fcntl(main_fd[0], fcntl.F_GETFL) & os.O_ACCMODE == (
                os.O_RDONLY if read else os.O_RDWR
            )
            files = tuple(native_identity(path) for path in names)
            assert all(len(held_main_descriptors(key)) == 1 for key in files)
            assert mapped(files[-1])
            if cut is ParticipantCut.CLOSURE_COMMITTED:
                assert closure_c == held[2]
                assert len(main.active_commits) == 2
        else:
            assert not main_fd
            assert not any(path.exists() for path in names)
            assert not any(held_main_descriptors(key) or mapped(key) for key in files)
        barrier(cut.value.encode("ascii"))

    return observe


def assert_mountpoint_pinned(main: Path) -> None:
    for operation in (
        main.unlink,
        lambda: main.rename(main.with_name("unexpected.db")),
    ):
        try:
            operation()
        except OSError as error:
            if error.errno != errno.EBUSY:
                raise
        else:
            raise AssertionError("the original mountpoint could be removed")


def checkpoint(path: Path, marker: bytes) -> None:
    assert len(held_main_descriptors(native_identity(path))) == 1
    assert not any(
        path.with_name(path.name + suffix).exists()
        for suffix in ("-wal", "-shm", "-journal")
    )
    barrier(marker)


def barrier(marker: bytes) -> None:
    sys.stdout.buffer.write(marker + b"\n")
    sys.stdout.flush()
    assert select.select([sys.stdin.buffer], [], [], WITNESS_TIMEOUT)[0]
    assert sys.stdin.buffer.read(1) == b"1"


def copy_original(path: Path, target: Path, marker: bytes) -> None:
    with path.open("rb") as handle:
        source = handle.read(NATIVE_PAGE + 1)
    assert len(source) == NATIVE_PAGE
    assert source[68:72] == marker
    assert source[18:20] == b"\x01\x01"
    target.write_bytes(source)
    with closing(sqlite3.connect(f"{target.as_uri()}?immutable=1", uri=True)) as copy:
        assert copy.execute("SELECT count(*) FROM sqlite_schema").fetchone() == (0,)
    os.chown(target, API_UID, API_UID)
    fixture_message(
        f"MARKER {marker.decode()} sha256={hashlib.sha256(source).hexdigest()}"
    )


def check_refusal(
    binding: LaunchBinding, case: WitnessCase, main: Path, *, withdrawn: bool = False
) -> None:
    with start_bound_child(case, module=MODULE) as owned:
        if case is WitnessCase.FOREIGN:
            binding = binding.model_copy(update={"launcher": os.getppid()})
        elif case is WitnessCase.INEXACT and not withdrawn:
            binding = binding.model_copy(update={"main": (1, 1)})
        if withdrawn:
            owned.scope.close()
        if case is not WitnessCase.ABSENT:
            owned.startup.write(binding.model_dump_json().encode("ascii"))
        owned.startup.close()
        result, _ = owned.process.communicate(timeout=WITNESS_TIMEOUT)
        assert owned.process.returncode == 0
        assert result == b"REFUSED\n"
        assert main.stat().st_size == 0
        assert not (main.parent / "custody-parent" / "custody").exists()


def run_original(
    binding: LaunchBinding, backing: Path, main: Path, copies: Path, case: WitnessCase
) -> None:
    with start_bound_child(case, module=MODULE) as owned:
        child = owned.process
        assert child.stdin is not None
        assert child.stdout is not None
        owned.startup.write(binding.model_dump_json().encode("ascii"))
        owned.startup.close()
        journal = main.parent / "custody-parent" / "custody" / "authority.sqlite3"
        expected = ((b"KJT1", journal), (b"KMT1", backing))
        for marker, original in (
            expected[:1] if case is WitnessCase.CANCELLED else expected
        ):
            assert select.select([child.stdout], [], [], WITNESS_TIMEOUT)[0]
            assert child.stdout.readline(16) == marker + b"\n"
            command(*unprivileged(OTHER_UID, "refuse_access", f"/proc/{child.pid}/fd"))
            copy_original(original, copies / marker.decode(), marker)
            child.stdin.write(b"1")
            child.stdin.flush()
        if (
            case
            in (
                WitnessCase.MIGRATION,
                WitnessCase.MIGRATION_CANCELLED,
                WitnessCase.MIGRATION_JOURNAL_UNKNOWN,
            )
            or case in FRONTIER_CASES
        ):
            if case is WitnessCase.MIGRATION_CANCELLED:
                expect_schema_barrier(child, b"MIGRATING")
            expect_schema_barrier(child, b"CHECKPOINT", journal, "schema_running")
            expect_schema_barrier(child, b"MAIN_RETIRED", journal, "schema_running")
            expect_schema_barrier(child, b"JOURNAL_PENDING", journal, "schema_running")
            expect_schema_barrier(
                child, b"JOURNAL_COMMITTED", journal, "schema_complete"
            )
            terminal = (
                b"JOURNAL_UNSETTLED"
                if case is WitnessCase.MIGRATION_JOURNAL_UNKNOWN
                else b"JOURNAL_RETIRED"
            )
            expect_schema_barrier(child, terminal, journal, "schema_complete")
            if case is WitnessCase.MIGRATION_JOURNAL_UNKNOWN:
                expect_schema_barrier(
                    child, b"RETAINED_AT_EXIT", journal, "schema_complete"
                )
        elif case is WitnessCase.MIGRATION_JOURNAL_WITHDRAWN:
            expect_schema_barrier(child, b"CHECKPOINT", journal, "schema_running")
            expect_schema_barrier(child, b"MAIN_RETIRED", journal, "schema_running")
            expect_schema_barrier(
                child,
                b"JOURNAL_PENDING",
                journal,
                "schema_running",
                observe=owned.scope.close,
            )
        elif case in (
            WitnessCase.MIGRATION_UNSETTLED,
            WitnessCase.MIGRATION_UNMAP_UNKNOWN,
        ):
            wal = main.with_name("main.db-wal")
            displaced = main.with_name("held-wal")
            expect_schema_barrier(
                child,
                b"CHECKPOINT",
                journal,
                "schema_running",
                observe=(lambda: wal.rename(displaced))
                if case is WitnessCase.MIGRATION_UNSETTLED
                else None,
            )
            expect_schema_barrier(child, b"UNSETTLED", journal, "schema_running")
            expect_schema_barrier(child, b"RETAINED_AT_EXIT", journal, "schema_running")
            if case is WitnessCase.MIGRATION_UNSETTLED:
                assert displaced.is_file()
                assert not wal.exists()
            else:
                assert wal.is_file()
                assert main.with_name("main.db-shm").is_file()
        elif case is WitnessCase.MIGRATION_PARTIAL_SHM:
            expect_schema_barrier(child, b"SHM_ACQUIRED", journal, "schema_running")
        elif case is WitnessCase.MIGRATION_ACQUIRE_FAILED:
            expect_schema_barrier(
                child, b"ACQUIRE_INTERRUPTED", journal, "schema_running"
            )
        if case in FRONTIER_CASES:
            verify_first_frontier(child, backing, journal, case)
            if case in PARTICIPANT_CASES:
                verify_participant(child, backing, journal, case, owned.scope.close)
                if case is WitnessCase.PARTICIPANT:
                    for marker in PRIVATE_CASES:
                        test_installed_ordinary_open_refuses_real_marker_only_copies(
                            copies, marker.decode("ascii")
                        )
            return
        result, _ = child.communicate(timeout=WITNESS_TIMEOUT)
        assert child.returncode == 0
        if case in MIGRATION_CASES:
            assert not Path(f"/proc/{child.pid}").exists()
            phase = (
                "schema_running"
                if case
                in (
                    WitnessCase.MIGRATION_BLOCKED,
                    WitnessCase.MIGRATION_UNSETTLED,
                    WitnessCase.MIGRATION_PRE_CANCEL,
                    WitnessCase.MIGRATION_PARTIAL_SHM,
                    WitnessCase.MIGRATION_UNMAP_UNKNOWN,
                    WitnessCase.MIGRATION_ACQUIRE_FAILED,
                    WitnessCase.MIGRATION_JOURNAL_WITHDRAWN,
                )
                else "schema_complete"
            )
            assert read_schema_phase(journal) == phase
            assert (
                result
                == {
                    WitnessCase.MIGRATION: b"SETTLED sequence=1\n",
                    WitnessCase.MIGRATION_CANCELLED: b"CANCELLED original_closed=1\n",
                    WitnessCase.MIGRATION_PRE_CANCEL: b"CANCELLED original_closed=1\n",
                    WitnessCase.MIGRATION_BLOCKED: (
                        b"MIGRATION_REFUSED original_closed=1\n"
                    ),
                    WitnessCase.MIGRATION_UNSETTLED: b"MIGRATION_UNSETTLED\n",
                    WitnessCase.MIGRATION_UNMAP_UNKNOWN: b"MIGRATION_UNSETTLED\n",
                    WitnessCase.MIGRATION_JOURNAL_UNKNOWN: b"MIGRATION_UNSETTLED\n",
                    WitnessCase.MIGRATION_PARTIAL_SHM: (
                        b"MIGRATION_REFUSED original_closed=1\n"
                    ),
                    WitnessCase.MIGRATION_ACQUIRE_FAILED: (
                        b"MIGRATION_REFUSED original_closed=1\n"
                    ),
                    WitnessCase.MIGRATION_JOURNAL_WITHDRAWN: (
                        b"MIGRATION_REFUSED original_closed=1\n"
                    ),
                }[case]
            )
            if case is WitnessCase.MIGRATION:
                export_migrated_copies(backing, journal, copies)
            fixture_message(
                f"SCHEMA_RESULT case={case.value} phase={phase} child_reaped=1"
            )
            return
        if case is WitnessCase.CANCELLED:
            assert result == b"CANCELLED original_closed=1\n"
            copy_original(backing, copies / "KMT1", b"KMT1")
            fixture_message(result.decode().strip())
            return
        assert result.startswith(b"SETTLED sequence=")
        assert len(result) < BINDING_LIMIT
        assert not Path(f"/proc/{child.pid}").exists()
        sequence = int(result.split(b"=", 1)[1])
        with closing(
            sqlite3.connect(f"{journal.as_uri()}?immutable=1", uri=True)
        ) as db:
            assert db.execute(
                "SELECT phase, alembic_revision, migration_connection_sequence, "
                "qualification_digest FROM provisioning"
            ).fetchone() == (
                "schema_running",
                ISOLATED_FRONTIER_REVISION,
                sequence,
                None,
            )
            assert db.execute(
                "SELECT format_version, qualification_digest, mode, "
                "confirmed_generation, confirmed_commit, confirmed_token FROM authority"
            ).fetchone() == (1073741826, None, "provisioning", 0, 0, bytes(16))
        fixture_message(result.decode().strip())
    for marker in PRIVATE_CASES:
        image = (copies / marker.decode()).read_bytes()
        assert len(image) == NATIVE_PAGE
        packed = base64.b64encode(zlib.compress(image)).decode("ascii")
        fixture_message(f"MARKER_COPY {marker.decode()} {packed}")


def read_pending(journal: Path, phase: str) -> tuple[object, ...]:
    with closing(sqlite3.connect(f"{journal.as_uri()}?immutable=1", uri=True)) as db:
        assert db.execute(
            "SELECT mode, allocated_issuer, allocated_commit, confirmed_generation, "
            "confirmed_commit, confirmed_token, recovery_priority_incarnation "
            "FROM authority"
        ).fetchone() == ("provisioning", 2, 1, 0, 0, bytes(16), None)
        assert db.execute(
            "SELECT phase, recovery_incarnation, migration_connection_sequence "
            "FROM provisioning"
        ).fetchall() == [("frontier_running", 1, 1)]
        assert db.execute("SELECT count(*) FROM participant").fetchone() == (0,)
        (pending,) = db.execute(
            "SELECT metadata_id, journal_id, generation, commit_sequence, token, "
            "previous_generation, previous_commit, previous_token, issuer_kind, "
            "issuer_sequence, connection_sequence, "
            "transaction_sequence, settings_digest, phase FROM pending_commit"
        ).fetchall()
    assert pending[2:4] == (1, 1)
    assert type(pending[4]) is bytes
    assert len(pending[4]) == 16
    assert pending[4] != bytes(16)
    assert pending[5:10] == (0, 0, bytes(16), "provisioning", 2)
    assert pending[10:12] == (2, 3)
    assert type(pending[12]) is bytes
    assert len(pending[12]) == 32
    assert pending[13] == phase
    return tuple(pending[:13])


def read_first_metadata(backing: Path) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(f"{backing.as_uri()}?immutable=1", uri=True)) as db:
        return [
            tuple(row)
            for row in db.execute(
                "SELECT format_version, metadata_id, journal_id, generation, "
                "commit_sequence, token, previous_generation, previous_commit, "
                "previous_token FROM custody_frontier"
            )
        ]


def verify_first_phase(
    child: subprocess.Popen[bytes], journal: Path, cut: bytes, check: Callable[[], None]
) -> None:
    opening = cut in (
        b"OPEN_WRITTEN",
        b"OPEN_SYNC",
        b"OPEN_READBACK",
        b"FIRST_OPEN",
        b"FIRST_RETAINED",
        b"RETAINED_AT_EXIT",
    )
    recovery = journal.parent / "recovery.lock"

    def observe() -> None:
        assert (
            recovery.read_bytes()
            == (CustodyLatch.OPEN if opening else CustodyLatch.ARMED).value
        )
        for name in (
            "recovery.lock",
            "lifetime.lock",
            "commit.lock",
            "journal-order.lock",
        ):
            available = name == "journal-order.lock" or (
                (opening or cut == b"FIRST_CLOSED") and name == "commit.lock"
            )
            mode = fcntl.LOCK_SH if name == "lifetime.lock" else fcntl.LOCK_EX
            with (journal.parent / name).open("rb") as lock:
                try:
                    fcntl.flock(lock, mode | fcntl.LOCK_NB)
                except BlockingIOError:
                    assert not available
                else:
                    assert available
        check()

    expect_schema_barrier(child, cut, observe=observe)


def verify_first_frontier(
    child: subprocess.Popen[bytes], backing: Path, journal: Path, case: WitnessCase
) -> None:
    prepared: tuple[object, ...] | None = None

    def require_prepared() -> None:
        nonlocal prepared
        prepared = read_pending(journal, "prepared")
        assert read_first_metadata(backing) == []

    def require_dispatched() -> None:
        assert read_pending(journal, "dispatching") == prepared

    def require_retired() -> None:
        assert prepared is not None
        if case is WitnessCase.FRONTIER_ABORT:
            assert read_pending(journal, "prepared") == prepared
            assert read_first_metadata(backing) == []
        else:
            require_dispatched()
            assert read_first_metadata(backing) == [(1073741825, *prepared[:8])]

    def require_active() -> None:
        assert prepared is not None
        with closing(
            sqlite3.connect(f"{journal.as_uri()}?immutable=1", uri=True)
        ) as db:
            assert db.execute(
                "SELECT metadata_id, journal_id, confirmed_generation, "
                "confirmed_commit, "
                "confirmed_token, mode, allocated_issuer, allocated_commit, "
                "recovery_priority_incarnation FROM authority"
            ).fetchall() == [(*prepared[:5], "active", 2, 1, None)]
            assert db.execute("SELECT count(*) FROM provisioning").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM pending_commit").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM participant").fetchone() == (0,)
        assert read_first_metadata(backing) == [(1073741825, *prepared[:8])]

    verify_first_phase(child, journal, b"FIRST_PREPARED", require_prepared)
    if case is not WitnessCase.FRONTIER_ABORT:
        verify_first_phase(child, journal, b"FIRST_COMMITTED", require_dispatched)
    verify_first_phase(child, journal, b"FIRST_RETIRED", require_retired)

    def require_recorded() -> None:
        terminal = "aborted" if case is WitnessCase.FRONTIER_ABORT else "committed"
        assert read_pending(journal, terminal) == prepared

    verify_first_phase(child, journal, b"FIRST_RECORDED", require_recorded)
    if case is not WitnessCase.FRONTIER_ABORT:
        verify_first_phase(child, journal, b"FIRST_ACTIVE", require_active)
        if case is WitnessCase.FRONTIER_CANCELLED:
            verify_first_phase(
                child, journal, b"FIRST_CANCEL_DELIVERED", require_active
            )
        verify_first_phase(child, journal, b"FIRST_CLOSED", require_active)
        verify_first_phase(child, journal, b"OPEN_WRITTEN", require_active)
        verify_first_phase(child, journal, b"OPEN_SYNC", require_active)
        if case is not WitnessCase.FRONTIER_SYNC_UNKNOWN:
            verify_first_phase(child, journal, b"OPEN_READBACK", require_active)
        if case in FRONTIER_UNKNOWN:
            verify_first_phase(child, journal, b"FIRST_RETAINED", require_active)
            verify_first_phase(child, journal, b"RETAINED_AT_EXIT", require_active)
        else:
            verify_first_phase(child, journal, b"FIRST_OPEN", require_active)
    if case in PARTICIPANT_CASES:
        return
    result, _ = child.communicate(timeout=WITNESS_TIMEOUT)
    assert child.returncode == 0
    assert not Path(f"/proc/{child.pid}").exists()
    if case in FRONTIER_UNKNOWN:
        assert result == b"FIRST_UNSETTLED\n"
    elif case is WitnessCase.FRONTIER_ABORT:
        assert result == b"FIRST_ABORTED\n"
        with closing(
            sqlite3.connect(f"{journal.as_uri()}?immutable=1", uri=True)
        ) as db:
            assert db.execute(
                "SELECT mode, allocated_issuer, allocated_commit, "
                "confirmed_generation, "
                "confirmed_commit, confirmed_token FROM authority"
            ).fetchone() == ("provisioning", 2, 1, 0, 0, bytes(16))
            assert db.execute("SELECT phase FROM provisioning").fetchone() == (
                "frontier_running",
            )
            assert db.execute("SELECT count(*) FROM pending_commit").fetchone() == (0,)
        assert read_first_metadata(backing) == []
        assert (
            journal.parent / "recovery.lock"
        ).read_bytes() == CustodyLatch.ARMED.value
    else:
        assert result == (
            b"FIRST_CANCELLED original_closed=1\n"
            if case is WitnessCase.FRONTIER_CANCELLED
            else b"FIRST_SETTLED original_closed=1\n"
        )
        require_active()
    for name in ("recovery.lock", "lifetime.lock", "commit.lock", "journal-order.lock"):
        with (journal.parent / name).open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    fixture_message(f"FRONTIER_RESULT case={case.value} child_reaped=1")


def verify_participant(
    child: subprocess.Popen[bytes],
    backing: Path,
    journal: Path,
    case: WitnessCase,
    withdraw: Callable[[], None],
) -> None:
    def read_gates(gate: str, sequence: int) -> None:
        with closing(
            sqlite3.connect(f"{journal.as_uri()}?immutable=1", uri=True)
        ) as db:
            assert db.execute(
                "SELECT mode, allocated_issuer, confirmed_commit FROM authority"
            ).fetchone() == ("active", 4, sequence)
            assert db.execute("SELECT incarnation, gate FROM recovery").fetchall() == [
                (3, gate)
            ]
            assert db.execute(
                "SELECT slot, issuer_sequence, gate, closure_revision FROM participant"
            ).fetchall() == [(0, 4, gate, sequence if gate == "closed" else None)]
            assert db.execute("SELECT count(*) FROM provisioning").fetchone() == (0,)

    def verify_projection(state: str, sequence: int) -> None:
        with closing(
            sqlite3.connect(f"{backing.as_uri()}?immutable=1", uri=True)
        ) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
                ISOLATED_PARTICIPANT_REVISION,
            )
            issuer, *values = db.execute(
                "SELECT issuer_id, format_version, issuer_sequence, state, "
                "closure_revision, allocated_receiver, allocated_invocation, "
                "receiver_sequence, receiver_state FROM content_issuer"
            ).fetchone()
            assert isinstance(issuer, str)
            assert is_identifier(issuer)
            assert values == [
                1,
                4,
                state,
                sequence if state == "closed" else None,
                0,
                0,
                None,
                None,
            ]
            frontier = db.execute(
                "SELECT commit_sequence FROM custody_frontier"
            ).fetchone()
            assert frontier == (sequence,)

    expect_schema_barrier(child, b"BEFORE_REGISTRATION")
    expect_schema_barrier(
        child, b"REGISTRAR_COMMITTED", observe=lambda: read_gates("open", 1)
    )
    if case is WitnessCase.PARTICIPANT_WITHDRAWN:
        expect_schema_barrier(child, b"REGISTRAR_RETIRED", observe=withdraw)
        expect_schema_barrier(
            child, b"PARTICIPANT_RETAINED", observe=lambda: read_gates("open", 1)
        )
    else:
        for cut in (
            b"REGISTRAR_RETIRED",
            b"FRONTIER_LIVE",
            b"FRONTIER_READ",
            b"ENROLLMENT_COMMITTED",
            b"PROJECTION_LIVE",
        ):
            expect_schema_barrier(child, cut)
        expect_schema_barrier(
            child, b"PROJECTION_READ", observe=lambda: verify_projection("open", 2)
        )
        expect_schema_barrier(
            child, b"PARTICIPANT_CLOSING", observe=lambda: read_gates("closing", 2)
        )
        expect_schema_barrier(child, b"CLOSURE_COMMITTED")
        expect_schema_barrier(
            child, b"PARTICIPANT_CLOSED", observe=lambda: read_gates("closed", 3)
        )
        verify_projection("closed", 3)
    result, _ = child.communicate(timeout=WITNESS_TIMEOUT)
    assert result == (
        b"PARTICIPANT_UNAVAILABLE\n"
        if case is WitnessCase.PARTICIPANT_WITHDRAWN
        else b"FIRST_SETTLED original_closed=1\n"
    )
    assert child.returncode == 0
    assert not Path(f"/proc/{child.pid}").exists()
    for name in ("recovery.lock", "lifetime.lock", "commit.lock", "journal-order.lock"):
        with (journal.parent / name).open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    fixture_message(f"PARTICIPANT_RESULT case={case.value} child_reaped=1")


def read_schema_phase(journal: Path) -> str:
    with closing(sqlite3.connect(f"{journal.as_uri()}?immutable=1", uri=True)) as db:
        phase: object
        phase, digest, sequence = db.execute(
            "SELECT phase, qualification_digest, migration_connection_sequence "
            "FROM provisioning"
        ).fetchone()
        assert phase in ("schema_running", "schema_complete")
        assert digest is None
        assert sequence == 1
        assert isinstance(phase, str)
        assert db.execute(
            "SELECT mode, qualification_digest, confirmed_generation, confirmed_commit "
            "FROM authority"
        ).fetchone() == ("provisioning", None, 0, 0)
    return phase


def expect_schema_barrier(
    child: subprocess.Popen[bytes],
    request: bytes,
    journal: Path | None = None,
    phase: str = "",
    *,
    observe: Callable[[], object] | None = None,
) -> None:
    assert child.stdout is not None
    assert child.stdin is not None
    assert select.select([child.stdout], [], [], WITNESS_TIMEOUT)[0]
    assert child.stdout.readline(32) == request + b"\n"
    if journal is not None:
        assert read_schema_phase(journal) == phase
        assert (journal.parent / "recovery.lock").read_bytes() == b"\x5a"
        for name in (
            "recovery.lock",
            "lifetime.lock",
            "commit.lock",
            "journal-order.lock",
        ):
            with (journal.parent / name).open("rb") as lock:
                available = name == "journal-order.lock" and request not in (
                    b"JOURNAL_PENDING",
                    b"JOURNAL_COMMITTED",
                )
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    assert not available
                else:
                    assert available
    if observe is not None:
        observe()
    child.stdin.write(b"1")
    child.stdin.flush()


def export_migrated_copies(main: Path, journal: Path, copies: Path) -> None:
    for source, marker in ((main, "KMT1"), (journal, "KJT1")):
        with source.open("rb") as copied:
            image = copied.read(MIGRATED_COPY_LIMIT + 1)
        assert NATIVE_PAGE < len(image) <= MIGRATED_COPY_LIMIT
        assert image[68:72] == marker.encode()
        target = copies / f"migrated_{marker}"
        target.write_bytes(image)
        os.chown(target, API_UID, API_UID)
        fixture_message(
            f"SCHEMA_COPY {marker} bytes={len(image)} "
            f"sha256={hashlib.sha256(image).hexdigest()}"
        )
        if marker == "KMT1":
            with closing(
                sqlite3.connect(f"{target.as_uri()}?immutable=1", uri=True)
            ) as db:
                assert db.execute(
                    "SELECT version_num FROM alembic_version"
                ).fetchone() == (ISOLATED_FRONTIER_REVISION,)
                assert db.execute(
                    "SELECT count(*) FROM custody_frontier"
                ).fetchone() == (0,)
                assert (
                    db.execute(
                        "SELECT name FROM sqlite_schema WHERE type = 'table' AND "
                        "name IN ('run_event_position', 'run_event_position_state', "
                        "'run_event_position_transition')"
                    ).fetchall()
                    == []
                )
                assert db.execute(
                    "SELECT sql FROM sqlite_schema WHERE "
                    "name IN ('ix_event_run_page_bounded', "
                    "'attempt_first_claim_basis') "
                    "ORDER BY name"
                ).fetchall() == [(FIRST_CLAIM_DDL,), (SQLITE_EVENT_DDL,)]
        assert target.read_bytes() == image
        packed = base64.b64encode(zlib.compress(image)).decode("ascii")
        assert len(packed) <= MIGRATED_WIRE_LIMIT
        for offset in range(0, len(packed), 512):
            sys.stderr.write(
                f"SCHEMA_WIRE {marker} {offset} {packed[offset : offset + 512]}\n"
            )
        sys.stderr.flush()


def test_installed_ordinary_open_refuses_migrated_private_main_copies(
    directory: Path, marker: str
) -> None:
    installed_copy_refusal(directory, marker, f"migrated_{marker}")


def test_installed_ordinary_open_refuses_real_marker_only_copies(
    directory: Path,
    marker: str,
) -> None:
    installed_copy_refusal(directory, marker, marker)


def installed_copy_refusal(
    directory: Path,
    marker: str,
    source: str,
) -> None:
    from tests.api.test_packaging import assert_installed_marker_refusal

    assert marker.encode("ascii") in PRIVATE_CASES
    target = directory / source
    scratch = directory / (source + "-ordinary")
    scratch.mkdir(mode=0o700)
    copy = scratch / "marker.sqlite"
    image = target.read_bytes()
    copy.write_bytes(image)
    with closing(Connection()) as checkout:
        try:
            checkout.open(copy, False, 0, lambda _fd, _empty: False)
        except sqlite3.DatabaseError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_NOTADB:
                raise
            assert checkout.acquired_main()
            assert checkout.settled()
        else:
            raise AssertionError("the installed driver accepted a marker copy")
    assert copy.read_bytes() == image
    assert_installed_marker_refusal(Path(sys.executable), scratch, copy, image)
    fixture_message(f"ORDINARY_REFUSED {marker} api=1 upgrade=1 provider=1")


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    for marker in PRIVATE_CASES:
        test_installed_ordinary_open_refuses_real_marker_only_copies(
            directory, marker.decode()
        )
