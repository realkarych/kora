import fcntl
import sqlite3
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from kora.db.bootstrap import (
    BootstrapOutcome,
    apply_bootstrap,
    digest_of,
    initialize,
    issue_bootstrap,
)
from kora.db.connection import Database, DatabaseClosedError, Lifecycle
from kora.db.custody_journal import ACTIVE_LEASES
from kora.db.custody_models import CustodyUnavailable
from kora.db.custody_schema import ISOLATED_PARTICIPANT_REVISION
from kora.db.identifiers import IdentifierGenerator
from kora.engine.admission_initialization import AdmissionInitialization
from kora.engine.locks import COMPONENT
from kora.observability import LoggingSettings, configure_process
from kora.protocols.time import SystemClock
from kora.standalone.custody import (
    IsolatedSchema,
    ParticipantCut,
    isolated_marker_checkpoints,
    isolated_marker_owner_retained,
)
from scripts.ci.isolated_sqlite_binding import (
    PRIVATE_MIGRATIONS,
    LaunchBinding,
    require,
)
from tests.api.guarded_sqlite_prebind_child import (
    OTHER_UID,
    WITNESS_TIMEOUT,
    WitnessCase,
    command,
    fixture_message,
    held_main_descriptors,
    native_identity,
    start_bound_child,
    unprivileged,
)
from tests.api.isolated_sqlite_marker_witness import (
    MODULE,
    ObservedSchemaMain,
    barrier,
    checkpoint,
    copy_original,
    expect_schema_barrier,
    installed_copy_refusal,
    mapped,
)


def startup_outcome(case: WitnessCase) -> str:
    return "NATIVE_STARTUP_SETTLED" if case is WitnessCase.NATIVE_STARTUP else case.name


def require_retired(main: ObservedSchemaMain, journal: Path, expected: str) -> None:
    terminal = main.startup_terminals[-1]
    assert terminal.transaction == expected
    assert not terminal.thread.is_alive()
    assert terminal.attempt is main.active_attempts[-1]
    assert terminal.attempt.settled()
    assert not any(held_main_descriptors(item) for item in terminal.held)
    assert not mapped(terminal.held[-1])
    assert not held_main_descriptors(native_identity(journal))
    assert not main.path.with_name("main.db-wal").exists()
    assert not main.path.with_name("main.db-shm").exists()


async def witness_owned_startup(
    main: ObservedSchemaMain, journal: Path, case: WitnessCase
) -> None:
    uncertain = case is WitnessCase.STARTUP_UNCERTAIN
    checkout_withdrawn = case is WitnessCase.STARTUP_CHECKOUT_WITHDRAWN
    clock = SystemClock()
    identifiers = IdentifierGenerator(clock.now)
    diagnostics = configure_process(
        COMPONENT, LoggingSettings(), identifiers.new(), clock.now
    )
    cuts: list[ParticipantCut] = []
    admitted_before_withdrawal: int | None = None
    observed_refusal = False

    def observe(cut: ParticipantCut) -> None:
        nonlocal admitted_before_withdrawal
        cuts.append(cut)
        if cut is ParticipantCut.BOOTSTRAP_CONSTRAINT_RETIRED:
            assert not main.active_modes[-1]
            require_retired(main, journal, "ROLLBACK")
            barrier(b"CONSTRAINT_RETIRED")
        if cut in (
            ParticipantCut.MARKER_READ_RETIRED,
            ParticipantCut.PRICE_READ_RETIRED,
            ParticipantCut.AUTH_LOOKUP_RETIRED,
        ):
            assert main.active_modes[-1]
            require_retired(main, journal, "ROLLBACK")
        if cut in (ParticipantCut.BOOTSTRAP_SETTLED, ParticipantCut.PRICE_SETTLED):
            assert not main.active_modes[-1]
            require_retired(main, journal, "COMMIT")
        if uncertain and cut is ParticipantCut.STARTUP_COMMIT_RETIRED:
            require_retired(main, journal, "COMMIT")
            admitted_before_withdrawal = len(main.active_attempts)
            barrier(b"STARTUP_RETIRED")
        if cut is ParticipantCut.CLOSED:
            assert not uncertain
            assert not checkout_withdrawn
            require_retired(main, journal, "COMMIT")
            barrier(b"NATIVE_CLOSED")

    async def start(database: Database, require_live: Callable[[], None]) -> None:
        nonlocal observed_refusal
        private = database.private_operations
        assert private is not None
        assert await private.prebind()
        if checkout_withdrawn:
            main.withdraw_startup_checkout.set()
            with pytest.raises(CustodyUnavailable):
                await initialize(database, clock.now)
            (driver,) = main.withdrawn_startup_drivers
            assert driver.native_candidate is main.active_attempts[-1]
            retained = sum(
                1
                for lease in ACTIVE_LEASES
                if isinstance(checkout := vars(lease).get("_sqlite_checkout"), tuple)
                and checkout[0] is driver
            )
            assert retained == 1
            assert ParticipantCut.STARTUP_COMMIT_RETIRED not in cuts
            admitted = len(main.active_attempts)
            with pytest.raises(DatabaseClosedError):
                await private.bootstrap_marker()
            with pytest.raises(CustodyUnavailable):
                await database.close()
            assert database.lifecycle is Lifecycle.CLOSING
            assert admitted == len(main.active_attempts)
            observed_refusal = True
            barrier(b"REENTRY_REFUSED")
            return
        if uncertain:
            with pytest.raises(CustodyUnavailable):
                await initialize(database, clock.now)
            assert admitted_before_withdrawal == len(main.active_attempts)
            with pytest.raises(DatabaseClosedError):
                await private.bootstrap_marker()
            with pytest.raises(CustodyUnavailable):
                await database.close()
            assert database.lifecycle is Lifecycle.CLOSING
            assert admitted_before_withdrawal == len(main.active_attempts)
            assert cuts[-1] is ParticipantCut.STARTUP_COMMIT_RETIRED
            assert isolated_marker_owner_retained()
            require_retired(main, journal, "COMMIT")
            observed_refusal = True
            barrier(b"REENTRY_REFUSED")
            return

        issued = issue_bootstrap(clock.now)
        with pytest.raises(CustodyUnavailable):
            await apply_bootstrap(
                database, replace(issued, mcp_digest=issued.cli_digest)
            )
        assert cuts[-2:] == [
            ParticipantCut.BOOTSTRAP_CONSTRAINT_RETIRED,
            ParticipantCut.MARKER_READ_RETIRED,
        ]
        initialized = await initialize(database, clock.now)
        assert initialized.outcome is BootstrapOutcome.INITIALIZED
        price = AdmissionInitialization(database, clock, identifiers.new)
        await price.initialize(diagnostics)
        marker = await private.bootstrap_marker()
        assert marker is not None
        assert marker.name == "example"
        assert await private.baseline_price() == price.baseline
        for credential, token_id, elevated in (
            (initialized.cli_credential, marker.cli_token_id, True),
            (initialized.mcp_credential, marker.mcp_token_id, False),
        ):
            assert credential is not None
            token = await private.token(digest_of(credential))
            require(
                token is not None
                and token.id == token_id
                and token.kind == "user"
                and token.owner == marker.owner
                and token.runtime is None
                and token.expires_at is None
                and token.approve is elevated
                and token.platform is elevated
                and token.namespaces
                == [{"namespace_id": marker.namespace_id, "transcripts": True}],
                "the settled personal authority did not match the original namespace",
            )
        assert cuts.count(ParticipantCut.BOOTSTRAP_SETTLED) == 1
        assert cuts.count(ParticipantCut.PRICE_SETTLED) == 1
        assert cuts.count(ParticipantCut.AUTH_LOOKUP_RETIRED) == 2
        require_live()
        barrier(b"NATIVE_READBACK")

    def observe_first() -> None:
        return None

    try:
        await isolated_marker_checkpoints(
            main,
            ISOLATED_PARTICIPANT_REVISION,
            lambda: checkpoint(journal, b"KJT1"),
            lambda: checkpoint(main.path, b"KMT1"),
            schema=IsolatedSchema(
                PRIVATE_MIGRATIONS,
                observe_first,
                observe_first,
                observe_first,
                observe_first,
                observe_first,
                first_frontier=lambda cut: None,
                participant=observe,
                continue_participant=start,
            ),
        )
    except CustodyUnavailable:
        if not observed_refusal:
            raise
    finally:
        diagnostics.shutdown()
    assert isolated_marker_owner_retained() is (uncertain or checkout_withdrawn)
    fixture_message(startup_outcome(case))


@contextmanager
def immutable(path: Path) -> Generator[sqlite3.Connection]:
    with closing(sqlite3.connect(f"{path.as_uri()}?immutable=1", uri=True)) as db:
        yield db


def journal_state(journal: Path) -> tuple[tuple[object, ...], list[tuple[object, ...]]]:
    with immutable(journal) as db:
        authority = db.execute(
            "SELECT allocated_commit, confirmed_commit, confirmed_token FROM authority"
        ).fetchone()
        assert authority is not None
        pending = db.execute(
            "SELECT generation, commit_sequence, token, previous_commit, "
            "previous_token, issuer_kind, issuer_sequence, "
            "connection_sequence, transaction_sequence, phase "
            "FROM pending_commit"
        ).fetchall()
        return authority, pending


def check_guards(journal: Path, acquired: bool) -> None:
    for name in ("recovery.lock", "lifetime.lock", "commit.lock", "journal-order.lock"):
        with (journal.parent / name).open("rb") as lock:
            if acquired or name == "journal-order.lock":
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def require_settled_at(backing: Path, journal: Path, sequence: int) -> None:
    authority, pending = journal_state(journal)
    assert authority[:2] == (sequence, sequence)
    assert not pending
    with immutable(backing) as db:
        assert db.execute(
            "SELECT commit_sequence, token FROM custody_frontier"
        ).fetchall() == [(sequence, authority[2])]


def require_participant_closed(backing: Path, journal: Path, sequence: int) -> None:
    require_settled_at(backing, journal, sequence)
    check_guards(journal, acquired=True)
    with immutable(journal) as db:
        assert db.execute("SELECT gate FROM recovery").fetchall() == [("closed",)]
        assert db.execute(
            "SELECT gate, closure_revision FROM participant"
        ).fetchall() == [("closed", sequence)]


def verify_native_startup(
    binding: LaunchBinding, backing: Path, main: Path, copies: Path, case: WitnessCase
) -> None:
    journal = main.parent / "custody-parent" / "custody" / "authority.sqlite3"
    uncertain = case is WitnessCase.STARTUP_UNCERTAIN
    checkout_withdrawn = case is WitnessCase.STARTUP_CHECKOUT_WITHDRAWN
    with start_bound_child(case, module=MODULE) as owned:
        process = owned.process
        owned.startup.write(binding.model_dump_json().encode("ascii"))
        owned.startup.close()

        def copy_marker(marker: bytes, original: Path) -> None:
            command(
                *unprivileged(OTHER_UID, "refuse_access", f"/proc/{process.pid}/fd")
            )
            copy_original(original, copies / marker.decode("ascii"), marker)

        expect_schema_barrier(
            process, b"KJT1", observe=lambda: copy_marker(b"KJT1", journal)
        )
        expect_schema_barrier(
            process, b"KMT1", observe=lambda: copy_marker(b"KMT1", backing)
        )

        def constraint_retired() -> None:
            require_settled_at(backing, journal, 2)
            with immutable(backing) as db:
                assert db.execute("SELECT count(*) FROM namespace").fetchone() == (0,)
                assert db.execute("SELECT count(*) FROM api_token").fetchone() == (0,)
                assert db.execute(
                    "SELECT count(*) FROM bootstrap_initialization"
                ).fetchone() == (0,)

        def readback() -> None:
            require_settled_at(backing, journal, 4)
            with immutable(backing) as db:
                assert db.execute("SELECT name FROM namespace").fetchall() == [
                    ("example",)
                ]
                assert db.execute("SELECT count(*) FROM api_token").fetchone() == (2,)
                assert db.execute("SELECT count(*) FROM price_table").fetchone() == (1,)

        if checkout_withdrawn:

            def withdraw_checkout() -> None:
                require_settled_at(backing, journal, 2)
                for suffix in ("-wal", "-shm"):
                    assert main.with_name(main.name + suffix).is_file()
                check_guards(journal, acquired=False)
                assert process.poll() is None
                owned.scope.close()

            def checkout_retained() -> None:
                require_settled_at(backing, journal, 2)
                check_guards(journal, acquired=False)
                assert process.poll() is None

            expect_schema_barrier(
                process, b"STARTUP_WRITER_OPEN", observe=withdraw_checkout
            )
            expect_schema_barrier(
                process, b"REENTRY_REFUSED", observe=checkout_retained
            )
        elif uncertain:
            prior: tuple[tuple[object, ...], list[tuple[object, ...]]] | None = None

            def withdraw() -> None:
                nonlocal prior
                prior = journal_state(journal)
                authority, rows = prior
                assert authority[:2] == (3, 2)
                (pending,) = rows
                assert pending[:2] == (1, 3)
                assert pending[3:6] == (2, authority[2], "ordinary")
                assert pending[-1] == "dispatching"
                with immutable(backing) as db:
                    assert db.execute(
                        "SELECT commit_sequence, token FROM custody_frontier"
                    ).fetchall() == [(3, pending[2])]
                check_guards(journal, acquired=False)
                assert process.poll() is None
                owned.scope.close()

            def refused() -> None:
                assert prior is not None
                assert journal_state(journal) == prior
                check_guards(journal, acquired=False)
                assert process.poll() is None

            expect_schema_barrier(process, b"STARTUP_RETIRED", observe=withdraw)
            expect_schema_barrier(process, b"REENTRY_REFUSED", observe=refused)
        else:
            expect_schema_barrier(
                process, b"CONSTRAINT_RETIRED", observe=constraint_retired
            )
            expect_schema_barrier(process, b"NATIVE_READBACK", observe=readback)
            expect_schema_barrier(
                process,
                b"NATIVE_CLOSED",
                observe=lambda: require_participant_closed(backing, journal, 5),
            )
        output, _ = process.communicate(timeout=WITNESS_TIMEOUT)
        assert process.returncode == 0
        assert output == f"PREBIND {startup_outcome(case)}\n".encode("ascii")
        assert not Path(f"/proc/{process.pid}").exists()
    check_guards(journal, acquired=True)
    if not uncertain and not checkout_withdrawn:
        for marker in ("KJT1", "KMT1"):
            installed_copy_refusal(copies, marker, marker)
    fixture_message(
        "STARTUP_RESULT uncertain=1 reentry=0 child_reaped=1"
        if uncertain or checkout_withdrawn
        else "STARTUP_RESULT bootstrap=1 baseline=1 readbacks=3 "
        "constraint_reread=1 child_reaped=1"
    )
