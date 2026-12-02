from __future__ import annotations

import asyncio
import os
import select
import sqlite3
import sys
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from time import monotonic

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint
from sqlalchemy.exc import DBAPIError

from kora.db.custody_models import CustodyUnavailable
from kora.db.custody_native import DIRECTORY_FLAGS, CustodyLatch, file_anchor
from kora.db.custody_schema import (
    ISOLATED_FRONTIER_REVISION,
    ISOLATED_PARTICIPANT_REVISION,
)
from kora.db.migrations.environment import MIGRATIONS_DIRECTORY
from kora.standalone.custody import (
    isolated_marker_checkpoints,
    isolated_marker_owner_retained,
)
from scripts.ci.isolated_sqlite_binding import (
    NAMESPACE_GATE,
    PRIVATE_MIGRATIONS,
    process_start,
    verify_writable,
)
from scripts.ci.isolated_sqlite_migrations.isolated_sqlite_frontier_v1 import (
    __file__ as PRIVATE_REVISION_PATH,
)
from scripts.ci.isolated_sqlite_migrations.isolated_sqlite_frontier_v1 import (
    frontier_elements,
)
from tests.api.guarded_sqlite_prebind_child import (
    API_UID,
    OTHER_UID,
    WITNESS_TIMEOUT,
    LaunchBinding,
    WitnessCase,
    WitnessScopeClosed,
    boot_identity,
    command,
    consume_binding,
    fixture_message,
    held_main_descriptors,
    identity,
    mount_namespace,
    native_identity,
    open_launch_anchor,
    owned_mounts,
    protected_directories,
    run_launcher,
    run_owned_guest,
    start_bound_child,
    unprivileged,
)
from tests.api.isolated_sqlite_marker_witness import (
    FRONTIER_CASES,
    FRONTIER_UNKNOWN,
    MIGRATION_CASES,
    MODULE,
    PARTICIPANT_CASES,
    STARTUP_CASES,
    ObservedSchemaMain,
    assert_mountpoint_pinned,
    barrier,
    check_refusal,
    checkpoint,
    observe_participant,
    observe_schema,
    run_original,
    schema_canceller,
    test_installed_ordinary_open_refuses_migrated_private_main_copies,
)
from tests.api.isolated_sqlite_startup_witness import (
    journal_state,
    require_participant_closed,
    require_settled_at,
    verify_native_startup,
    witness_owned_startup,
)

UNSETTLED_LAUNCH: list[ExitStack] = []


def isolated_head(revision: str = ISOLATED_FRONTIER_REVISION) -> str:
    private = PRIVATE_MIGRATIONS
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIRECTORY))
    config.set_main_option("path_separator", "newline")
    config.set_main_option(
        "version_locations", f"{MIGRATIONS_DIRECTORY / 'versions'}\n{private}"
    )
    graph = ScriptDirectory.from_config(config)
    if graph.get_current_head() != ISOLATED_PARTICIPANT_REVISION or revision not in (
        ISOLATED_FRONTIER_REVISION,
        ISOLATED_PARTICIPANT_REVISION,
    ):
        raise CustodyUnavailable
    participant = graph.get_revision(ISOLATED_PARTICIPANT_REVISION)
    if (
        participant.down_revision != ISOLATED_FRONTIER_REVISION
        or Path(participant.path) != private / f"{ISOLATED_PARTICIPANT_REVISION}.py"
    ):
        raise CustodyUnavailable
    script = graph.get_revision(ISOLATED_FRONTIER_REVISION)
    if script.down_revision != "run_event_metadata_0034" or Path(script.path) != Path(
        PRIVATE_REVISION_PATH
    ):
        raise CustodyUnavailable
    versions = [
        str(element.sqltext)
        for element in frontier_elements()
        if isinstance(element, CheckConstraint)
        and element.name == "ck_custody_frontier_singleton_version"
    ]
    if versions != ["singleton = 1 AND format_version = 1073741825"]:
        raise CustodyUnavailable
    return revision


async def run_marker_child(binding: int, lifetime: int, case: WitnessCase) -> None:
    with ExitStack() as owned:
        launch = owned.enter_context(consume_binding(binding, lifetime, case))
        parent = os.open(launch.main.parent, DIRECTORY_FLAGS)
        owned.callback(os.close, parent)

        def require_live() -> None:
            verify_writable(launch, parent)

        require_live()
        assert_mountpoint_pinned(launch.main)
        info = launch.main.lstat()
        assert info.st_size == 0
        journal = (
            launch.main.parent / "custody-parent" / "custody" / "authority.sqlite3"
        )
        sidecar = launch.main.with_name("main.db-shm")

        def metadata_checkpoint() -> None:
            checkpoint(launch.main, b"KMT1")
            if case is WitnessCase.MIGRATION_BLOCKED:
                sidecar.write_bytes(b"owned existing sidecar")
            if case is WitnessCase.MIGRATION_PRE_CANCEL:
                caller = asyncio.current_task()
                assert caller is not None
                caller.cancel()

        original = ObservedSchemaMain(
            launch.main,
            file_anchor(info, launch.main),
            parent,
            require_live,
            ObservedSchemaMain.canceller(case),
            schema_canceller() if case is WitnessCase.MIGRATION_CANCELLED else None,
            case,
        )

        if case in STARTUP_CASES:
            try:
                await witness_owned_startup(original, journal, case)
            finally:
                if isolated_marker_owner_retained():
                    UNSETTLED_LAUNCH.append(owned.pop_all())
            return

        async def refuse_repeat() -> None:
            with pytest.raises(CustodyUnavailable):
                await isolated_marker_checkpoints(
                    original, isolated_head(), lambda: None, lambda: None
                )

        schema = None
        revision = ISOLATED_FRONTIER_REVISION
        if case in MIGRATION_CASES or case in FRONTIER_CASES:
            schema = observe_schema(original, journal, case, refuse_repeat)
        if case in PARTICIPANT_CASES and schema is not None:
            revision = ISOLATED_PARTICIPANT_REVISION
            schema = replace(schema, participant=observe_participant(original, journal))

        refused = False
        try:
            sequence = await isolated_marker_checkpoints(
                original,
                isolated_head(revision),
                lambda: checkpoint(journal, b"KJT1"),
                metadata_checkpoint,
                schema=schema,
            )
        except asyncio.CancelledError:
            if case not in (
                WitnessCase.CANCELLED,
                WitnessCase.MIGRATION_CANCELLED,
                WitnessCase.MIGRATION_PRE_CANCEL,
                WitnessCase.FRONTIER_CANCELLED,
            ):
                raise
            sequence = None
        except (sqlite3.OperationalError, DBAPIError) as error:
            native = error.orig if isinstance(error, DBAPIError) else error
            code: object = getattr(native, "sqlite_errorcode", None)
            if case is not WitnessCase.MIGRATION_PARTIAL_SHM and (
                (case, code)
                not in (
                    (WitnessCase.MIGRATION_BLOCKED, sqlite3.SQLITE_CANTOPEN),
                    (WitnessCase.MIGRATION_ACQUIRE_FAILED, sqlite3.SQLITE_INTERRUPT),
                )
            ):
                raise
            if case is WitnessCase.MIGRATION_BLOCKED:
                assert sidecar.read_bytes() == b"owned existing sidecar"
            else:
                assert not sidecar.exists()
            assert not launch.main.with_name("main.db-wal").exists()
            refused = True
            sequence = None
        except CustodyUnavailable:
            if case is WitnessCase.PARTICIPANT_WITHDRAWN:
                assert isolated_marker_owner_retained()
                assert original.active_modes == []
                assert len(original.active_attempts) == 1
                assert not original.active_attempts[0].acquired_main()
                assert not held_main_descriptors(launch.binding.main)
                assert not held_main_descriptors(native_identity(journal))
                for name in ("recovery.lock", "lifetime.lock", "commit.lock"):
                    assert (
                        len(
                            held_main_descriptors(
                                native_identity(journal.parent / name)
                            )
                        )
                        == 2
                    )
                await refuse_repeat()
                barrier(b"PARTICIPANT_RETAINED")
                sys.stdout.write("PARTICIPANT_UNAVAILABLE\n")
                return
            if case is WitnessCase.FRONTIER_ABORT:
                assert not isolated_marker_owner_retained()
                assert not held_main_descriptors(launch.binding.main)
                assert not held_main_descriptors(native_identity(journal))
                sys.stdout.write("FIRST_ABORTED\n")
                return
            if case in FRONTIER_UNKNOWN:
                assert isolated_marker_owner_retained()
                assert not held_main_descriptors(launch.binding.main)
                assert not held_main_descriptors(native_identity(journal))
                await refuse_repeat()
                barrier(b"FIRST_RETAINED")
                return
            if case is WitnessCase.MIGRATION_JOURNAL_WITHDRAWN:
                assert not sidecar.exists()
                assert not launch.main.with_name("main.db-wal").exists()
                assert not held_main_descriptors(launch.binding.main)
                assert not held_main_descriptors(native_identity(journal))
                assert not isolated_marker_owner_retained()
                sys.stdout.write("MIGRATION_REFUSED original_closed=1\n")
                return
            if case not in (
                WitnessCase.MIGRATION_UNSETTLED,
                WitnessCase.MIGRATION_UNMAP_UNKNOWN,
                WitnessCase.MIGRATION_JOURNAL_UNKNOWN,
            ):
                raise
            assert isolated_marker_owner_retained()
            assert not held_main_descriptors(launch.binding.main)
            wal_name = (
                "held-wal" if case is WitnessCase.MIGRATION_UNSETTLED else "main.db-wal"
            )
            wal = launch.main.with_name(wal_name)
            if case is WitnessCase.MIGRATION_JOURNAL_UNKNOWN:
                assert not wal.exists()
                assert not sidecar.exists()
            else:
                assert not held_main_descriptors(native_identity(wal))
            assert not held_main_descriptors(native_identity(journal))
            barrier(
                b"JOURNAL_UNSETTLED"
                if case is WitnessCase.MIGRATION_JOURNAL_UNKNOWN
                else b"UNSETTLED"
            )
            return
        finally:
            if isolated_marker_owner_retained():
                UNSETTLED_LAUNCH.append(owned.pop_all())
        assert not held_main_descriptors(native_identity(journal))
        assert not held_main_descriptors(launch.binding.main)
        assert not isolated_marker_owner_retained()
        latch = CustodyLatch.OPEN if case in FRONTIER_CASES else CustodyLatch.ARMED
        assert (journal.parent / "recovery.lock").read_bytes() == latch.value
        if case in FRONTIER_CASES:
            assert (sequence is None) == (case is WitnessCase.FRONTIER_CANCELLED)
            sys.stdout.write(
                "FIRST_CANCELLED original_closed=1\n"
                if sequence is None
                else "FIRST_SETTLED original_closed=1\n"
            )
            return
        result = (
            f"SETTLED sequence={sequence}"
            if sequence
            else "MIGRATION_REFUSED original_closed=1"
            if refused
            else "CANCELLED original_closed=1"
        )
        sys.stdout.write(result + "\n")
        sys.stdout.flush()


def test_isolated_sqlite_marks_each_original_main_before_schema(
    domain: Path,
    device: str,
    case: WitnessCase,
) -> None:
    backing = domain / "backing" / "main.db"
    main = domain / "service" / "api" / "main.db"
    for path in (domain, main.parent.parent):
        path.mkdir(mode=0o750, exist_ok=True)
        os.chown(path, 0, API_UID)
        path.chmod(0o750)
    backing.parent.mkdir(mode=0o700)
    main.parent.mkdir(mode=0o700)
    backing.touch(mode=0o600, exist_ok=False)
    main.touch(mode=0o600, exist_ok=False)
    underlay_main = native_identity(main)
    with ExitStack() as held:
        underlay = open_launch_anchor(main)
        held.callback(os.close, underlay)
        for path in (
            main.parent,
            main.parent / "provider",
            main.parent / "custody-parent",
        ):
            path.mkdir(mode=0o700, exist_ok=True)
            os.chown(path, API_UID, API_UID)
        os.chown(backing, API_UID, API_UID)
        command("/usr/bin/mount", "--bind", str(backing), str(main))
        held.callback(command, "/usr/bin/umount", str(main))
        anchors = [
            open_launch_anchor(path)
            for path in (*protected_directories(domain), backing)
        ]
        for fd in anchors:
            held.callback(os.close, fd)
        facts = tuple(identity(os.fstat(fd)) for fd in anchors)
        assert identity(os.fstat(underlay)) != facts[-1]
        binding = LaunchBinding(
            launcher=os.getpid(),
            launcher_start=process_start(os.getpid()),
            boot=boot_identity(),
            namespace=mount_namespace(),
            mounts=owned_mounts(domain, main),
            directory=str(domain),
            ancestors=facts[:-1],
            main=facts[-1],
        )
        command(
            *unprivileged(
                OTHER_UID,
                "refuse_access",
                str(main.parent),
                str(main),
                str(backing),
                device,
                f"/proc/{os.getpid()}/fd/{underlay}",
            )
        )
        copies = domain.parent / "copies"
        copies.mkdir(mode=0o700)
        os.chown(copies, API_UID, API_UID)
        if case is WitnessCase.SCHEMA:
            for failure in (
                WitnessCase.ABSENT,
                WitnessCase.FOREIGN,
                WitnessCase.INEXACT,
            ):
                check_refusal(binding, failure, main)
            check_refusal(binding, WitnessCase.INEXACT, main, withdrawn=True)
        if case in STARTUP_CASES:
            verify_native_startup(binding, backing, main, copies, case)
        elif case is WitnessCase.PRIVATE_HTTP:
            test_isolated_sqlite_serves_authenticated_openapi_and_retires_original_owner(
                binding, backing, main
            )
        else:
            run_original(binding, backing, main, copies, case)
        assert tuple(identity(os.fstat(fd)) for fd in anchors) == facts
        assert owned_mounts(domain, main) == binding.mounts
    assert native_identity(main) == underlay_main
    assert main.stat().st_size == 0
    fixture_message("MARKER_RELEASE pin_released=1 original_child_reaped=1")


def test_isolated_sqlite_serves_authenticated_openapi_and_retires_original_owner(
    binding: LaunchBinding, backing: Path, main: Path
) -> None:
    source = Path(__file__).resolve().parents[2]
    assert Path(os.environ["PYTHONPATH"]) == source
    for path in (
        source,
        source / "scripts",
        source / "scripts" / "ci",
        PRIVATE_MIGRATIONS,
    ):
        info = path.stat()
        assert info.st_uid == 0
        assert not info.st_mode & 0o022
    journal = main.parent / "custody-parent" / "custody" / "authority.sqlite3"
    deadline = monotonic() + WITNESS_TIMEOUT * 2
    before = None
    with start_bound_child(
        WitnessCase.PRIVATE_HTTP,
        module="scripts.ci.isolated_sqlite_http",
    ) as owned:
        child = owned.process
        assert child.stdin is not None
        assert child.stdout is not None
        owned.startup.write(binding.model_dump_json().encode("ascii"))
        owned.startup.close()
        for phase in (
            b"BEFORE_REGISTRATION",
            b"REGISTRAR_COMMITTED",
            b"REGISTRAR_RETIRED",
            b"FRONTIER_LIVE",
            b"FRONTIER_READ",
            b"ENROLLMENT_COMMITTED",
            b"PROJECTION_LIVE",
            b"PROJECTION_READ",
            b"MARKER_READ_RETIRED",
            b"STARTUP_COMMIT_RETIRED",
            b"BOOTSTRAP_SETTLED",
            b"STARTUP_COMMIT_RETIRED",
            b"PRICE_SETTLED",
            b"BOUND",
            b"AUTH_LOOKUP_RETIRED",
            b"AUTH_LOOKUP_RETIRED",
            b"READS_SETTLED",
            b"PARTICIPANT_CLOSING",
            b"CLOSURE_COMMITTED",
            b"PARTICIPANT_CLOSED",
            b"settled",
        ):
            remaining = deadline - monotonic()
            assert remaining > 0
            assert select.select([child.stdout], [], [], remaining)[0]
            assert child.stdout.readline(64) == b"ISOLATED_HTTP " + phase + b"\n"
            if phase in (b"BOUND", b"READS_SETTLED"):
                require_settled_at(backing, journal, 4)
                observed = journal_state(journal)
                if phase == b"BOUND":
                    before = observed
                else:
                    assert before == observed
            elif phase == b"PARTICIPANT_CLOSED":
                assert child.poll() is None
                require_participant_closed(backing, journal, 5)
                assert not main.with_name("main.db-wal").exists()
                assert not main.with_name("main.db-shm").exists()
            if phase in (b"BOUND", b"READS_SETTLED", b"PARTICIPANT_CLOSED"):
                child.stdin.write(b"1")
                child.stdin.flush()

        output, _ = child.communicate(timeout=max(0.0, deadline - monotonic()))
        assert child.returncode == 0
        assert output == b""
        assert not Path(f"/proc/{child.pid}").exists()
    fixture_message(
        "PRIVATE_HTTP_RESULT bootstrap=1 price=1 authenticated=200 unknown=401 "
        "retired=2 child_reaped=1"
    )


def test_isolated_sqlite_private_migration_publishes_schema_complete_after_release(
    domain: Path, device: str
) -> None:
    test_isolated_sqlite_marks_each_original_main_before_schema(
        domain, device, WitnessCase.MIGRATION
    )


def test_isolated_sqlite_private_migration_keeps_unsettled_original_fenced(
    domain: Path, device: str, case: WitnessCase
) -> None:
    assert case in MIGRATION_CASES.difference({WitnessCase.MIGRATION})
    test_isolated_sqlite_marks_each_original_main_before_schema(domain, device, case)


def test_isolated_sqlite_installs_first_frontier_before_open(
    domain: Path, device: str
) -> None:
    test_isolated_sqlite_marks_each_original_main_before_schema(
        domain, device, WitnessCase.FRONTIER
    )


def test_isolated_sqlite_keeps_first_frontier_fenced_until_original_settles(
    domain: Path, device: str, case: WitnessCase
) -> None:
    assert case in {WitnessCase.FRONTIER_ABORT, WitnessCase.FRONTIER_HELD}
    test_isolated_sqlite_marks_each_original_main_before_schema(domain, device, case)


def test_isolated_sqlite_finishes_first_open_after_active_cut_once(
    domain: Path, device: str, case: WitnessCase
) -> None:
    assert case in FRONTIER_UNKNOWN or case is WitnessCase.FRONTIER_CANCELLED
    test_isolated_sqlite_marks_each_original_main_before_schema(domain, device, case)


def run_case(domain: Path, device: str, case: WitnessCase) -> None:
    if case in PARTICIPANT_CASES:
        test_isolated_sqlite_marks_each_original_main_before_schema(
            domain, device, case
        )
    elif case is WitnessCase.FRONTIER:
        test_isolated_sqlite_installs_first_frontier_before_open(domain, device)
    elif case in {WitnessCase.FRONTIER_ABORT, WitnessCase.FRONTIER_HELD}:
        test_isolated_sqlite_keeps_first_frontier_fenced_until_original_settles(
            domain, device, case
        )
    elif case in FRONTIER_CASES:
        test_isolated_sqlite_finishes_first_open_after_active_cut_once(
            domain, device, case
        )
    elif case is WitnessCase.MIGRATION:
        test_isolated_sqlite_private_migration_publishes_schema_complete_after_release(
            domain, device
        )
    elif case in MIGRATION_CASES:
        test_isolated_sqlite_private_migration_keeps_unsettled_original_fenced(
            domain, device, case
        )
    else:
        test_isolated_sqlite_marks_each_original_main_before_schema(
            domain, device, case
        )


if __name__ == "__main__":
    role, *words = sys.argv[1:]
    os.umask(0o077)
    if role == "child":
        initial, live, requested = words
        case = WitnessCase(requested)
        try:
            asyncio.run(run_marker_child(int(initial), int(live), case))
        except (CustodyUnavailable, WitnessScopeClosed):
            if (
                case in MIGRATION_CASES
                or case in FRONTIER_CASES
                or case
                in (
                    WitnessCase.SCHEMA,
                    WitnessCase.CANCELLED,
                )
            ):
                raise
            sys.stdout.write("REFUSED\n")
        else:
            if isolated_marker_owner_retained() and case not in (
                WitnessCase.PARTICIPANT_WITHDRAWN,
                WitnessCase.STARTUP_UNCERTAIN,
                WitnessCase.STARTUP_CHECKOUT_WITHDRAWN,
            ):
                barrier(b"RETAINED_AT_EXIT")
                sys.stdout.write(
                    "FIRST_UNSETTLED\n"
                    if case in FRONTIER_UNKNOWN
                    else "MIGRATION_UNSETTLED\n"
                )
    elif role == "launcher":
        base, namespace, selected = words
        run_launcher(
            Path(base),
            int(namespace),
            lambda domain, device: run_case(domain, device, WitnessCase(selected)),
        )
    elif role == "copies":
        directory, marker = words
        test_installed_ordinary_open_refuses_migrated_private_main_copies(
            Path(directory), marker
        )
    elif role == "guest":
        if NAMESPACE_GATE.read_text().strip() != "0":
            raise CustodyUnavailable
        run_owned_guest(MODULE, WitnessCase(words[0]).value if words else "schema")
    else:
        raise ValueError("unknown isolated marker fixture role")
