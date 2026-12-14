from dataclasses import dataclass
from hashlib import sha256
from struct import Struct
from typing import Annotated, Literal, Self, cast

from pydantic import Field, StrictBool, model_validator

from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity_records import MAX_PID, ProcessIdentity
from kora.protocols.lifetime_records import (
    BorrowedServiceRegistration,
    Generation,
    InvocationId,
    LifetimeReason,
    LocalRuntimeRegistration,
    OperationId,
    OriginalOutcome,
    ProcessRegistration,
    ResourceId,
    ResourceKind,
    ResourceRegistration,
    ResourceState,
    Revision,
    TemporaryTreeRegistration,
)
from kora.runner.filesystem import DirectoryIdentity, FileIdentity

STAGED_HEADER = Struct("!16sQQ32s32s32sBB")
STAGED_OWNER = Struct("!I32s")
STAGED_MAX_OWNERS: int = 6
STAGED_HEADER_BYTES: int = STAGED_HEADER.size + STAGED_MAX_OWNERS * STAGED_OWNER.size
STAGED_MAGIC: bytes = b"KORA-PI\x01"
STAGED_ENVELOPE_BYTES: int = len(STAGED_MAGIC) + 2 + 32
STAGED_EARLY_BYTES: int = 65_536


class JournalEntry(BoundaryModel):
    resource_id: ResourceId
    parent_resource_id: ResourceId | None
    kind: ResourceKind
    state: ResourceState
    revision: Revision
    acquisition_id: OperationId | None = None
    registration: ResourceRegistration | None = None
    tree_name: ResourceId | None = None
    reason: LifetimeReason = LifetimeReason.COMPLETE


class StagedJournalScope(BoundaryModel):
    fixture: ResourceId
    runtime: ResourceId | None


def saved_digest(value: BoundaryModel, include: set[str] | None = None) -> bytes:
    return sha256(value.model_dump_json(include=include).encode()).digest()


def scope_digest(identity: ProcessIdentity) -> bytes:
    return saved_digest(identity, {"host_id", "boot_id", "pid_namespace"})


@dataclass(frozen=True)
class StagedRecoveryHeader:
    invocation: bytes
    generation: int
    revision: int
    directory: bytes
    claim: bytes
    scope: bytes
    pending: bool
    owners: tuple[tuple[int, bytes], ...]

    def encode(self) -> bytes:
        if len(self.owners) > STAGED_MAX_OWNERS:
            raise ValueError("staged journal has too many buffer owners")
        return STAGED_HEADER.pack(
            self.invocation,
            self.generation,
            self.revision,
            self.directory,
            self.claim,
            self.scope,
            self.pending,
            len(self.owners),
        ) + b"".join(STAGED_OWNER.pack(pid, digest) for pid, digest in self.owners)

    @classmethod
    def decode(cls, encoded: bytes) -> Self:
        if len(encoded) < STAGED_HEADER.size:
            raise ValueError("staged header is truncated")
        invocation, generation, revision, directory, claim, scope, pending, count = (
            cast(
                tuple[bytes, int, int, bytes, bytes, bytes, int, int],
                STAGED_HEADER.unpack_from(encoded),
            )
        )
        if (
            not 0 <= count <= STAGED_MAX_OWNERS
            or pending not in (0, 1)
            or generation == 0
            or revision == 0
            or len(encoded) != STAGED_HEADER.size + count * STAGED_OWNER.size
        ):
            raise ValueError("staged header length is inconsistent")
        owners = tuple(
            cast(tuple[int, bytes], owner)
            for owner in STAGED_OWNER.iter_unpack(encoded[STAGED_HEADER.size :])
        )
        if any(not 1 <= pid <= MAX_PID for pid, _ in owners) or len(
            {pid for pid, _ in owners}
        ) != len(owners):
            raise ValueError("staged header identities are inconsistent")
        return cls(
            invocation,
            generation,
            revision,
            directory,
            claim,
            scope,
            bool(pending),
            owners,
        )


class JournalSnapshot(BoundaryModel):
    format: Literal[1, 2] = 1
    invocation_id: InvocationId
    owner: ProcessIdentity
    generation: Generation
    revision: Revision
    admission_open: StrictBool
    original_outcome: OriginalOutcome
    claim: FileIdentity | None = None
    root: DirectoryIdentity | None = None
    directory: DirectoryIdentity | None = None
    ancestors: Annotated[tuple[DirectoryIdentity, ...], Field(max_length=256)] = ()
    entries: Annotated[tuple[JournalEntry, ...], Field(max_length=256)] = ()
    pending_effects: Annotated[tuple[OperationId, ...], Field(max_length=16)] = ()
    helpers: Annotated[tuple[ProcessIdentity, ...], Field(max_length=16)] = ()
    staged: StagedJournalScope | None = Field(
        default=None, exclude_if=lambda scope: scope is None
    )

    @model_validator(mode="after")
    def coherent_resources(self) -> Self:
        seen: dict[ResourceId, JournalEntry] = {}
        operations: set[OperationId] = set()
        processes: set[ProcessIdentity] = set()
        for entry in self.entries:
            if (
                entry.resource_id == self.invocation_id
                or entry.resource_id in seen
                or entry.revision > self.revision
                or (
                    entry.parent_resource_id is not None
                    and entry.parent_resource_id not in seen
                )
            ):
                raise ValueError("journal resource graph is incoherent")
            if entry.acquisition_id is not None:
                if entry.acquisition_id in operations:
                    raise ValueError("journal acquisition identity is duplicated")
                operations.add(entry.acquisition_id)
            registration = entry.registration
            if registration is None:
                if entry.state in (ResourceState.GATED, ResourceState.ACTIVE):
                    raise ValueError("journal activated resource is unregistered")
            elif (
                registration.kind != entry.kind.value
                or entry.acquisition_id is None
                or entry.state is ResourceState.RESERVED
            ):
                raise ValueError("journal resource registration is incoherent")
            process = registration
            if isinstance(registration, LocalRuntimeRegistration):
                parent = seen.get(registration.binding.state_root_resource_id)
                if (
                    parent is None
                    or parent.resource_id != entry.parent_resource_id
                    or not isinstance(parent.registration, TemporaryTreeRegistration)
                    or registration.runner.session_id != registration.runner.process.pid
                ):
                    raise ValueError("journal runtime registration is incoherent")
                process = registration.runner
            if isinstance(process, ProcessRegistration):
                if (
                    process.acquisition_operation_id != entry.acquisition_id
                    or process.process in processes
                    or not process.process.leads_group
                    or process.process_group_id != process.process.pid
                ):
                    raise ValueError("journal process registration is incoherent")
                processes.add(process.process)
            if isinstance(registration, TemporaryTreeRegistration):
                if (
                    registration.resource_id != entry.resource_id
                    or registration.name != entry.resource_id
                    or entry.tree_name != entry.resource_id
                    or registration.parent_resource_id
                    != (entry.parent_resource_id or self.invocation_id)
                    or (
                        entry.parent_resource_id is not None
                        and seen[entry.parent_resource_id].kind
                        is not ResourceKind.TEMPORARY_TREE
                    )
                ):
                    raise ValueError("journal tree registration is incoherent")
            if isinstance(registration, BorrowedServiceRegistration) and (
                registration.connection_scope != entry.parent_resource_id
                or registration.connection_scope not in seen
                or seen[registration.connection_scope].kind
                is not ResourceKind.PROCESS_DOMAIN
            ):
                raise ValueError("journal connection scope is incoherent")
            if entry.tree_name is not None and (
                entry.kind is not ResourceKind.TEMPORARY_TREE
                or entry.tree_name != entry.resource_id
            ):
                raise ValueError("journal tree intent is incoherent")
            seen[entry.resource_id] = entry
        expected = tuple(
            entry.acquisition_id
            for entry in self.entries
            if entry.acquisition_id is not None
            and entry.registration is None
            and entry.state is not ResourceState.CLOSED
        )
        if self.pending_effects != expected:
            raise ValueError("journal pending effects are incoherent")
        if (self.staged is None) != (self.format == 1):
            raise ValueError("journal format does not match its recovery scope")
        if self.staged is not None:
            fixture = seen.get(self.staged.fixture)
            runtime = (
                None if self.staged.runtime is None else seen.get(self.staged.runtime)
            )
            if (
                fixture is None
                or not isinstance(fixture.registration, ProcessRegistration)
                or (
                    self.staged.runtime is not None
                    and (
                        runtime is None
                        or runtime.kind is not ResourceKind.LOCAL_RUNTIME_DOMAIN
                    )
                )
            ):
                raise ValueError("staged journal roles are incoherent")
        return self

    def staged_header(self) -> StagedRecoveryHeader | None:
        scope = self.staged
        if scope is None:
            return None
        if self.directory is None or self.claim is None:
            raise ValueError("staged journal is not anchored")
        scope_key = scope_digest(self.owner)
        owners: list[ProcessIdentity] = [self.owner, *self.helpers]
        pending = False
        for entry in self.entries:
            if entry.state is ResourceState.CLOSED or (
                entry.resource_id != scope.fixture
                and entry.resource_id != scope.runtime
                and (scope.runtime is None or entry.parent_resource_id != scope.runtime)
            ):
                continue
            registration = entry.registration
            if isinstance(registration, LocalRuntimeRegistration):
                registration = registration.runner
            if isinstance(registration, ProcessRegistration):
                owners.append(registration.process)
            elif entry.acquisition_id is not None:
                pending = True
        if any(scope_digest(identity) != scope_key for identity in owners):
            raise ValueError("staged process scope differs from its parent")
        return StagedRecoveryHeader(
            invocation=bytes.fromhex(self.invocation_id),
            generation=self.generation,
            revision=self.revision,
            directory=saved_digest(self.directory),
            claim=saved_digest(self.claim),
            scope=scope_key,
            owners=tuple((identity.pid, saved_digest(identity)) for identity in owners),
            pending=pending,
        )

    def header_bytes(self) -> bytes:
        header = self.staged_header()
        return b"" if header is None else header.encode()

    def encoded_size(self) -> int:
        header = self.header_bytes()
        return len(self.model_dump_json().encode()) + (
            STAGED_ENVELOPE_BYTES + len(header) if header else 0
        )
