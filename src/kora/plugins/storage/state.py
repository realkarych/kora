import os
import stat
from collections.abc import Generator, Iterator
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Final, Literal, TypeAlias, TypeVar, cast

from kora.plugins.storage.errors import refuse, require_deadline
from kora.plugins.storage.files import FileLease, RootAnchor, RootManifest, private_file
from kora.plugins.storage.payload import PayloadFiles, PrivateFile
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.identity import MAX_COUNT
from kora.protocols.storage_models import (
    MAX_PAYLOAD_BYTES,
    MAX_STAGE_RECEIPTS,
    MAX_STORAGE_METADATA,
    ContentAddress,
    ContentRef,
    MutationObservation,
    MutationReceipt,
    MutationResult,
    NoEffectFailure,
    PrefixCapture,
    StageRef,
    StageSpec,
    StageWrite,
    StorageModel,
    StorageMutationSet,
    StorageOperationRef,
)
from kora.sqlite import driver as sqlite3
from kora.sqlite.driver import Admission, NativeRetirement

StorageConnection: TypeAlias = sqlite3.Connection
StageObservations: TypeAlias = tuple[
    tuple[str, MutationObservation, PrivateFile | None], ...
]
Settled = TypeVar("Settled", bound=MutationResult)
_ADDRESS_DIGEST_BYTES: Final = len("sha256:") + 64

SCHEMA: Final[tuple[str, ...]] = (
    "CREATE TABLE root (singleton INTEGER PRIMARY KEY CHECK(singleton=1), epoch "
    "INTEGER NOT NULL CHECK(epoch>=0))",
    "CREATE TABLE stages (slot INTEGER PRIMARY KEY, stage_id TEXT NOT NULL UNIQUE "
    "COLLATE BINARY, state TEXT NOT NULL, reserved INTEGER NOT NULL "
    "CHECK(reserved>=0), spec TEXT)",
    "CREATE TABLE receipts (operation_id TEXT PRIMARY KEY COLLATE BINARY, owner_kind "
    "TEXT NOT NULL, owner_key TEXT NOT NULL COLLATE BINARY, semantic TEXT NOT NULL, "
    "operation TEXT NOT NULL, arguments TEXT NOT NULL, result TEXT, details TEXT, "
    "publication TEXT, address_digest TEXT, "
    "publication_ready INTEGER NOT NULL DEFAULT 0, "
    "UNIQUE(owner_kind, owner_key, semantic))",
    "CREATE INDEX receipt_owner ON receipts(owner_kind, owner_key, operation_id)",
    "CREATE INDEX receipt_address ON receipts(address_digest, semantic, result)",
    "CREATE TABLE contents (digest TEXT PRIMARY KEY COLLATE BINARY, reference TEXT "
    "NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL)",
    "CREATE TABLE deletions (slot INTEGER PRIMARY KEY, operation_id TEXT NOT NULL "
    "UNIQUE, request TEXT NOT NULL, target TEXT, device INTEGER, inode INTEGER, "
    "resolved INTEGER NOT NULL DEFAULT 0)",
    "INSERT INTO root(singleton, epoch) VALUES(1, 0)",
)


def row_values(value: object) -> tuple[object, ...] | None:
    if value is None:
        return None
    if not isinstance(value, tuple):
        refuse("storage_integrity")
    return cast("tuple[object, ...]", value)


def integer(value: object) -> int:
    if type(value) is not int or value < 0 or value > MAX_COUNT:
        refuse("storage_integrity")
    return value


def text(value: object) -> str:
    if not isinstance(value, str):
        refuse("storage_integrity")
    return value


def rows(cursor: sqlite3.Cursor) -> Iterator[tuple[object, ...]]:
    for value in cursor.fetchall():
        row = row_values(value)
        if row is None:
            refuse("storage_integrity")
        yield row


def receipt_bytes(value: object) -> bytes:
    if not isinstance(value, bytes):
        refuse("storage_integrity")
    return value


def stage_receipts(
    connection: sqlite3.Connection,
    stage: StageRef,
    key: Literal["semantic", "operation_id"],
    *fields: Literal[
        "semantic",
        "operation",
        "arguments",
        "result",
        "details",
        "publication",
        "address_digest",
        "publication_ready",
    ],
    limit: int = MAX_STAGE_RECEIPTS,
) -> tuple[tuple[object, ...], ...]:
    columns: list[str] = []
    for field in (key, *fields):
        if field == "publication_ready":
            columns.append(
                "CASE WHEN typeof(publication_ready)='integer' "
                "AND publication_ready IN (0, 1) THEN publication_ready END"
            )
            continue
        if field in {"operation_id", "semantic"}:
            width = "BETWEEN 1 AND 256"
        elif field == "address_digest":
            width = f"= {_ADDRESS_DIGEST_BYTES}"
        else:
            width = "BETWEEN 1 AND ?1"
        columns.append(
            f"CASE WHEN typeof({field})='text' "
            f"AND octet_length({field}) {width} "
            f"THEN CAST({field} AS BLOB) WHEN {field} IS NULL THEN NULL ELSE 0 END"
        )
    query = " ".join(
        (
            "SELECT",
            ", ".join(columns),
            "FROM receipts WHERE owner_kind='stage' AND owner_key=?2",
            f"ORDER BY {key} LIMIT ?3",
        )
    )
    parameters = MAX_STORAGE_METADATA, stage.stage_id, limit + 1
    records = tuple(rows(connection.execute(query, parameters)))
    if len(records) > limit:
        refuse("storage_integrity")
    return records


def free_slot(connection: sqlite3.Connection, query: str, count: int) -> int | None:
    occupied = {integer(row[0]) for row in rows(connection.execute(query))}
    return next((index for index in range(count) if index not in occupied), None)


def operation_value(
    connection: sqlite3.Connection, query: str, operation: StorageOperationRef
) -> object:
    row = row_values(connection.execute(query, (operation.operation_id,)).fetchone())
    if row is None:
        refuse("storage_integrity")
    return row[0]


def unsettled_observation(
    operation: StorageOperationRef, state: Literal["pending", "evidence_unavailable"]
) -> MutationObservation:
    return MutationObservation(
        version=1, operation=operation, state=state, result=None, effects_closed=False
    )


def settled_result(
    saved: MutationObservation | None, kind: type[Settled]
) -> Settled | None:
    if saved is None or saved.state != "settled":
        return None
    if not isinstance(saved.result, kind):
        refuse("storage_conflict")
    return saved.result


@dataclass
class Registration:
    operation_id: str
    existing: bool = False
    insertion: StorageConnection | None = None

    @property
    def unregistered(self) -> bool:
        return not self.existing and self.insertion is None


class LocalState:
    def __init__(self, root: RootAnchor) -> None:
        self.root = root
        self.connections = 0
        self.registration: Registration | None = None
        self.initial_epoch: Final[int] = self.initialize()

    def validate_files(self, descriptor: int, empty: int, creating: bool) -> bool:
        self.root.validate_anchor()
        info = private_file(descriptor, self.root.manifest.device)
        current = os.stat("control.sqlite", dir_fd=self.root.fd, follow_symlinks=False)
        expected = self.root.manifest.control_inode
        if (
            (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino)
            or (expected is not None and expected != info.st_ino)
            or (empty and (not creating or info.st_size != 0))
        ):
            refuse("storage_identity")
        for name in ("control.sqlite-wal", "control.sqlite-shm"):
            try:
                os.stat(name, dir_fd=self.root.fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                refuse("storage_identity")
        try:
            journal = os.stat(
                "control.sqlite-journal", dir_fd=self.root.fd, follow_symlinks=False
            )
        except FileNotFoundError:
            return False
        if empty:
            refuse("storage_identity")
        if not stat.S_ISREG(journal.st_mode) or stat.S_IMODE(journal.st_mode) != 0o600:
            refuse("storage_path")
        return True

    def admit_journal(self, descriptor: int) -> bool:
        self.root.validate_anchor()
        try:
            actual = private_file(descriptor, self.root.manifest.device)
            anchored = os.stat(
                "control.sqlite-journal", dir_fd=self.root.fd, follow_symlinks=False
            )
        except OSError:
            refuse("storage_path")
        if (actual.st_dev, actual.st_ino) != (anchored.st_dev, anchored.st_ino):
            refuse("storage_identity")
        return True

    def connect(
        self, connection: sqlite3.Connection, creating: bool, admit: Admission
    ) -> None:
        self.root.validate_anchor()
        self.root.refresh_manifest()
        creating = creating and not self.root.manifest.control_initialized
        if creating:
            try:
                os.stat("control.sqlite", dir_fd=self.root.fd, follow_symlinks=False)
            except FileNotFoundError:
                os.close(
                    self.root.open_file(
                        ("control.sqlite",), os.O_RDWR | os.O_CREAT | os.O_EXCL
                    )
                )
        connection.open(
            self.root.path / "control.sqlite",
            False,
            0,
            admit,
            journal=self.admit_journal,
            directory=self.root.fd,
        )
        try:
            connection.execute("PRAGMA busy_timeout=0")
            connection.execute("PRAGMA temp_store=MEMORY")
            connection.execute("PRAGMA mmap_size=0")
            connection.execute("PRAGMA cache_size=-256")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA fullfsync=ON")
            if creating:
                connection.execute("PRAGMA journal_mode=DELETE")
                connection.execute("PRAGMA auto_vacuum=FULL")
            journal = row_values(connection.execute("PRAGMA journal_mode").fetchone())
            vacuum = row_values(connection.execute("PRAGMA auto_vacuum").fetchone())
            if journal != ("delete",) or vacuum != (1,):
                refuse("storage_integrity")
        except BaseException:
            connection.close()
            raise
        self.connections += 1

    @contextmanager
    def transaction(
        self, write: bool = False, creating: bool = False, synchronize: bool = True
    ) -> Generator[sqlite3.Connection]:
        path = self.root.path / "control.sqlite"
        if not NativeRetirement.drain(path):
            refuse("storage_busy")
        gate = self.root.try_lock("root")
        if gate is None:
            refuse("storage_busy")
        with ExitStack() as root_lock:
            root_lock.callback(gate.close)
            connection: sqlite3.Connection | None = None
            recovery = False
            completed = False
            settlement: Future[None] = Future()

            def admit(descriptor: int, empty: int) -> bool:
                nonlocal recovery
                can_create = creating and not self.root.manifest.control_initialized
                recovery = self.validate_files(descriptor, empty, can_create)
                return True

            def release() -> None:
                try:
                    with gate:
                        if recovery:
                            self.root.synchronize_directory(self.root.fd)
                except (KoraProtocolError, OSError) as error:
                    settlement.set_exception(error)
                else:
                    settlement.set_result(None)

            try:
                owned = sqlite3.Connection(
                    lambda native: NativeRetirement.retain(path, native, release)
                )
                root_lock.pop_all()
                try:
                    self.connect(owned, creating, admit)
                except BaseException:
                    owned.close()
                    raise
                connection = owned
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    yield connection
                    connection.commit()
                except BaseException:
                    registration = self.registration
                    if (
                        registration is not None
                        and registration.insertion is connection
                        and connection.in_transaction
                    ):
                        registration.insertion = None
                    raise
                if (write or synchronize) and not recovery:
                    self.root.synchronize_directory(self.root.fd)
                completed = True
            except ValueError:
                refuse("storage_integrity")
            except sqlite3.Error as error:
                if connection is not None:
                    connection.rollback()
                code = (
                    error.sqlite_errorcode if hasattr(error, "sqlite_errorcode") else 0
                )
                if code & 255 in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    refuse("storage_busy")
                refuse("storage_io")
            finally:
                if connection is not None:
                    connection.close()
                    self.connections -= 1
                if settlement.done():
                    settlement.result()
                elif completed:
                    refuse("storage_io")

    def initialize(self) -> int:
        creating = not self.root.manifest.control_initialized
        with self.transaction(
            write=creating, creating=creating, synchronize=creating
        ) as connection:
            if creating:
                existing = row_values(
                    connection.execute(
                        "SELECT name FROM sqlite_schema LIMIT 1"
                    ).fetchone()
                )
                if existing is None:
                    for statement in SCHEMA:
                        connection.execute(statement)
            initial_epoch = self.epoch(connection)
        if creating:
            gate = self.root.try_lock("root")
            if gate is None:
                refuse("storage_busy")
            with gate:
                info = os.stat(
                    "control.sqlite", dir_fd=self.root.fd, follow_symlinks=False
                )
                updated = RootManifest.model_validate(
                    {
                        **self.root.manifest.model_dump(),
                        "control_initialized": True,
                        "control_inode": info.st_ino,
                    }
                )
                self.root.replace_manifest(updated)
        return initial_epoch

    def epoch(self, connection: sqlite3.Connection) -> int:
        row = row_values(
            connection.execute("SELECT epoch FROM root WHERE singleton=1").fetchone()
        )
        if row is None:
            refuse("storage_integrity")
        return integer(row[0])

    def admit_epoch(self, connection: sqlite3.Connection) -> None:
        current = self.epoch(connection)
        if self.initial_epoch != current or current == MAX_COUNT:
            refuse("storage_issuer_closed")

    def admit(self, connection: sqlite3.Connection, ctx: ProtocolContext) -> None:
        require_deadline(ctx)
        self.admit_epoch(connection)

    def advance_epoch(self, connection: sqlite3.Connection) -> None:
        current = self.epoch(connection)
        if current < MAX_COUNT:
            connection.execute(
                "UPDATE root SET epoch=? WHERE singleton=1", (current + 1,)
            )

    def stage(
        self, connection: sqlite3.Connection, stage: StageRef
    ) -> tuple[int, str, int, StageSpec | None] | None:
        if stage.storage_identity != self.root.identity:
            refuse("storage_conflict")
        row = row_values(
            connection.execute(
                "SELECT slot, state, reserved, spec FROM stages WHERE stage_id=?",
                (stage.stage_id,),
            ).fetchone()
        )
        if row is None:
            return None
        return (
            integer(row[0]),
            text(row[1]),
            integer(row[2]),
            None if row[3] is None else StageSpec.model_validate_json(text(row[3])),
        )

    def allocate_stage(
        self, connection: sqlite3.Connection, stage: StageRef, spec: StageSpec | None
    ) -> int:
        slot = free_slot(
            connection, "SELECT slot FROM stages", self.root.manifest.limits.stage_slots
        )
        total = row_values(
            connection.execute(
                "SELECT COALESCE(SUM(reserved), 0) FROM stages"
            ).fetchone()
        )
        if total is None:
            refuse("storage_integrity")
        reserved = 0 if spec is None else 2 * min(spec.total_size, MAX_PAYLOAD_BYTES)
        if (
            slot is None
            or reserved + integer(total[0]) > self.root.manifest.limits.private_bytes
        ):
            refuse("storage_capacity")
        connection.execute(
            "INSERT INTO stages(slot, stage_id, state, reserved, spec) VALUES(?, ?, "
            "?, ?, ?)",
            (
                slot,
                stage.stage_id,
                "retiring" if spec is None else "open",
                reserved,
                None if spec is None else spec.model_dump_json(),
            ),
        )
        return slot

    def receipt(
        self, connection: sqlite3.Connection, operation: StorageOperationRef
    ) -> MutationObservation | None:
        row = row_values(
            connection.execute(
                "SELECT operation, result FROM receipts WHERE operation_id=?",
                (operation.operation_id,),
            ).fetchone()
        )
        if row is None:
            return None
        registration = self.registration
        if registration and registration.operation_id == operation.operation_id:
            registration.existing = True
        saved = StorageOperationRef.model_validate_json(text(row[0]))
        if saved != operation:
            refuse("storage_conflict")
        if row[1] is None:
            return unsettled_observation(operation, "pending")
        return MutationObservation.model_validate_json(text(row[1]))

    def settled_receipt(
        self,
        connection: sqlite3.Connection,
        operation: StorageOperationRef,
        kind: type[Settled],
    ) -> Settled | None:
        return settled_result(self.receipt(connection, operation), kind)

    def register(
        self,
        connection: sqlite3.Connection,
        operation: StorageOperationRef,
        arguments: StorageModel,
        owner_kind: str,
        owner_key: str,
        semantic: str,
    ) -> None:
        existing = row_values(
            connection.execute(
                "SELECT operation_id FROM receipts WHERE owner_kind=? AND owner_key=? "
                "AND semantic=?",
                (owner_kind, owner_key, semantic),
            ).fetchone()
        )
        registration = self.registration
        if registration and registration.operation_id == operation.operation_id:
            if existing is None:
                registration.insertion = connection
            else:
                registration.existing = True
        if existing is not None:
            if text(existing[0]) != operation.operation_id:
                refuse("storage_conflict")
            return
        connection.execute(
            "INSERT INTO receipts(operation_id, owner_kind, owner_key, semantic, "
            "operation, arguments) VALUES(?, ?, ?, ?, ?, ?)",
            (
                operation.operation_id,
                owner_kind,
                owner_key,
                semantic,
                operation.model_dump_json(),
                arguments.model_dump_json(),
            ),
        )

    def settle(
        self,
        connection: sqlite3.Connection,
        operation: StorageOperationRef,
        result: MutationResult,
    ) -> None:
        observation = MutationObservation(
            version=1,
            operation=operation,
            state="settled",
            result=result,
            effects_closed=True,
        )
        connection.execute(
            "UPDATE receipts SET result=? WHERE operation_id=?",
            (observation.model_dump_json(), operation.operation_id),
        )

    def abandon(
        self, connection: sqlite3.Connection, operation: StorageOperationRef
    ) -> None:
        self.settle(
            connection,
            operation,
            NoEffectFailure(
                version=1, operation=operation, code="storage_issuer_closed"
            ),
        )

    def file_identity(
        self, connection: sqlite3.Connection, operation: StorageOperationRef
    ) -> PrivateFile | None:
        value = operation_value(
            connection, "SELECT details FROM receipts WHERE operation_id=?", operation
        )
        return None if value is None else PrivateFile.model_validate_json(text(value))

    def ensure_file_identity(
        self, connection: sqlite3.Connection, operation: StorageOperationRef
    ) -> PrivateFile:
        identity = self.file_identity(connection, operation)
        if identity is None:
            identity = PrivateFile(
                version=1,
                private_identity=self.root.new_identity(),
                device=self.root.manifest.device,
                inode=None,
            )
            self.save_file_identity(connection, operation, identity)
        return identity

    def save_file_identity(
        self,
        connection: sqlite3.Connection,
        operation: StorageOperationRef,
        identity: PrivateFile,
    ) -> None:
        connection.execute(
            "UPDATE receipts SET details=? WHERE operation_id=?",
            (identity.model_dump_json(), operation.operation_id),
        )

    def open_writer(
        self,
        slot: int,
        semantic: str,
        operation: StorageOperationRef,
        expected: PrivateFile,
    ) -> tuple[FileLease, PrivateFile]:
        files = PayloadFiles(self.root)
        writer = files.create(slot, semantic, expected)
        try:
            identity = files.identity(writer, expected.private_identity)
            with self.transaction(write=True) as connection:
                self.save_file_identity(connection, operation, identity)
            os.ftruncate(writer.fd, 0)
            return writer, identity
        except BaseException:
            writer.close()
            raise

    def stage_observations(
        self, connection: sqlite3.Connection, stage: StageRef
    ) -> StageObservations:
        records: list[tuple[str, MutationObservation, PrivateFile | None]] = []
        for key, stored, result, details in stage_receipts(
            connection, stage, "semantic", "operation", "result", "details"
        ):
            operation = StorageOperationRef.model_validate_json(receipt_bytes(stored))
            observation = (
                unsettled_observation(operation, "pending")
                if result is None
                else MutationObservation.model_validate_json(receipt_bytes(result))
            )
            identity = (
                None
                if details is None
                else PrivateFile.model_validate_json(receipt_bytes(details))
            )
            records.append((receipt_bytes(key).decode(), observation, identity))
        return tuple(records)

    def retained_stage_bytes(
        self, connection: sqlite3.Connection, stage: StageRef
    ) -> int:
        retained = 0
        for key, stored in stage_receipts(connection, stage, "semantic", "arguments"):
            semantic = receipt_bytes(key).decode()
            arguments = receipt_bytes(stored).decode()
            if semantic == "prefix":
                retained += PrefixCapture.model_validate_json(arguments).count
            elif semantic.lower().startswith("part-"):
                retained += StageWrite.model_validate_json(arguments).spec.size
        return retained

    def reserve_stage(
        self, connection: sqlite3.Connection, stage: StageRef, reserved: int
    ) -> None:
        other = row_values(
            connection.execute(
                "SELECT COALESCE(SUM(reserved), 0) FROM stages WHERE stage_id<>?",
                (stage.stage_id,),
            ).fetchone()
        )
        if other is None:
            refuse("storage_integrity")
        if reserved + integer(other[0]) > self.root.manifest.limits.private_bytes:
            refuse("storage_capacity")
        connection.execute(
            "UPDATE stages SET reserved=? WHERE stage_id=?", (reserved, stage.stage_id)
        )

    def content(
        self, connection: sqlite3.Connection, address: ContentAddress
    ) -> tuple[ContentRef, PrivateFile] | None:
        if address.storage_identity != self.root.identity:
            refuse("storage_conflict")
        row = row_values(
            connection.execute(
                "SELECT reference, device, inode FROM contents WHERE digest=?",
                (address.payload_digest,),
            ).fetchone()
        )
        if row is None:
            return None
        reference = ContentRef.model_validate_json(text(row[0]))
        if reference.address != address:
            refuse("storage_integrity")
        return reference, PrivateFile(
            version=1,
            private_identity=reference.object_incarnation,
            device=integer(row[1]),
            inode=integer(row[2]),
        )

    def publication(
        self, connection: sqlite3.Connection, operation: StorageOperationRef
    ) -> ContentRef | None:
        value = operation_value(
            connection,
            "SELECT publication FROM receipts WHERE operation_id=?",
            operation,
        )
        return None if value is None else ContentRef.model_validate_json(text(value))

    def save_publication(
        self,
        connection: sqlite3.Connection,
        operation: StorageOperationRef,
        reference: ContentRef,
    ) -> None:
        connection.execute(
            "UPDATE receipts SET publication=?, address_digest=? WHERE operation_id=?",
            (
                reference.model_dump_json(),
                reference.address.payload_digest,
                operation.operation_id,
            ),
        )

    def mutation_set(
        self, connection: sqlite3.Connection, stage: StageRef
    ) -> StorageMutationSet:
        connection.set_length_limit(MAX_STORAGE_METADATA)
        receipts: list[MutationReceipt] = []
        for key, stored, result in stage_receipts(
            connection, stage, "operation_id", "operation", "result"
        ):
            operation = StorageOperationRef.model_validate_json(receipt_bytes(stored))
            observation = MutationObservation.model_validate_json(receipt_bytes(result))
            if (
                key != operation.operation_id.encode()
                or operation.storage_identity != stage.storage_identity
                or observation.operation != operation
                or observation.state != "settled"
                or not observation.effects_closed
                or observation.result is None
            ):
                refuse("storage_integrity")
            receipts.append(
                MutationReceipt(
                    version=1,
                    operation_id=operation.operation_id,
                    kind=operation.kind,
                    request_digest=operation.request_digest,
                    outcome_digest=observation.result.metadata_digest(),
                )
            )
        return StorageMutationSet(version=1, stage=stage, receipts=tuple(receipts))
