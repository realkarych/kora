import asyncio
import os
import secrets
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, ExitStack, closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from kora.db import CUSTODY_UNFINISHED, custody_log
from kora.db.completion import complete
from kora.db.connection import (
    Database,
    DatabaseSettings,
    IsolatedMetadataMain,
    LocalSQLiteWriterEntry,
)
from kora.db.custody_journal import (
    CustodyJournalLease,
    CustodySQLiteInstallation,
    IsolatedParticipantGrant,
    NativeRow,
    complete_native_journal_job,
    open_isolated_journal_lease,
)
from kora.db.custody_models import (
    CustodyFileAnchor,
    CustodyFrontier,
    CustodyIssuerKind,
    CustodyNativeOutcome,
    CustodyParticipantRegistration,
    CustodyPendingCommit,
    CustodyProcessIdentity,
    CustodyUnavailable,
    custody_counter,
    custody_identity,
)
from kora.db.custody_native import (
    CustodyDescriptor,
    CustodyLifetimeLease,
    CustodyNativeDirectory,
    CustodyRecoveryLease,
    custody_native_job,
    file_anchor,
    register_custody_fork,
    require_native_stat,
)
from kora.db.custody_schema import (
    CONTENT_ISSUER,
    ISOLATED_AUTHORITY_VERSION,
    ISOLATED_FRONTIER_REVISION,
    ISOLATED_FRONTIER_VERSION,
    ISOLATED_PARTICIPANT_REVISION,
)
from kora.db.custody_sqlite import (
    CustodySQLiteConnection,
    CustodySQLiteRoot,
    SQLiteWorkerOriginal,
    require_sqlite_anchor,
)
from kora.db.custody_transaction import OriginalCustodyTransaction
from kora.db.custody_writer import (
    LOCAL_SQLITE_NATIVE_SEQUENCE,
    CustodyDriverConnection,
    LocalSQLiteWriterScope,
)
from kora.db.identifiers import IdentifierGenerator
from kora.plugins.storage.local import LocalArtifactStorage, LocalStorageConfiguration
from kora.plugins.storage.native import filesystem, synchronize_file, validate_acl
from kora.protocols.errors import KoraProtocolError
from kora.protocols.storage_models import StorageIdentity, StorageLimits
from kora.runner.identity import IdentityState, NativeIdentityReader
from kora.sqlite.driver import Connection, Error, NativeRetirement


def local_sqlite_writer(
    settings: DatabaseSettings,
    root: CustodyNativeDirectory,
    lifetime: CustodyLifetimeLease,
    participant: CustodyParticipantRegistration,
) -> tuple[Database, LocalSQLiteWriterEntry]:
    register_custody_fork()
    scope = LocalSQLiteWriterScope(root, lifetime, participant)
    return Database(
        settings, require_sqlite_full_sync=True, _local_sqlite_writer=scope
    ), scope.entry


_isolated_incomplete: AsyncExitStack | None = None


def isolated_marker_owner_retained() -> bool:
    return _isolated_incomplete is not None


def _anchor_values(prefix: str, anchor: CustodyFileAnchor) -> NativeRow:
    return {
        f"{prefix}_device": anchor.device,
        f"{prefix}_inode": anchor.inode,
        f"{prefix}_path": anchor.canonical_path,
    }


def _isolated_initial_rows(
    root: CustodyNativeDirectory,
    main: IsolatedMetadataMain,
    provider: LocalArtifactStorage,
    provider_root: CustodyFileAnchor,
    revision: str,
) -> tuple[NativeRow, NativeRow]:
    metadata: NativeRow = {
        "singleton": 1,
        "metadata_id": secrets.token_bytes(16),
        "metadata_backend": "sqlite",
        "qualification_digest": None,
        **_anchor_values("metadata_sqlite", main.anchor),
        "system_identifier": None,
        "database_oid": None,
        "connection_authority_digest": None,
    }
    authority: NativeRow = {
        **metadata,
        "format_version": ISOLATED_AUTHORITY_VERSION,
        "journal_id": secrets.token_bytes(16),
        "host_id": root.process.host_id,
        **_anchor_values("parent", root.parent_anchor),
        **_anchor_values("root", root.root_anchor),
        **_anchor_values("journal", root.file_anchors["authority.sqlite3"]),
        **_anchor_values("provider_root", provider_root),
        **_anchor_values("recovery", root.file_anchors["recovery.lock"]),
        **_anchor_values("lifetime", root.file_anchors["lifetime.lock"]),
        **_anchor_values("commit", root.file_anchors["commit.lock"]),
        **_anchor_values("journal_order", root.file_anchors["journal-order.lock"]),
        "provider_identity": provider.identity().model_dump_json().encode(),
        "mode": "provisioning",
        "generation": 1,
        "allocated_commit": 0,
        "allocated_issuer": 0,
        "confirmed_generation": 0,
        "confirmed_commit": 0,
        "confirmed_token": bytes(16),
        "recovery_priority_incarnation": None,
    }
    provisioning: NativeRow = {
        **metadata,
        "format_version": 1,
        "recovery_incarnation": 1,
        "host_id": root.process.host_id,
        "boot_id": root.process.boot_id,
        "pid_namespace": root.process.pid_namespace,
        "pid": root.process.pid,
        "start_time": root.process.start_time,
        "alembic_revision": revision,
        "phase": "schema_running",
        "migration_connection_sequence": None,
        "backend_pid": None,
        "backend_start_us": None,
        "server_start_us": None,
    }
    return authority, provisioning


class FirstFrontierCut(StrEnum):
    PREPARED = "FIRST_PREPARED"
    COMMITTED = "FIRST_COMMITTED"
    RETIRED = "FIRST_RETIRED"
    RECORDED = "FIRST_RECORDED"
    ACTIVE = "FIRST_ACTIVE"
    JOURNAL_CLOSED = "FIRST_CLOSED"
    WRITTEN = "OPEN_WRITTEN"
    SYNCHRONIZED = "OPEN_SYNC"
    READBACK = "OPEN_READBACK"
    OPENED = "FIRST_OPEN"


class ParticipantCut(StrEnum):
    BEFORE_REGISTRATION = "BEFORE_REGISTRATION"
    REGISTRAR_COMMITTED = "REGISTRAR_COMMITTED"
    REGISTRAR_RETIRED = "REGISTRAR_RETIRED"
    FRONTIER_LIVE = "FRONTIER_LIVE"
    FRONTIER_READ = "FRONTIER_READ"
    ENROLLMENT_COMMITTED = "ENROLLMENT_COMMITTED"
    PROJECTION_LIVE = "PROJECTION_LIVE"
    PROJECTION_READ = "PROJECTION_READ"
    CLOSING = "PARTICIPANT_CLOSING"
    CLOSURE_COMMITTED = "CLOSURE_COMMITTED"
    CLOSED = "PARTICIPANT_CLOSED"


@dataclass(frozen=True)
class IsolatedSchema:
    scripts: Path
    checkpoint: Callable[[], None]
    metadata_retired: Callable[[], None]
    journal_dispatch: Callable[[], None]
    journal_committed: Callable[[], None]
    journal_retired: Callable[[], None]
    first_frontier: Callable[[FirstFrontierCut], None] | None = None
    before_open: Callable[[], Awaitable[None]] | None = None
    requester_interrupted: asyncio.Event | None = None
    participant: Callable[[ParticipantCut], None] | None = None


async def retire_isolated_writer(
    driver: CustodyDriverConnection, attempt: Connection
) -> None:
    def retire_names() -> bool:
        with custody_native_job():
            return attempt.retire_isolated_migration_names()

    try:
        if not driver.joined:
            await driver.close()
    finally:
        if not driver.retired:
            custody_log(CUSTODY_UNFINISHED, "native_turn")
            retired = asyncio.Event()
            driver.after_retirement(retired.set)
            await retired.wait()
        if not await asyncio.to_thread(retire_names):
            raise CustodyUnavailable


async def commit_private_metadata(
    main: IsolatedMetadataMain,
    root: CustodyNativeDirectory,
    journal: CustodyJournalLease,
    scopes: AsyncExitStack,
    authority: NativeRow,
    previous: CustodyFrontier,
    issuer: int,
    kind: CustodyIssuerKind,
    require_live: Callable[[], None],
    observe: Callable[[FirstFrontierCut], None],
    change: Callable[[CustodySQLiteRoot], int] | None = None,
) -> CustodyPendingCommit:
    def retain(candidate: Connection) -> None:
        NativeRetirement.retain(
            main.path, candidate, lambda: driver.observe_retirement(candidate)
        )

    checkout_owner = object()
    journal.own_sqlite_checkout(checkout_owner)
    attempt = CustodySQLiteConnection(retain)

    def open_writer() -> Connection:
        with custody_native_job():
            return main.open_private_checkout(
                attempt, require_live, root.require_private_acl
            )

    driver = CustodyDriverConnection(open_writer)
    driver.native_candidate = attempt
    retired = False
    original: OriginalCustodyTransaction | None = None

    async def require_retired() -> None:
        if not retired or not driver.retired:
            raise CustodyUnavailable

    scopes.push_async_callback(require_retired)
    try:
        async with main.private_writer_checkout(driver, require_live) as connection:
            try:
                installation = CustodySQLiteInstallation(
                    main.anchor, custody_identity(authority["metadata_id"]), previous
                )
                journal_id = custody_identity(authority["journal_id"])
                writer_root = await driver.bind_custody_root(
                    installation,
                    journal_id,
                    isolated_live=require_live,
                    issuer_kind=kind,
                )
                original = await OriginalCustodyTransaction.capture(
                    connection,
                    metadata_id=installation.metadata_id,
                    issuer_sequence=issuer,
                    connection_sequence=custody_counter(
                        next(LOCAL_SQLITE_NATIVE_SEQUENCE)
                    ),
                    transaction_sequence=custody_counter(
                        next(LOCAL_SQLITE_NATIVE_SEQUENCE)
                    ),
                    sqlite=SQLiteWorkerOriginal(driver, writer_root),
                )
                if (
                    change is not None
                    and await driver.custody_worker(lambda: change(writer_root)) != 1
                ):
                    raise CustodyUnavailable
                pending = await journal.prepare_original_commit(
                    original,
                    journal_id=journal_id,
                    generation=custody_counter(authority["generation"]),
                    previous=previous,
                    issuer_kind=kind,
                )
                if pending.frontier.sequence != custody_counter(
                    custody_counter(authority["allocated_commit"], allow_zero=True) + 1
                ):
                    raise CustodyUnavailable
                observe(FirstFrontierCut.PREPARED)
                await journal.commit_prepared(original, pending)
            finally:
                await journal.wait_isolated_phase_release()
                if original is None:
                    await connection.rollback()
                    await driver.custody_worker(
                        lambda: attempt.checkpoint_isolated_migration(False)
                    )
                else:
                    if original.outcome is None:
                        await original.rollback()
                    committed = original.outcome is CustodyNativeOutcome.COMMITTED
                    if committed:
                        observe(FirstFrontierCut.COMMITTED)
                    if original.outcome is not CustodyNativeOutcome.UNKNOWN:
                        await driver.custody_worker(
                            lambda: attempt.checkpoint_isolated_migration(committed)
                        )
                    await original.close_sqlite()
    finally:
        await retire_isolated_writer(driver, attempt)
        retired = True
        if original is not None:
            original.confirm_sqlite_release()
            observe(FirstFrontierCut.RETIRED)
            if await journal.has_sqlite_preparation(original):
                await journal.settle_original(
                    original, recorded=lambda: observe(FirstFrontierCut.RECORDED)
                )
        journal.release_sqlite_checkout(checkout_owner)
    if original is None or original.outcome is not CustodyNativeOutcome.COMMITTED:
        raise CustodyUnavailable
    return pending


def projected_issuer(grant: IsolatedParticipantGrant, store_id: str) -> NativeRow:
    _, slot = grant.rows()
    return {
        **{
            column.name: slot[column.name]
            for column in CONTENT_ISSUER.columns
            if column.name in slot
        },
        "issuer_id": IdentifierGenerator(lambda: datetime.now(UTC)).new(),
        "metadata_id": grant.authority["metadata_id"],
        "store_id": store_id,
        "state": "open",
    }


def require_private_snapshot(
    main: IsolatedMetadataMain,
    root: CustodyNativeDirectory,
    attempt: CustodySQLiteConnection,
    require_live: Callable[[], None],
    authority: NativeRow,
    frontier: CustodyFrontier,
    observe: Callable[[], None],
    projection: NativeRow | None,
) -> None:
    with custody_native_job():
        main.open_private_checkout(
            attempt, require_live, root.require_private_acl, readonly=True
        )
        try:
            attempt.execute("BEGIN").close()
            with closing(
                attempt.execute(
                    "SELECT format_version, metadata_id, journal_id, generation, "
                    "commit_sequence, token FROM main.custody_frontier "
                    "WHERE singleton = 1"
                )
            ) as cursor:
                if cursor.fetchone() != (
                    ISOLATED_FRONTIER_VERSION,
                    authority["metadata_id"],
                    authority["journal_id"],
                    frontier.generation,
                    frontier.sequence,
                    frontier.token,
                ):
                    raise CustodyUnavailable
            if projection is not None:
                with closing(
                    attempt.execute("SELECT * FROM main.content_issuer")
                ) as row:
                    expected = tuple(
                        projection[col.name] for col in CONTENT_ISSUER.columns
                    )
                    if row.fetchone() != expected or row.fetchone() is not None:
                        raise CustodyUnavailable
            require_live()
            attempt.require_anchor(main.anchor)
            observe()
        finally:
            try:
                attempt.rollback()
            finally:
                attempt.close()
            if not attempt.retire_isolated_migration_names():
                raise CustodyUnavailable


@dataclass
class IsolatedParticipantScope:
    main: IsolatedMetadataMain
    root: CustodyNativeDirectory
    recovery: CustodyDescriptor
    lifetime: CustodyDescriptor
    provider: CustodyFileAnchor
    scopes: AsyncExitStack
    observe: Callable[[ParticipantCut], None]
    _closure: asyncio.Task[int] | None = None
    _closing_binding: (
        tuple[IsolatedParticipantGrant, CustodyFrontier, NativeRow] | None
    ) = None

    def require_live(self) -> None:
        self.root.require_active_isolated()
        self.root.require_file("recovery.lock", self.recovery.descriptor)
        self.root.require_file("lifetime.lock", self.lifetime.descriptor)
        require_sqlite_anchor(self.main.path, self.main.anchor)
        provider_path = Path(os.fsdecode(self.provider.canonical_path))
        provider = provider_path.stat(follow_symlinks=False)
        require_native_stat(provider, directory=True)
        if file_anchor(provider, provider_path) != self.provider:
            raise CustodyUnavailable

    def take_commit(
        self, grant: IsolatedParticipantGrant | None = None
    ) -> tuple[CustodyJournalLease, Callable[[], None]]:
        self.require_live()
        with ExitStack() as attempt:
            commit = self.root.lock("commit.lock")
            attempt.callback(commit.close)

            def require_commit() -> None:
                self.require_live()
                self.root.require_file("commit.lock", commit.descriptor)

            require_commit()
            journal = CustodyJournalLease(
                self.root,
                commit,
                isolated=True,
                active_owner=require_commit,
                active_grant=grant,
            )
            attempt.pop_all()
        return journal, require_commit

    async def snapshot(
        self,
        require_commit: Callable[[], None],
        grant: IsolatedParticipantGrant,
        frontier: CustodyFrontier,
        live: ParticipantCut,
        projection: NativeRow | None = None,
    ) -> None:
        def retain(candidate: Connection) -> None:
            NativeRetirement.retain(self.main.path, candidate, lambda: None)

        attempt = CustodySQLiteConnection(retain)
        retired = False

        def require_retired() -> None:
            if not retired or not attempt.settled():
                raise CustodyUnavailable

        self.scopes.callback(require_retired)
        await asyncio.to_thread(
            require_private_snapshot,
            self.main,
            self.root,
            attempt,
            require_commit,
            grant.authority,
            frontier,
            lambda: self.observe(live),
            projection,
        )
        retired = True

    async def commit(
        self,
        journal: CustodyJournalLease,
        grant: IsolatedParticipantGrant,
        frontier: CustodyFrontier,
        require_commit: Callable[[], None],
        projection: NativeRow,
        *,
        closing_participant: bool,
    ) -> CustodyFrontier:
        if closing_participant:

            def change(owner: CustodySQLiteRoot) -> int:
                return owner.mutate(
                    "UPDATE main.content_issuer SET state = 'closed', "
                    "closure_revision = :revision WHERE issuer_id = :issuer_id "
                    "AND format_version = :format_version AND journal_id = :journal_id "
                    "AND metadata_id = :metadata_id AND generation = :generation "
                    "AND issuer_sequence = :issuer_sequence AND host_id = :host_id "
                    "AND boot_id = :boot_id AND pid_namespace = :pid_namespace "
                    "AND pid = :pid AND store_id = :store_id "
                    "AND start_time = :start_time "
                    "AND allocated_receiver = 0 AND allocated_invocation = 0 "
                    "AND receiver_sequence IS NULL AND receiver_state IS NULL "
                    "AND state = 'open' AND closure_revision IS NULL",
                    {
                        **projection,
                        "revision": custody_counter(
                            custody_counter(grant.authority["allocated_commit"]) + 1
                        ),
                    },
                )

            issuer = grant.recovery.incarnation
            kind = CustodyIssuerKind.RECOVERY
            observed = ParticipantCut.CLOSURE_COMMITTED
        else:

            def change(owner: CustodySQLiteRoot) -> int:
                return owner.mutate(
                    "INSERT INTO main.content_issuer "
                    "(issuer_id, format_version, journal_id, metadata_id, generation, "
                    "issuer_sequence, host_id, boot_id, pid_namespace, pid, "
                    "start_time, store_id, allocated_receiver, allocated_invocation, "
                    "receiver_sequence, receiver_state, state, closure_revision) "
                    "VALUES (:issuer_id, :format_version, :journal_id, :metadata_id, "
                    ":generation, :issuer_sequence, :host_id, :boot_id, "
                    ":pid_namespace, "
                    ":pid, :start_time, :store_id, 0, 0, NULL, NULL, 'open', NULL)",
                    projection,
                )

            issuer = grant.participant.issuer_sequence
            kind = CustodyIssuerKind.ORDINARY
            observed = ParticipantCut.ENROLLMENT_COMMITTED

        def observe(cut: FirstFrontierCut) -> None:
            if cut is FirstFrontierCut.COMMITTED:
                self.observe(observed)

        pending = await commit_private_metadata(
            self.main,
            self.root,
            journal,
            self.scopes,
            grant.authority,
            frontier,
            issuer,
            kind,
            require_commit,
            observe,
            change,
        )
        return pending.frontier

    async def close(
        self,
        grant: IsolatedParticipantGrant,
        frontier: CustodyFrontier,
        projection: NativeRow,
    ) -> int:
        binding = grant, frontier, projection
        if self._closure is None:
            self._closing_binding = (
                replace(grant, authority=dict(grant.authority)),
                frontier,
                dict(projection),
            )
            self._closure = asyncio.create_task(self._finish(*self._closing_binding))
        elif binding != self._closing_binding:
            raise CustodyUnavailable
        return await asyncio.shield(self._closure)

    async def _finish(
        self,
        grant: IsolatedParticipantGrant,
        frontier: CustodyFrontier,
        projection: NativeRow,
    ) -> int:
        journal, require_commit = self.take_commit(grant)
        closing_grant = await journal.advance_isolated_gates()
        self.observe(ParticipantCut.CLOSING)
        closed = await self.commit(
            journal,
            closing_grant,
            frontier,
            require_commit,
            projection,
            closing_participant=True,
        )
        await journal.advance_isolated_gates(closed.sequence)
        await journal.close()
        await self.scopes.aclose()
        self.observe(ParticipantCut.CLOSED)
        return closed.sequence


async def run_isolated_participant(
    main: IsolatedMetadataMain,
    original_root: CustodyNativeDirectory,
    first: CustodyPendingCommit,
    authority: NativeRow,
    provider: CustodyFileAnchor,
    observe: Callable[[ParticipantCut], None],
) -> None:
    global _isolated_incomplete
    stored_identity = authority["provider_identity"]
    if _isolated_incomplete is not None or type(stored_identity) is not bytes:
        raise CustodyUnavailable
    provider_data = StorageIdentity.model_validate_json(stored_identity)

    scopes = AsyncExitStack()
    with ExitStack() as entry:
        root = CustodyNativeDirectory(
            original_root.path,
            NativeCustodyPlatform(),
            provision=False,
            _isolated_launch=main.require_live,
            _after_first_open=original_root,
        )
        entry.callback(root.close)
        recovery = root.lock("recovery.lock")
        entry.callback(recovery.close)
        lifetime = root.lock("lifetime.lock", exclusive=False)
        entry.callback(lifetime.close)
        active = IsolatedParticipantScope(
            main, root, recovery, lifetime, provider, scopes, observe
        )
        entry.pop_all()

    def release_lifetime() -> None:
        lifetime.close()
        recovery.close()
        root.close()

    scopes.callback(release_lifetime)
    _isolated_incomplete = scopes
    startup, require_commit = active.take_commit()
    observe(ParticipantCut.BEFORE_REGISTRATION)
    initial = {
        **authority,
        "mode": "active",
        "allocated_issuer": first.transaction.issuer_sequence,
    }
    grant = await startup.enroll_isolated(
        {
            **initial,
            "allocated_commit": first.frontier.sequence,
            "confirmed_generation": first.frontier.generation,
            "confirmed_commit": first.frontier.sequence,
            "confirmed_token": first.frontier.token,
        },
        lambda: observe(ParticipantCut.REGISTRAR_COMMITTED),
    )
    require_commit()
    observe(ParticipantCut.REGISTRAR_RETIRED)
    await active.snapshot(
        require_commit, grant, first.frontier, ParticipantCut.FRONTIER_LIVE
    )
    observe(ParticipantCut.FRONTIER_READ)
    projection = projected_issuer(grant, provider_data.store_id)
    current = await active.commit(
        startup,
        grant,
        first.frontier,
        require_commit,
        projection,
        closing_participant=False,
    )
    grant = grant.confirmed(current)
    await active.snapshot(
        require_commit, grant, current, ParticipantCut.PROJECTION_LIVE, projection
    )
    observe(ParticipantCut.PROJECTION_READ)
    await startup.close()
    repeated = await active.close(grant, current, projection)
    if await active.close(grant, current, projection) != repeated:
        raise CustodyUnavailable
    _isolated_incomplete = None


async def isolated_marker_checkpoints(
    main: IsolatedMetadataMain,
    revision: str,
    journal_checkpoint: Callable[[], None],
    metadata_checkpoint: Callable[[], None],
    *,
    schema: IsolatedSchema | None = None,
) -> int:
    global _isolated_incomplete
    participant = None if schema is None else schema.participant
    expected = (
        ISOLATED_FRONTIER_REVISION
        if participant is None
        else ISOLATED_PARTICIPANT_REVISION
    )
    if (
        _isolated_incomplete is not None
        or revision != expected
        or (
            participant is not None
            and (schema is None or schema.first_frontier is None)
        )
    ):
        raise CustodyUnavailable
    main.require_live()
    provider_path = main.path.parent / "provider"
    provider_stat = provider_path.stat(follow_symlinks=False)
    with os.scandir(provider_path) as entries:
        if next(entries, None) is not None:
            raise CustodyUnavailable
    provider_root = file_anchor(provider_stat, provider_path)
    scopes = AsyncExitStack()
    provider = LocalArtifactStorage(
        LocalStorageConfiguration(
            root=str(provider_path), limits=StorageLimits(version=1)
        )
    )
    scopes.push_async_callback(provider.aclose)
    driver: CustodyDriverConnection | None = None
    journal: CustodyJournalLease | None = None
    schema_dispatched = False
    _isolated_incomplete = scopes

    async def finish_owner(opening: Callable[[], None] | None = None) -> None:
        global _isolated_incomplete
        if journal is not None:
            if journal.last_outcome is not CustodyNativeOutcome.UNKNOWN:
                released = asyncio.Event()
                if journal.defer_sqlite_checkout(released.set):
                    await released.wait()
            await journal.close()
        if opening is not None:
            opening()
        await scopes.aclose()
        _isolated_incomplete = None

    try:
        root = CustodyNativeDirectory(
            main.path.parent / "custody-parent" / "custody",
            NativeCustodyPlatform(),
            provision=True,
            _isolated_launch=main.require_live,
        )
        scopes.callback(root.close)
        recovery = CustodyRecoveryLease(root)
        scopes.callback(recovery.close)
        lifetime = root.lock("lifetime.lock")
        scopes.callback(lifetime.close)
        authority, provisioning = _isolated_initial_rows(
            root, main, provider, provider_root, revision
        )
        lease = journal = open_isolated_journal_lease(root)
        await lease.initialize_isolated(authority, provisioning, journal_checkpoint)

        def retain(candidate: Connection) -> None:
            NativeRetirement.retain(
                main.path, candidate, lambda: driver_owner.observe_retirement(candidate)
            )

        async def require_metadata_retired() -> None:
            if not driver_owner.retired:
                raise CustodyUnavailable

        attempt = CustodySQLiteConnection(retain)
        driver_owner = CustodyDriverConnection(lambda: main.open(attempt))
        driver = driver_owner
        driver_owner.native_candidate = attempt
        scopes.push_async_callback(require_metadata_retired)

        async def finish_schema(selected: IsolatedSchema, sequence: int) -> None:
            root.require_isolated()
            selected.metadata_retired()
            try:
                await lease.complete_isolated_schema(
                    authority,
                    provisioning,
                    sequence,
                    selected.journal_dispatch,
                    selected.journal_committed,
                )
            except (OSError, Error, CustodyUnavailable):
                if lease.last_outcome is not CustodyNativeOutcome.UNKNOWN:
                    await finish_owner()
                raise
            selected.journal_retired()
            observe = selected.first_frontier
            if observe is None:
                await finish_owner()
                return
            try:
                first = await commit_private_metadata(
                    main,
                    root,
                    lease,
                    scopes,
                    authority,
                    CustodyFrontier(0, 0, bytes(16)),
                    await lease.begin_isolated_frontier(),
                    CustodyIssuerKind.PROVISIONING,
                    root.require_isolated,
                    observe,
                )
            except (OSError, Error, CustodyUnavailable):
                if lease.last_outcome is not CustodyNativeOutcome.UNKNOWN:
                    await finish_owner()
                raise

            def open_first() -> None:
                root.require_isolated()
                root.require_file("lifetime.lock", lifetime.descriptor)
                observe(FirstFrontierCut.JOURNAL_CLOSED)
                recovery.reopen_isolated(
                    written=lambda: observe(FirstFrontierCut.WRITTEN),
                    synchronized=lambda: observe(FirstFrontierCut.SYNCHRONIZED),
                    readback=lambda: observe(FirstFrontierCut.READBACK),
                )
                observe(FirstFrontierCut.OPENED)

            observe(FirstFrontierCut.ACTIVE)
            if selected.before_open is not None:
                await selected.before_open()
            await finish_owner(open_first)
            if participant is not None:
                await run_isolated_participant(
                    main, root, first, authority, provider_root, participant
                )

        async def run_schema(selected: IsolatedSchema, sequence: int) -> None:
            migrated = False

            def retire_names() -> bool:
                with custody_native_job():
                    return attempt.retire_isolated_migration_names()

            try:
                await main.migrate(
                    driver_owner,
                    attempt,
                    selected.scripts,
                    selected.checkpoint,
                    revision,
                )
                migrated = True
            finally:
                try:
                    if not driver_owner.joined:
                        await driver_owner.close()
                finally:
                    if not driver_owner.retired:
                        custody_log(CUSTODY_UNFINISHED, "native_turn")
                        retired = asyncio.Event()
                        driver_owner.after_retirement(retired.set)
                        await retired.wait()
                    if not await asyncio.to_thread(retire_names):
                        raise CustodyUnavailable
                    if migrated:
                        await finish_schema(selected, sequence)
                    else:
                        await finish_owner()

        try:
            await complete(driver_owner)
            sequence = next(LOCAL_SQLITE_NATIVE_SEQUENCE)
            await lease.bind_isolated(authority, provisioning, sequence)
            await complete(driver_owner.custody_worker(lambda: main.mark(attempt)))
            metadata_checkpoint()
            if schema is not None:
                caller = asyncio.current_task()
                if caller is None or caller.cancelling():
                    raise asyncio.CancelledError
                schema_dispatched = True
                try:
                    await complete_native_journal_job(
                        run_schema(schema, sequence),
                        interrupted=schema.requester_interrupted,
                    )
                except (OSError, Error, CustodyUnavailable):
                    if isolated_marker_owner_retained():
                        custody_log(CUSTODY_UNFINISHED, "native_turn")
                    raise
        finally:

            async def retire_after_j() -> None:
                try:
                    await driver_owner.close()
                    if driver_owner.retired:
                        await finish_owner()
                except (OSError, Error, CustodyUnavailable):
                    custody_log(CUSTODY_UNFINISHED, "native_turn")

            def resume_retirement() -> None:
                asyncio.create_task(retire_after_j())

            if not schema_dispatched and not lease.defer_sqlite_checkout(
                resume_retirement
            ):
                await driver_owner.close()
        if not driver_owner.retired:
            raise CustodyUnavailable
        if not schema_dispatched:
            root.require_isolated()
        return sequence
    finally:
        if not schema_dispatched and (driver is None or driver.retired):
            await complete_native_journal_job(finish_owner())


class NativeCustodyPlatform:
    _identity: NativeIdentityReader

    def __init__(self) -> None:
        register_custody_fork()
        self._identity = NativeIdentityReader()

    def current_process(self) -> CustodyProcessIdentity:
        observation = self._identity.read(os.getpid())
        if (
            observation.state is not IdentityState.PRESENT
            or observation.process is None
        ):
            raise CustodyUnavailable
        process = observation.process
        identity = process.identity
        if (
            process.dead
            or identity.host_id is None
            or identity.boot_id is None
            or identity.pid_namespace is None
        ):
            raise CustodyUnavailable
        return CustodyProcessIdentity(
            identity.host_id,
            identity.boot_id,
            identity.pid_namespace,
            identity.pid,
            identity.start_time,
        )

    def require_process_absent(self, previous: CustodyProcessIdentity) -> None:
        current = self.current_process()
        if (
            previous.host_id != current.host_id
            or previous.boot_id != current.boot_id
            or previous.pid_namespace != current.pid_namespace
            or self._identity.read(previous.pid).state is not IdentityState.ABSENT
        ):
            raise CustodyUnavailable

    def inspect_filesystem(self, descriptor: int) -> tuple[str, str]:
        try:
            return filesystem(descriptor)
        except KoraProtocolError:
            raise CustodyUnavailable from None

    def require_private_acl(self, descriptor: int) -> None:
        try:
            validate_acl(descriptor)
        except KoraProtocolError:
            raise CustodyUnavailable from None

    def persist_file(self, descriptor: int) -> None:
        synchronize_file(descriptor)

    def persist_directory(self, descriptor: int) -> None:
        os.fsync(descriptor)
