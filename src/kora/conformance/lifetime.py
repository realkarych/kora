import asyncio
import os
import signal
import sys
import threading
from collections.abc import Callable, Coroutine, Generator
from contextlib import contextmanager, nullcontext
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeAlias, TypeVar, cast

from pydantic import TypeAdapter, ValidationError

from kora.conformance.controllers import (
    HELPER_ORIGIN_BYTES,
    CleanupPermit,
    HelperInventory,
    HelperOrigin,
    MutationOwner,
    duration_ns,
)
from kora.conformance.diagnostics import FinalRemovalObservation, LifetimeDiagnostics
from kora.conformance.io_helper import (
    CreateTreeMutation,
    FenceRuntimeMutation,
    HelperError,
    InstalledIOHelperLauncher,
    IOHelperLauncher,
    OpenTreeMutation,
    RemoveTreeMutation,
    StagedRecoveryRefused,
)
from kora.conformance.journal import (
    STAGED_EARLY_BYTES,
    STAGED_OWNER,
    JournalEntry,
    JournalSnapshot,
    StagedJournalScope,
)
from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_ATTEMPT,
    PI_READ_STAGE_ENV,
    PI_SUITE_ATTEMPTS,
    PI_SUITE_CONTROL_BYTES,
    PI_TEXT_ATTEMPTS,
    PiReadBootstrap,
    PiReadInputs,
    PiReadIntent,
    PiReadRole,
)
from kora.protocols.common import BoundaryModel
from kora.protocols.identity import ProcessIdentity
from kora.protocols.lifetime import (
    Acquisition,
    ActivationAcknowledgement,
    ActivationResult,
    BorrowedServiceRegistration,
    BorrowedServiceRequest,
    CleanupOutcome,
    CleanupReference,
    ClosureReport,
    LifetimeLimits,
    LifetimeReason,
    LocalRuntimeBinding,
    LocalRuntimeLaunch,
    LocalRuntimeRegistration,
    OperationId,
    OriginalOutcome,
    ProcessLaunch,
    ProcessRegistration,
    Reservation,
    ReservationRequest,
    ReservationToken,
    ResourceId,
    ResourceKind,
    ResourceObservation,
    ResourceState,
    TemporaryTreeRegistration,
    TemporaryTreeRequest,
    new_operation_id,
)
from kora.protocols.time import Clock, SystemClock
from kora.runner.channels import BoundedChannel, ChannelError, cancel_task, wait_future
from kora.runner.child_wait import ChildWatch, DirectChildProbe
from kora.runner.filesystem import DirectoryAnchor, DirectoryIdentity, FilesystemError
from kora.runner.gate import ExecutionConfig
from kora.runner.identity import IdentityReader, IdentityState, NativeIdentityReader
from kora.runner.processes import (
    ExitAnchor,
    GatedProcess,
    ProcessCondition,
    ProcessError,
    ProcessObservation,
    RecoveredProcess,
    complete_identity,
    start_gated,
)

if TYPE_CHECKING:
    from kora.conformance.local_runtime import LocalSupervisor

Request: TypeAlias = (
    ProcessLaunch | LocalRuntimeLaunch | TemporaryTreeRequest | BorrowedServiceRequest
)
Result: TypeAlias = Reservation | Acquisition | ActivationAcknowledgement
OPERATION_ID: TypeAdapter[OperationId] = TypeAdapter(OperationId)
CLOSURE_REPORT_BYTES: int = 16384
STAGED_PI_LEAF_REPORT_BYTES: int = 1024
JOURNAL_PUBLISHER_IDENTITY_BYTES: int = 1652
CLOSURE_CONTROL_BYTES: int = CLOSURE_REPORT_BYTES + 2048
CLEANUP_DRIVER_BYTES: int = 4096
MEMBER_CONTROL_BYTES: int = 2048
RECOVERY_ATTEMPT_BYTES: int = 4096
OwnedResult = TypeVar("OwnedResult")


def request_size(request: BoundaryModel | None) -> tuple[bool, int]:
    if request is None:
        return False, 0
    launch = request.launch if isinstance(request, LocalRuntimeLaunch) else request
    execution = isinstance(launch, ProcessLaunch)
    size = (
        len(ExecutionConfig.from_launch(launch).encode()[1])
        if isinstance(launch, ProcessLaunch)
        else len(request.model_dump_json().encode())
    )
    return execution, size


def consume_failure(future: asyncio.Future[OwnedResult]) -> None:
    if not future.cancelled():
        future.exception()


def closure_future() -> asyncio.Future[ClosureReport]:
    future: asyncio.Future[ClosureReport] = asyncio.get_running_loop().create_future()
    future.add_done_callback(consume_failure)
    return future


@dataclass
class CleanupControl:
    result: asyncio.Future[ClosureReport] = field(default_factory=closure_future)
    start: int | None = None
    cooperative: int = 0
    term: int = 0
    killed: int = 0
    final: int = 0
    selected: set[str] = field(default_factory=set[str])
    published: bool = False
    failed: bool = False
    removing_root: bool = False
    final_removal: FinalRemovalObservation | None = None
    terminal_join: bool = False


@dataclass
class CleanupEffect:
    task: asyncio.Task[None]
    control: CleanupControl
    permit: CleanupPermit


@dataclass(frozen=True)
class PiSettlementPublication:
    runtime_id: ResourceId
    selected: frozenset[ResourceId]
    task: asyncio.Task[object]
    finished: asyncio.Future[None]
    journal_bytes: int


@dataclass(eq=False)
class OrdinarySlot:
    wire: bool
    task: asyncio.Task[Result] | None = None


class LifetimeError(Exception):
    def __init__(self, reason: LifetimeReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


class _PiProgressStopped(LifetimeError):
    pass


async def owned_result(task: asyncio.Task[OwnedResult]) -> OwnedResult:
    if not task.done():
        await asyncio.wait((task,))
    if task.cancelled():
        raise asyncio.CancelledError
    error = task.exception()
    if isinstance(error, LifetimeError):
        raise LifetimeError(error.reason)
    return task.result()


@dataclass
class ResourceRecord:
    entry: JournalEntry
    token: ReservationToken
    process: GatedProcess | None = None
    recovered: RecoveredProcess | None = None
    directory: DirectoryAnchor | None = None
    acquisition: Acquisition | None = None
    dependency: ResourceId | None = None
    fenced: bool = False
    observed_live_processes: int = 0
    observed_remaining_pipes: int = 0
    cleanup: CleanupControl | None = None
    signalled: int = 0
    member_capacity: int = 0
    runtime_binding: LocalRuntimeBinding | None = None
    registry_identity: DirectoryIdentity | None = None
    registry_fenced: bool = False
    supervisor: "LocalSupervisor | None" = None
    supervision: asyncio.Task[None] | None = None
    collected: ExitAnchor | None = None
    pi_sdk: ResourceId | None = None
    pi_role: PiReadRole | None = None
    pi_closed_revision: int | None = None


@dataclass
class RecordedOperation:
    request: BoundaryModel
    task: asyncio.Task[Result]
    resource_id: ResourceId | None


@dataclass(frozen=True)
class LifetimeInventory:
    resources: int
    pending_operations: int
    retained_processes: int
    retained_trees: int
    endpoint_count: int
    control_bytes: int
    execution_bytes: int
    ordinary_owners: int
    cleanup_driver_tasks: int
    cleanup_effect_tasks: int
    closure_results: int
    member_capacity: int
    pending_process_readiness: int
    helpers: HelperInventory


class ParentLifetime:
    def __init__(
        self,
        *,
        limits: LifetimeLimits | None = None,
        clock: Clock | None = None,
        identities: IdentityReader | None = None,
        identity_source: Callable[[], str] = new_operation_id,
        launcher: IOHelperLauncher | None = None,
        child_probe: DirectChildProbe | None = None,
        child_watch: Callable[[int], ChildWatch] | None = None,
        recovery: CleanupReference | None = None,
        await_command_outcome: bool = False,
        pi_stage: PiReadInputs | None = None,
        pi_text_sequence: bool = False,
        staged_recovery: bool = False,
        pi_suite: bool = False,
    ) -> None:
        self.limits = limits if limits is not None else LifetimeLimits()
        self.clock = clock if clock is not None else SystemClock()
        self.identities = (
            identities
            if identities is not None
            else NativeIdentityReader(clock=self.clock)
        )
        self._child_probe = child_probe
        self._child_watch = child_watch
        observed = self.identities.read(os.getpid())
        if (
            observed.state is not IdentityState.PRESENT
            or observed.process is None
            or not complete_identity(observed.process.identity)
        ):
            raise LifetimeError(LifetimeReason.IDENTITY_UNKNOWN)
        self.owner = observed.process.identity
        self.identity_source = identity_source
        self.invocation_id = (
            identity_source() if recovery is None else recovery.invocation_id
        )
        self.generation = 1
        self.revision = 1
        self.original_outcome = OriginalOutcome.COMPLETE
        self._await_command_outcome = await_command_outcome
        self.pi_stage = pi_stage
        self._staged_recovery = staged_recovery
        self._staged_scope: StagedJournalScope | None = None
        self._pi_attempts = PI_TEXT_ATTEMPTS if pi_text_sequence else (PI_READ_ATTEMPT,)
        if pi_suite:
            self._pi_attempts = PI_SUITE_ATTEMPTS
            self._staged_recovery = True
        self._pi_leased: list[ResourceId] = []
        self._pi_waiting: ResourceId | None = None
        self._pi_stage_stopped = asyncio.Event()
        self._pi_publication: PiSettlementPublication | None = None
        self._unconfirmed_pi_journal_bytes = 0
        self._command_outcome_pending = await_command_outcome
        self.admission_open = True
        self.bootstrap_succeeded = False
        self.records: dict[ResourceId, ResourceRecord] = {}
        self.operations: dict[tuple[str, str], RecordedOperation] = {}
        self.ordinary_slots: set[OrdinarySlot] = set()
        self.closures: dict[ResourceId | None, asyncio.Future[ClosureReport]] = {}
        self.control_bytes = (
            CLOSURE_CONTROL_BYTES
            + CLEANUP_DRIVER_BYTES
            + (self.limits.max_outstanding_operations + 1) * HELPER_ORIGIN_BYTES
        )
        if recovery is not None:
            self.control_bytes += RECOVERY_ATTEMPT_BYTES
        if self._staged_recovery:
            self.control_bytes += STAGED_EARLY_BYTES
        if pi_suite:
            self.control_bytes += PI_SUITE_CONTROL_BYTES
        if self.control_bytes > self.limits.max_control_recovery_bytes:
            raise LifetimeError(LifetimeReason.CAPACITY_EXCEEDED)
        self._full_recovery_control = self.control_bytes
        if recovery is not None:
            self.control_bytes = RECOVERY_ATTEMPT_BYTES
        self.invocation_cleanup = CleanupControl()
        self.cleanup_changed = asyncio.Event()
        self.cleanup_effect: CleanupEffect | None = None
        self.bootstrap_finished: int | None = None
        self.execution_bytes = 0
        self.transport_control_bytes = 0
        self.transport_execution_bytes = 0
        self.direct_control_bytes = 0
        self.direct_execution_bytes = 0
        self.transport_pending = 0
        self.endpoint_count = 0
        self.closure_started = asyncio.Event()
        self.borrowed_scopes: dict[str, ResourceId] = {}
        self.mutations = MutationOwner(
            launcher if launcher is not None else InstalledIOHelperLauncher(),
            self.clock,
            self.limits,
            self.cleanup_changed,
        )
        self.diagnostics = LifetimeDiagnostics(self.invocation_id)
        self._bootstrap = asyncio.create_task(
            self._establish() if recovery is None else self._recover(recovery)
        )
        self._bootstrap.add_done_callback(consume_failure)
        self._bootstrap.add_done_callback(self._bootstrap_complete)
        self._cleanup_driver = asyncio.create_task(self._drive_cleanup())
        self._cleanup_driver.add_done_callback(self._driver_complete)

    def _driver_complete(self, task: asyncio.Task[None]) -> None:
        self._stop_cleanup_reap_waits(set())
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            for _, control in self._cleanup_controls():
                if control.start is not None and not control.result.done():
                    control.result.set_exception(error)

    def _bootstrap_complete(self, task: asyncio.Task[None]) -> None:
        self.bootstrap_finished = self.clock.monotonic_ns()
        self.cleanup_changed.set()

    def deadline(self) -> int:
        admission = CALL_ADMISSION.get()
        if admission is not None and admission.owner is self:
            return admission.deadline
        return self.clock.monotonic_ns() + duration_ns(self.limits.acquisition_seconds)

    async def _establish(self) -> None:
        await self.mutations.bootstrap(self.snapshot(), self.deadline())
        self.bootstrap_succeeded = True
        self.diagnostics.emit("started", LifetimeReason.COMPLETE, 0)

    async def _recover(self, reference: CleanupReference) -> None:
        self.admission_open = False
        deadline = self.deadline()
        snapshot = await self.mutations.recover(reference, self.owner, deadline)
        self.control_bytes = self._full_recovery_control
        self._staged_scope = snapshot.staged
        self.generation = snapshot.generation
        self.revision = snapshot.revision
        self.original_outcome = snapshot.original_outcome
        for entry in snapshot.entries:
            token = ReservationToken(
                invocation_id=self.invocation_id,
                resource_id=entry.resource_id,
                owner=self.owner,
                generation=self.generation,
            )
            record = ResourceRecord(entry, token, fenced=True)
            self.records[entry.resource_id] = record
        if (
            self.control_bytes
            + self.mutations.inventory().journal_bytes
            + len(self.records) * CLOSURE_CONTROL_BYTES
            > self.limits.max_control_recovery_bytes
        ):
            raise self._refuse(LifetimeReason.CAPACITY_EXCEEDED)
        for record in self.records.values():
            self._reserve_cleanup_control()
            record.cleanup = CleanupControl()
        for record in self.records.values():
            entry = record.entry
            if entry.state is ResourceState.CLOSED:
                continue
            registration = entry.registration
            if isinstance(registration, LocalRuntimeRegistration):
                record.runtime_binding = registration.binding
                registration = registration.runner
            if isinstance(registration, ProcessRegistration):
                record.member_capacity = self._reserve_process_members()
                record.recovered = RecoveredProcess(
                    registration,
                    self.clock,
                    self.identities,
                    max_members=record.member_capacity,
                )
            elif isinstance(entry.registration, BorrowedServiceRegistration):
                record.dependency = entry.registration.connection_scope
        for record in self.records.values():
            entry = record.entry
            if entry.state is ResourceState.CLOSED or entry.registration is None:
                if (
                    entry.state is not ResourceState.RESERVED
                    and entry.state is not ResourceState.CLOSED
                ):
                    raise LifetimeError(LifetimeReason.EFFECT_UNSETTLED)
                continue
            if isinstance(entry.registration, TemporaryTreeRegistration):
                registration = entry.registration
                parent = (
                    self.mutations.directory
                    if entry.parent_resource_id is None
                    else self.records[entry.parent_resource_id].directory
                )
                if parent is None:
                    raise LifetimeError(LifetimeReason.IDENTITY_UNKNOWN)
                identity = DirectoryIdentity(
                    name=registration.name,
                    device=registration.device,
                    inode=registration.inode,
                    owner_uid=registration.owner_uid,
                )
                result = await self.mutations.perform(
                    OpenTreeMutation(directory=parent.identity, target=identity),
                    parent,
                    deadline,
                )
                record.directory = self.mutations.take_directory(result)
        self.bootstrap_succeeded = True
        self.diagnostics.emit("recovery", LifetimeReason.COMPLETE, len(self.records))

    async def ready(self) -> None:
        try:
            await owned_result(self._bootstrap)
        except StagedRecoveryRefused as refused:
            if any(not helper.closed for helper in self.mutations.helpers):
                await self.close(None)
            else:
                await cancel_task(self._cleanup_driver)
            self.diagnostics.emit("refused", refused.reason, len(self.records))
            raise
        except (
            HelperError,
            ChannelError,
            ProcessError,
            FilesystemError,
            OSError,
        ) as error:
            self.admission_open = False
            raise LifetimeError(LifetimeReason.JOURNAL_UNAVAILABLE) from error

    async def _ready_deadline(self, deadline: int) -> None:
        if self.clock.monotonic_ns() >= deadline:
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
        if not self._bootstrap.done():
            timeout = asyncio.create_task(self.clock.sleep_until(deadline))
            try:
                await asyncio.wait(
                    (self._bootstrap, timeout), return_when=asyncio.FIRST_COMPLETED
                )
                if not self._bootstrap.done() or self.clock.monotonic_ns() >= deadline:
                    raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
            finally:
                await cancel_task(timeout)
        await self.ready()

    def admit_ordinary(self, *, wire: bool) -> OrdinarySlot:
        if len(self.ordinary_slots) >= self.limits.max_outstanding_operations:
            raise self._refuse(LifetimeReason.CAPACITY_EXCEEDED)
        slot = OrdinarySlot(wire)
        self.ordinary_slots.add(slot)
        return slot

    def release_wire(self, slot: OrdinarySlot) -> None:
        slot.wire = False
        self._release_slot(slot)

    def _release_slot(self, slot: OrdinarySlot) -> None:
        if not slot.wire and (slot.task is None or slot.task.done()):
            self.ordinary_slots.discard(slot)

    @property
    def input_control_bytes(self) -> int:
        return self.transport_control_bytes + self.direct_control_bytes

    @property
    def charged_journal_bytes(self) -> int:
        publication = self._pi_publication
        return max(
            self.mutations.inventory().journal_bytes,
            self._unconfirmed_pi_journal_bytes,
            0 if publication is None else publication.journal_bytes,
        )

    @property
    def input_execution_bytes(self) -> int:
        return self.transport_execution_bytes + self.direct_execution_bytes

    def _reserve_direct_input(self, request: BoundaryModel | None) -> "RequestInput":
        execution, size = request_size(request)
        control = 0 if execution else size
        execution_bytes = size if execution else 0
        if (
            self.control_bytes
            + self.input_control_bytes
            + self.charged_journal_bytes
            + control
            > self.limits.max_control_recovery_bytes
            or self.execution_bytes + self.input_execution_bytes + execution_bytes
            > self.limits.max_execution_snapshot_bytes
        ):
            raise self._refuse(LifetimeReason.CAPACITY_EXCEEDED)
        self.direct_control_bytes += control
        self.direct_execution_bytes += execution_bytes
        return RequestInput(self, None, control, execution_bytes)

    @contextmanager
    def _ordinary_call(
        self, deadline: int, request: BoundaryModel | None = None
    ) -> Generator[OrdinarySlot]:
        admission = CALL_ADMISSION.get()
        inherited = admission is not None and admission.owner is self
        slot = (
            admission.slot
            if inherited and admission is not None
            else self.admit_ordinary(wire=False)
        )
        charge = None
        token = None
        try:
            if not inherited:
                charge = self._reserve_direct_input(request)
                token = CALL_ADMISSION.set(CallAdmission(self, slot, deadline, charge))
            yield slot
        finally:
            if token is not None:
                CALL_ADMISSION.reset(token)
            if charge is not None:
                charge.transfer()
            self._release_slot(slot)

    def snapshot(
        self, settling: dict[ResourceId, JournalEntry] | None = None
    ) -> JournalSnapshot:
        previous = self.mutations.snapshot
        replacements = {} if settling is None else settling
        return JournalSnapshot(
            format=1 if self._staged_scope is None else 2,
            invocation_id=self.invocation_id,
            owner=self.owner,
            generation=self.generation,
            revision=self.revision,
            admission_open=self.admission_open,
            original_outcome=self.original_outcome,
            claim=None if previous is None else previous.claim,
            root=None if previous is None else previous.root,
            directory=None if previous is None else previous.directory,
            ancestors=() if previous is None else previous.ancestors,
            entries=tuple(
                replacements[key]
                if key in replacements
                else self._journal_entry(record)
                for key, record in self.records.items()
            ),
            pending_effects=self._pending_effects(),
            staged=self._staged_scope,
        )

    @staticmethod
    def _closed_pi_entry(record: ResourceRecord, revision: int) -> JournalEntry:
        return JournalEntry.model_validate(
            {
                **record.entry.model_dump(),
                "state": ResourceState.CLOSED,
                "reason": LifetimeReason.COMPLETE,
                "revision": revision,
            }
        )

    def _journal_entry(self, record: ResourceRecord) -> JournalEntry:
        revision = record.pi_closed_revision
        if revision is None or record.entry.state is ResourceState.CLOSED:
            return record.entry
        return self._closed_pi_entry(record, revision)

    def _pending_effects(self) -> tuple[OperationId, ...]:
        return tuple(
            entry.acquisition_id
            for entry in (record.entry for record in self.records.values())
            if entry.acquisition_id is not None
            and entry.registration is None
            and entry.state is not ResourceState.CLOSED
        )

    def _admit_effect(self) -> None:
        if len(self._pending_effects()) >= self.limits.max_outstanding_operations:
            raise self._refuse(LifetimeReason.CAPACITY_EXCEEDED)

    async def _persist(self, deadline: int) -> None:
        try:
            while self._pi_publication is not None:
                await wait_future(self._pi_publication.finished, deadline, self.clock)
        except ChannelError as error:
            self.admission_open = False
            raise LifetimeError(LifetimeReason.JOURNAL_UNAVAILABLE) from error
        if self._unconfirmed_pi_journal_bytes:
            raise self._refuse(LifetimeReason.JOURNAL_UNAVAILABLE)
        self.revision += 1
        await self._publish_journal(self.snapshot(), deadline)

    async def _publish_journal(
        self, snapshot: JournalSnapshot, deadline: int, *, publisher_bytes: int = 0
    ) -> None:
        self._require_journal_capacity(self._journal_charge(snapshot, publisher_bytes))
        try:
            await self.mutations.publish(snapshot, deadline)
        except (
            HelperError,
            ChannelError,
            ProcessError,
            FilesystemError,
            OSError,
        ) as error:
            self.admission_open = False
            raise LifetimeError(LifetimeReason.JOURNAL_UNAVAILABLE) from error

    @staticmethod
    def _journal_charge(snapshot: JournalSnapshot, publisher_bytes: int) -> int:
        if snapshot.staged is not None:
            publisher_bytes = JOURNAL_PUBLISHER_IDENTITY_BYTES + STAGED_OWNER.size
        return snapshot.encoded_size() + publisher_bytes

    def _require_journal_capacity(self, journal_bytes: int) -> None:
        if (
            journal_bytes + self.control_bytes + self.input_control_bytes
            > self.limits.max_control_recovery_bytes
        ):
            self.admission_open = False
            raise self._refuse(LifetimeReason.CAPACITY_EXCEEDED)

    def _refuse(self, reason: LifetimeReason) -> LifetimeError:
        self.diagnostics.emit("refused", reason, len(self.records))
        return LifetimeError(reason)

    def _record(self, token: ReservationToken) -> ResourceRecord:
        record = self.records.get(token.resource_id)
        if record is None or record.token != token:
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
        return record

    def _admit(self, record: ResourceRecord | None = None) -> None:
        if not self.admission_open or (record is not None and record.fenced):
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)

    def _operation(
        self,
        key: tuple[str, str],
        request: BoundaryModel,
        resource_id: ResourceId | None,
        coroutine: Coroutine[object, object, Result],
        slot: OrdinarySlot | None = None,
    ) -> asyncio.Task[Result]:
        admission = CALL_ADMISSION.get()
        if slot is None and admission is not None and admission.owner is self:
            slot = admission.slot
        existing = self.operations.get(key)
        if existing is not None:
            coroutine.close()
            if existing.request != request:
                raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
            return existing.task
        if (
            admission is not None
            and admission.owner is self
            and admission.input_charge is not None
        ):
            admission.input_charge.transfer()
        execution, size = request_size(request)
        if (
            self.execution_bytes + self.input_execution_bytes + size
            > self.limits.max_execution_snapshot_bytes
            if execution
            else self.control_bytes
            + self.input_control_bytes
            + self.charged_journal_bytes
            + size
            > self.limits.max_control_recovery_bytes
        ):
            coroutine.close()
            raise self._refuse(LifetimeReason.CAPACITY_EXCEEDED)
        try:
            admitted = self.admit_ordinary(wire=False) if slot is None else slot
        except LifetimeError:
            coroutine.close()
            raise
        if admitted not in self.ordinary_slots or admitted.task is not None:
            coroutine.close()
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
        if execution:
            self.execution_bytes += size
        else:
            self.control_bytes += size
        task = asyncio.create_task(self._run_operation(coroutine))
        admitted.task = task
        task.add_done_callback(consume_failure)
        task.add_done_callback(self._operation_complete)
        self.operations[key] = RecordedOperation(request, task, resource_id)
        return task

    def _operation_complete(self, task: asyncio.Task[Result]) -> None:
        for slot in tuple(self.ordinary_slots):
            if slot.task is task:
                self._release_slot(slot)
        self.cleanup_changed.set()

    def _reserve_cleanup_control(self) -> None:
        if (
            self.control_bytes
            + self.input_control_bytes
            + self.charged_journal_bytes
            + CLOSURE_CONTROL_BYTES
            > self.limits.max_control_recovery_bytes
        ):
            raise self._refuse(LifetimeReason.CAPACITY_EXCEEDED)
        self.control_bytes += CLOSURE_CONTROL_BYTES

    def _reserve_process_members(self) -> int:
        available = (
            self.limits.max_control_recovery_bytes
            - self.control_bytes
            - self.input_control_bytes
            - self.charged_journal_bytes
            - self.limits.max_control_frame_bytes
            - CLOSURE_CONTROL_BYTES
        )
        capacity = min(
            65536,
            available
            // ((self.limits.max_outstanding_operations + 1) * MEMBER_CONTROL_BYTES),
        )
        if capacity < 1:
            raise self._refuse(LifetimeReason.CAPACITY_EXCEEDED)
        self.control_bytes += capacity * MEMBER_CONTROL_BYTES
        return capacity

    async def _run_operation(
        self, coroutine: Coroutine[object, object, Result]
    ) -> Result:
        try:
            return await coroutine
        except (
            HelperError,
            ChannelError,
            ProcessError,
            FilesystemError,
            OSError,
        ) as error:
            raise self._refuse(LifetimeReason.ACQUISITION_FAILED) from error

    async def reserve(self, request: ReservationRequest) -> Reservation:
        deadline = self.deadline()
        with self._ordinary_call(deadline, request) as slot:
            return await self._reserve_call(request, deadline, slot)

    async def _reserve_call(
        self,
        request: ReservationRequest,
        deadline: int,
        slot: OrdinarySlot | None = None,
    ) -> Reservation:
        await self._ready_deadline(deadline)
        task = self._operation(
            ("reserve", request.operation_id),
            request,
            request.parent_resource_id,
            self._reserve(request, deadline),
            slot,
        )
        return cast(Reservation, await owned_result(task))

    async def _reserve(self, request: ReservationRequest, deadline: int) -> Result:
        self._admit()
        binding = request.runtime_binding
        if len(self.records) >= self.limits.max_resource_records:
            raise self._refuse(LifetimeReason.CAPACITY_EXCEEDED)
        if request.parent_resource_id is not None:
            parent = self.records.get(request.parent_resource_id)
            if parent is None:
                raise self._refuse(LifetimeReason.IDENTITY_UNKNOWN)
            self._admit(parent)
        if binding is not None and (
            request.parent_resource_id != binding.state_root_resource_id
            or self.records[binding.state_root_resource_id].directory is None
            or self.records[binding.state_root_resource_id].entry.state
            is not ResourceState.ACTIVE
            or any(
                record.runtime_binding is not None
                and record.runtime_binding.state_root_resource_id
                == binding.state_root_resource_id
                and record.runtime_binding.attempt_id == binding.attempt_id
                for record in self.records.values()
            )
        ):
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
        resource_id = self.identity_source()
        if resource_id == self.invocation_id or resource_id in self.records:
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
        token = ReservationToken(
            invocation_id=self.invocation_id,
            resource_id=resource_id,
            owner=self.owner,
            generation=self.generation,
        )
        entry = JournalEntry(
            resource_id=resource_id,
            parent_resource_id=request.parent_resource_id,
            kind=request.kind,
            state=ResourceState.RESERVED,
            revision=self.revision + 1,
        )
        self._reserve_cleanup_control()
        record = ResourceRecord(
            entry, token, cleanup=CleanupControl(), runtime_binding=binding
        )
        self.records[resource_id] = record
        await self._persist(deadline)
        return Reservation(
            token=token,
            kind=request.kind,
            revision=entry.revision,
            state=ResourceState.RESERVED,
        )

    async def acquire(
        self, token: ReservationToken, operation_id: OperationId, request: Request
    ) -> Acquisition:
        deadline = self.deadline()
        with self._ordinary_call(deadline, request) as slot:
            return await self._acquire_call(
                token, operation_id, request, deadline, slot
            )

    async def _acquire_call(
        self,
        token: ReservationToken,
        operation_id: OperationId,
        request: Request,
        deadline: int,
        slot: OrdinarySlot | None = None,
    ) -> Acquisition:
        await self._ready_deadline(deadline)
        operation_id = OPERATION_ID.validate_python(operation_id)
        record = self._record(token)
        task = self._operation(
            ("acquire", operation_id),
            request,
            token.resource_id,
            self._acquire(record, operation_id, request, deadline),
            slot,
        )
        existing = self.operations[("acquire", operation_id)]
        if existing.resource_id != token.resource_id:
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
        return cast(Acquisition, await owned_result(task))

    def staged_pi_attempts_registered(self) -> bool:
        return len(self._pi_leased) == len(self._pi_attempts) and all(
            self.records[resource].pi_sdk is not None for resource in self._pi_leased
        )

    def enroll_staged_fixture(self, resource: ResourceId) -> None:
        if self._staged_recovery:
            if self.pi_stage is None or self._staged_scope is not None:
                raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
            self._staged_scope = StagedJournalScope(fixture=resource, runtime=None)

    def _require_pi_launch_route(self, attempt_id: str, *, staged: bool) -> None:
        if self.pi_stage is not None and attempt_id in self._pi_attempts and not staged:
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)

    async def _lease_pi_stage(
        self, record: ResourceRecord, binding: LocalRuntimeBinding, deadline: int
    ) -> PiReadBootstrap:
        inputs = self.pi_stage
        index = len(self._pi_leased)
        reservation = record.entry
        if self._pi_stage_stopped.is_set():
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
        if (
            inputs is None
            or self._pi_waiting is not None
            or index >= len(self._pi_attempts)
            or binding.attempt_id != self._pi_attempts[index]
        ):
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)

        if self._pi_leased:
            previous = self.records[self._pi_leased[-1]]
            previous_binding = previous.runtime_binding
            if (
                previous_binding is None
                or binding.state_root_resource_id
                == previous_binding.state_root_resource_id
                or previous.supervision is None
            ):
                raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
            self._pi_waiting = record.entry.resource_id
            try:
                await self._settle_pi_predecessor(previous, deadline)
            except _PiProgressStopped:
                raise self._refuse(LifetimeReason.EFFECT_UNSETTLED) from None
            except (
                ChannelError,
                FilesystemError,
                HelperError,
                LifetimeError,
                OSError,
                ProcessError,
            ):
                self._abandon_pi_progression()
                raise self._refuse(LifetimeReason.EFFECT_UNSETTLED) from None
            except asyncio.CancelledError:
                self._abandon_pi_progression()
                raise
            finally:
                self._pi_waiting = None
        self._admit(record)
        if record.entry is not reservation:
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
        if self.clock.monotonic_ns() >= deadline:
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
        scope = self._staged_scope
        fixture: ProcessIdentity | None = None
        if self._pi_attempts == PI_SUITE_ATTEMPTS:
            child = None if scope is None else self.records[scope.fixture]
            if (
                child is None
                or child.fenced
                or child.entry.state is not ResourceState.ACTIVE
                or not isinstance(child.entry.registration, ProcessRegistration)
            ):
                raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
            fixture = child.entry.registration.process
        if scope is not None:
            self._staged_scope = StagedJournalScope(
                fixture=scope.fixture, runtime=record.entry.resource_id
            )
        self._pi_leased.append(record.entry.resource_id)
        return PiReadBootstrap(
            inputs=inputs,
            binding=binding,
            invocation=self.invocation_id,
            cutoff_ns=deadline,
            fixture=fixture,
        )

    def _abandon_pi_progression(self) -> None:
        self.retain_unverified_resources()
        self.request_close(None)

    def _require_pi_progress(self, deadline: int) -> None:
        if self._pi_stage_stopped.is_set():
            raise _PiProgressStopped(LifetimeReason.EFFECT_UNSETTLED)
        self._admit()
        if self.clock.monotonic_ns() >= deadline:
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)

    async def _wait_pi_progress(
        self,
        pending: set[asyncio.Future[None] | asyncio.Task[Result]],
        deadline: int,
    ) -> None:
        self._require_pi_progress(deadline)
        if not pending:
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
        stopped = asyncio.create_task(self._pi_stage_stopped.wait())
        timeout = asyncio.create_task(self.clock.sleep_until(deadline))
        try:
            await asyncio.wait(
                (*pending, stopped, timeout), return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            await cancel_task(stopped)
            await cancel_task(timeout)
        self._require_pi_progress(deadline)

    async def _settle_pi_predecessor(
        self, record: ResourceRecord, deadline: int
    ) -> None:
        binding = record.runtime_binding
        registration = record.entry.registration
        process = record.process
        supervisor = record.supervisor
        supervision = record.supervision
        if (
            binding is None
            or not isinstance(registration, LocalRuntimeRegistration)
            or process is None
            or supervisor is None
            or supervision is None
        ):
            raise self._refuse(LifetimeReason.IDENTITY_UNKNOWN)
        if not supervision.done():
            await self._wait_pi_progress({supervision}, deadline)
        if not supervisor.confirmed or record.pi_sdk is None:
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)

        selected = self._selected(binding.state_root_resource_id)
        records = [owned for key, owned in self.records.items() if key in selected]
        self._fence(selected)
        await self._fence_runtime_registry(record, registration, deadline)
        reapable = asyncio.create_task(process.settle(deadline))
        reapable.add_done_callback(consume_failure)
        try:
            await self._wait_pi_progress({reapable}, deadline)
            reapable.result()
        finally:
            if not reapable.done():
                await cancel_task(reapable)
        while self.clock.monotonic_ns() < deadline:
            self._require_pi_progress(deadline)
            pending = self._cleanup_pending(selected)
            settled = self._cleanup_processes(records, deadline, release=not pending)
            if settled and not pending:
                scope = self._settled_pi_domain(record)
                if not scope:
                    raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
                await self._persist_pi_settlement(record, scope, deadline)
                self._require_pi_progress(deadline)
                self._credit_pi_settlement(scope)
                if self._pi_attempts == PI_SUITE_ATTEMPTS and process.returncode != 0:
                    raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
                return
            waiters: set[asyncio.Future[None] | asyncio.Task[Result]] = set(
                self._process_waiters(selected)
            )
            waiters.update(
                operation.task
                for operation in self.operations.values()
                if not operation.task.done()
                and (operation.resource_id is None or operation.resource_id in selected)
            )
            await self._wait_pi_progress(waiters, deadline)
        raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)

    def _settled_pi_domain(self, runtime: ResourceRecord) -> tuple[ResourceRecord, ...]:
        registration = runtime.entry.registration
        supervisor = runtime.supervisor
        process = runtime.process
        if (
            not isinstance(registration, LocalRuntimeRegistration)
            or supervisor is None
            or process is None
            or not process.closed
            or process.returncode is None
            or not runtime.fenced
            or not runtime.registry_fenced
            or runtime.entry.state is ResourceState.UNKNOWN
            or not supervisor.confirmed
            or supervisor.channel is None
            or not supervisor.channel.closed
            or supervisor.channel.close_failed
            or supervisor.stage is None
            or supervisor.stage.invocation != self.invocation_id
            or supervisor.stage.binding != registration.binding
            or runtime.runtime_binding != registration.binding
        ):
            return ()
        selected = self._selected(runtime.entry.resource_id)
        if self._cleanup_pending(selected):
            return ()
        leaves = {
            key: self.records[key]
            for key in selected
            if key != runtime.entry.resource_id
        }
        roles: set[PiReadRole] = set()
        for key, leaf in leaves.items():
            role = leaf.pi_role
            if (
                role is None
                or role in roles
                or (role == "sdk" and key != runtime.pi_sdk)
                or leaf.entry.parent_resource_id != runtime.entry.resource_id
                or not isinstance(leaf.entry.registration, ProcessRegistration)
                or leaf.entry.state is ResourceState.UNKNOWN
                or not leaf.fenced
                or leaf.recovered is None
                or not leaf.recovered.closed
                or leaf.collected is None
                or not leaf.collected.reaped
            ):
                return ()
            roles.add(role)
        return (
            (runtime, *leaves.values()) if roles == set(supervisor.stage.roles) else ()
        )

    async def _persist_pi_settlement(
        self, runtime: ResourceRecord, scope: tuple[ResourceRecord, ...], deadline: int
    ) -> None:
        task = asyncio.current_task()
        if task is None or self._pi_publication is not None:
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
        if self._unconfirmed_pi_journal_bytes:
            raise self._refuse(LifetimeReason.JOURNAL_UNAVAILABLE)
        self.revision += 1
        revision = self.revision
        settled = {
            record.entry.resource_id: (
                record.entry
                if record.entry.state is ResourceState.CLOSED
                else self._closed_pi_entry(record, revision)
            )
            for record in scope
        }
        snapshot = self.snapshot(settled)
        journal_bytes = self._journal_charge(snapshot, JOURNAL_PUBLISHER_IDENTITY_BYTES)
        self._require_journal_capacity(journal_bytes)
        publication = PiSettlementPublication(
            runtime.entry.resource_id,
            frozenset(settled),
            task,
            asyncio.get_running_loop().create_future(),
            journal_bytes,
        )
        self._pi_publication = publication
        acknowledged = False
        try:
            await self._publish_journal(
                snapshot,
                deadline,
                publisher_bytes=JOURNAL_PUBLISHER_IDENTITY_BYTES,
            )
            saved = self.mutations.snapshot
            if (
                saved is None
                or saved.revision != revision
                or {
                    entry.resource_id: entry
                    for entry in saved.entries
                    if entry.resource_id in settled
                }
                != settled
            ):
                self.admission_open = False
                raise self._refuse(LifetimeReason.JOURNAL_UNAVAILABLE)
            for record in scope:
                record.pi_closed_revision = settled[record.entry.resource_id].revision
            acknowledged = True
        finally:
            if not acknowledged:
                self.admission_open = False
                self._unconfirmed_pi_journal_bytes = journal_bytes
            self._pi_publication = None
            publication.finished.set_result(None)
            self.cleanup_changed.set()

    def _credit_pi_settlement(self, scope: tuple[ResourceRecord, ...]) -> None:
        if any(record.entry.state is ResourceState.UNKNOWN for record in scope):
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
        for record in scope:
            members = record.member_capacity
            if members == 0:
                continue
            record.member_capacity = 0
            self.control_bytes -= members * MEMBER_CONTROL_BYTES
            if record.pi_role is None:
                continue
            resource = record.entry.resource_id
            control = record.cleanup
            if (
                self._selected(resource) == {resource}
                and control is not None
                and (control.start is None or control.selected == {resource})
            ):
                self.control_bytes -= CLOSURE_REPORT_BYTES - STAGED_PI_LEAF_REPORT_BYTES

    async def _acquire(
        self, record: ResourceRecord, operation_id: str, request: Request, deadline: int
    ) -> Result:
        self._admit(record)
        if (
            record.entry.state is not ResourceState.RESERVED
            or request.kind != record.entry.kind
        ):
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
        directory: DirectoryAnchor | None = None
        registry: DirectoryIdentity | None = None
        stage: PiReadBootstrap | None = None
        launch = request.launch if isinstance(request, LocalRuntimeLaunch) else request
        if isinstance(launch, ProcessLaunch):
            working = self.records.get(launch.working_directory_resource_id)
            if working is None or working.directory is None:
                raise self._refuse(LifetimeReason.IDENTITY_UNKNOWN)
            self._admit(working)
            record.dependency = working.entry.resource_id
            directory = working.directory
            if isinstance(request, LocalRuntimeLaunch):
                from kora.conformance.local_runtime import verified_registry

                staged = any(
                    item.name == PI_READ_STAGE_ENV for item in launch.environment
                )
                self._require_pi_launch_route(request.binding.attempt_id, staged=staged)
                registry = verified_registry(request, staged=staged)
                if (
                    request.binding != record.runtime_binding
                    or registry is None
                    or registry.device != directory.identity.device
                    or registry.owner_uid != directory.identity.owner_uid
                ):
                    raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
                if staged:
                    stage = await self._lease_pi_stage(
                        record, request.binding, deadline
                    )
        elif isinstance(request, TemporaryTreeRequest):
            if request.parent_resource_id != record.entry.parent_resource_id:
                raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
            parent = (
                None
                if request.parent_resource_id is None
                else self.records.get(request.parent_resource_id)
            )
            directory = self.mutations.directory if parent is None else parent.directory
            if directory is None:
                raise self._refuse(LifetimeReason.IDENTITY_UNKNOWN)
        elif isinstance(request, BorrowedServiceRequest):
            scope = self.borrowed_scopes.get(request.service_reference)
            if (
                scope is None
                or scope != record.entry.parent_resource_id
                or self.records[scope].process is None
            ):
                raise self._refuse(LifetimeReason.IDENTITY_UNKNOWN)
            record.dependency = scope
        else:
            raise self._refuse(LifetimeReason.ACQUISITION_FAILED)
        self._admit_effect()
        record.entry = JournalEntry.model_validate(
            {
                **record.entry.model_dump(),
                **{
                    "state": ResourceState.ACQUIRING,
                    "revision": self.revision + 1,
                    "acquisition_id": operation_id,
                    "tree_name": record.entry.resource_id
                    if isinstance(request, TemporaryTreeRequest)
                    else None,
                },
            }
        )
        await self._persist(deadline)
        if record.fenced or not self.admission_open:
            record.entry = JournalEntry.model_validate(
                {**record.entry.model_dump(), **{"state": ResourceState.CLOSING}}
            )
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
        if isinstance(launch, ProcessLaunch) and directory is not None:
            if registry is not None:
                result = await self.mutations.perform(
                    OpenTreeMutation(directory=directory.identity, target=registry),
                    directory,
                    deadline,
                )
                self.mutations.take_directory(result).close()
                self._admit(record)
                record.registry_identity = registry
            record.member_capacity = self._reserve_process_members()
            if isinstance(request, LocalRuntimeLaunch):
                from kora.conformance.local_runtime import LocalSupervisor

                record.supervisor = LocalSupervisor(
                    self.clock, request.binding.request_digest, stage
                )
            with (
                nullcontext(None)
                if record.supervisor is None
                else record.supervisor.launch()
            ) as fds:
                record.process = start_gated(
                    launch,
                    operation_id,
                    directory.descriptor,
                    deadline,
                    self.clock,
                    self.identities,
                    max_members=record.member_capacity,
                    child_probe=self._child_probe,
                    child_watch=self._child_watch,
                    native_reap_wait=self._child_probe is None
                    and self._child_watch is None,
                    supervisor=fds,
                )
            process = await record.process.prepare()
            registration = (
                LocalRuntimeRegistration(binding=request.binding, runner=process)
                if isinstance(request, LocalRuntimeLaunch)
                else process
            )
        elif isinstance(request, TemporaryTreeRequest) and directory is not None:
            result = await self.mutations.perform(
                CreateTreeMutation(
                    directory=directory.identity, name=record.entry.resource_id
                ),
                directory,
                deadline,
            )
            if result.directory is None:
                raise self._refuse(LifetimeReason.JOURNAL_UNAVAILABLE)
            record.directory = self.mutations.take_directory(result)
            registration = TemporaryTreeRegistration(
                resource_id=record.entry.resource_id,
                parent_resource_id=request.parent_resource_id or self.invocation_id,
                name=record.entry.resource_id,
                device=result.directory.device,
                inode=result.directory.inode,
                owner_uid=result.directory.owner_uid,
            )
        elif isinstance(request, BorrowedServiceRequest):
            registration = BorrowedServiceRegistration(
                service_reference=request.service_reference,
                connection_scope=self.borrowed_scopes[request.service_reference],
            )
        else:
            raise self._refuse(LifetimeReason.ACQUISITION_FAILED)
        acquisition = Acquisition(
            token=record.token,
            operation_id=operation_id,
            revision=self.revision + 1,
            registration=registration,
        )
        record.acquisition = acquisition
        record.entry = JournalEntry.model_validate(
            {
                **record.entry.model_dump(),
                **{
                    "state": ResourceState.CLOSING
                    if record.fenced
                    else ResourceState.GATED,
                    "revision": acquisition.revision,
                    "registration": registration,
                },
            }
        )
        await self._persist(deadline)
        if record.fenced or not self.admission_open:
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
        if record.supervisor is not None and isinstance(
            registration, LocalRuntimeRegistration
        ):
            record.supervision = asyncio.create_task(
                self._managed_command(record, registration.runner), context=Context()
            )
            record.supervision.add_done_callback(self._cleanup_done)
        return acquisition

    async def acknowledge(
        self,
        token: ReservationToken,
        acquisition_operation_id: OperationId,
        revision: int,
    ) -> ActivationAcknowledgement:
        deadline = self.deadline()
        request = ActivationAcknowledgement(
            token=token,
            acquisition_operation_id=acquisition_operation_id,
            revision=revision,
            result=ActivationResult.ACTIVE,
        )
        with self._ordinary_call(deadline, request) as slot:
            return await self._acknowledge_call(request, deadline, slot)

    async def _managed_command(
        self, runtime: ResourceRecord, supervisor: ProcessRegistration
    ) -> None:
        controller = runtime.supervisor
        if controller is None or controller.channel is None:
            raise self._refuse(LifetimeReason.IDENTITY_UNKNOWN)
        channel = controller.channel
        try:
            await channel.wait_readable()
            deadline = self.deadline()
            stage = controller.stage
            payload = await channel.read_frame(deadline, 64 if stage is None else 256)
            if stage is None:
                if payload != b"closed":
                    operation = OPERATION_ID.validate_json(payload)
                    await self._register_managed(
                        runtime, supervisor, channel, operation, deadline
                    )
                    await channel.wait_readable()
                    deadline = self.deadline()
                    payload = await channel.read_frame(deadline, 6)
            else:
                for role in stage.roles:
                    if payload == b"closed":
                        break
                    await self._register_pi_role(
                        runtime, supervisor, channel, role, payload, stage.cutoff_ns
                    )
                    await channel.wait_readable()
                    deadline = self.deadline()
                    payload = await channel.read_frame(deadline, 256)
            if payload != b"closed":
                raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
            await channel.expect_eof(deadline)
            controller.confirmed = True
        except (ChannelError, LifetimeError, OSError, ValidationError):
            controller.close()

    def _stage_admission(self, runtime: ResourceRecord) -> nullcontext[bool]:
        return nullcontext(
            self.admission_open
            and not runtime.fenced
            and runtime.entry.state is ResourceState.ACTIVE
        )

    async def _register_pi_role(
        self,
        runtime: ResourceRecord,
        supervisor: ProcessRegistration,
        channel: BoundedChannel,
        role: PiReadRole,
        payload: bytes,
        deadline: int,
    ) -> None:
        intent = PiReadIntent.model_validate_json(payload)
        if intent.role != role:
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
        await self._register_managed(
            runtime, supervisor, channel, intent.operation, deadline, intent=intent
        )

    async def _register_managed(
        self,
        runtime: ResourceRecord,
        supervisor: ProcessRegistration,
        channel: BoundedChannel,
        operation: OperationId,
        deadline: int,
        *,
        intent: PiReadIntent | None = None,
    ) -> None:
        with self._ordinary_call(deadline):
            self._admit(runtime)
            if runtime.entry.state is not ResourceState.ACTIVE:
                raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
            if len(self.records) >= self.limits.max_resource_records:
                raise self._refuse(LifetimeReason.CAPACITY_EXCEEDED)
            resource = self.identity_source()
            if (
                resource == self.invocation_id
                or resource in self.records
                or any(
                    record.entry.acquisition_id == operation
                    for record in self.records.values()
                )
            ):
                raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
            self._admit_effect()
            self._reserve_cleanup_control()
            command = ResourceRecord(
                JournalEntry(
                    resource_id=resource,
                    parent_resource_id=runtime.entry.resource_id,
                    kind=ResourceKind.PROCESS_DOMAIN,
                    state=ResourceState.ACQUIRING,
                    revision=self.revision + 1,
                    acquisition_id=operation,
                ),
                ReservationToken(
                    invocation_id=self.invocation_id,
                    resource_id=resource,
                    owner=runtime.token.owner,
                    generation=runtime.token.generation,
                ),
                cleanup=CleanupControl(),
            )
            self.records[resource] = command
            guard = None if intent is None else lambda: self._stage_admission(runtime)
            await self._persist(deadline)
            self._admit(runtime)
            await channel.write_frame(
                b"owned" if intent is None else intent.acknowledgement("intent"),
                deadline,
                guard=guard,
            )
            registration = ProcessRegistration.model_validate_json(
                await channel.read_frame(deadline, 4096)
            )
            if registration.acquisition_operation_id != operation:
                raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
            self._watch_managed_command(command, supervisor, registration)
            command.entry = JournalEntry.model_validate(
                {
                    **command.entry.model_dump(),
                    "state": ResourceState.ACTIVE,
                    "revision": self.revision + 1,
                    "registration": registration,
                }
            )
            await self._persist(deadline)
            self._admit(runtime)
            if intent is not None:
                command.pi_role = intent.role
                if intent.role == "sdk":
                    runtime.pi_sdk = resource
            await channel.write_frame(
                b"owned" if intent is None else intent.acknowledgement("registration"),
                deadline,
                guard=guard,
            )

    def _watch_managed_command(
        self,
        command: ResourceRecord,
        supervisor: ProcessRegistration,
        registration: ProcessRegistration,
    ) -> None:
        leader = self.identities.read(supervisor.process.pid).process
        pid = registration.process.pid
        snapshot = self.identities.read(pid).process
        if (
            leader is None
            or leader.dead
            or leader.identity != supervisor.process
            or snapshot is None
            or snapshot.dead
            or snapshot.identity != registration.process
            or not complete_identity(registration.process)
            or snapshot.parent_pid != supervisor.process.pid
            or snapshot.process_group_id != pid
            or snapshot.session_id != pid
            or registration.process_group_id != pid
            or registration.session_id != pid
        ):
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
        watch = ExitAnchor(pid, direct_child=False)
        if (
            watch.unknown
            or not watch.live_now()
            or self.identities.read(pid).process != snapshot
            or self.identities.read(supervisor.process.pid).process != leader
        ):
            watch.close()
            raise self._refuse(LifetimeReason.IDENTITY_UNKNOWN)
        command.collected = watch
        command.member_capacity = self._reserve_process_members()
        command.recovered = RecoveredProcess(
            registration,
            self.clock,
            self.identities,
            max_members=command.member_capacity,
        )

    async def _acknowledge_call(
        self,
        request: ActivationAcknowledgement,
        deadline: int,
        slot: OrdinarySlot | None = None,
    ) -> ActivationAcknowledgement:
        await self._ready_deadline(deadline)
        record = self._record(request.token)
        task = self._operation(
            ("acknowledge", request.acquisition_operation_id),
            request,
            request.token.resource_id,
            self._acknowledge(record, request, deadline),
            slot,
        )
        return cast(ActivationAcknowledgement, await owned_result(task))

    async def _acknowledge(
        self, record: ResourceRecord, request: ActivationAcknowledgement, deadline: int
    ) -> Result:
        acquisition = record.acquisition
        if (
            acquisition is None
            or acquisition.operation_id != request.acquisition_operation_id
            or acquisition.revision != request.revision
        ):
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
        if record.fenced or not self.admission_open:
            return ActivationAcknowledgement.model_validate(
                {**request.model_dump(), **{"result": ActivationResult.CLOSING}}
            )
        record.entry = JournalEntry.model_validate(
            {
                **record.entry.model_dump(),
                **{"state": ResourceState.ACTIVE, "revision": self.revision + 1},
            }
        )
        await self._persist(deadline)
        if record.fenced or not self.admission_open:
            return ActivationAcknowledgement.model_validate(
                {**request.model_dump(), **{"result": ActivationResult.CLOSING}}
            )
        if record.process is not None:
            if record.supervisor is not None:
                record.supervisor.activated = True
            await record.process.acknowledge()
        if record.supervisor is not None:
            try:
                await record.supervisor.ready(deadline)
                stage = record.supervisor.stage
                channel = record.supervisor.channel
                if stage is not None and channel is not None:
                    await channel.write_frame(
                        stage.model_dump_json().encode(),
                        min(deadline, stage.cutoff_ns),
                        guard=lambda: self._stage_admission(record),
                    )
            except (ChannelError, OSError):
                self.request_close(record.entry.resource_id)
                raise self._refuse(LifetimeReason.ACQUISITION_FAILED) from None
        self.diagnostics.emit("activated", LifetimeReason.COMPLETE, len(self.records))
        return request

    def bind_borrowed_service(self, process_resource_id: ResourceId) -> str:
        record = self.records[process_resource_id]
        self._admit(record)
        if record.process is None or record.entry.state is not ResourceState.ACTIVE:
            raise self._refuse(LifetimeReason.IDENTITY_UNKNOWN)
        if len(self.borrowed_scopes) >= self.limits.max_resource_records:
            raise self._refuse(LifetimeReason.CAPACITY_EXCEEDED)
        reference = self.identity_source()
        self.borrowed_scopes[reference] = process_resource_id
        return reference

    def _selected(self, resource_id: ResourceId | None) -> set[str]:
        if resource_id is None:
            return set(self.records)
        if resource_id not in self.records:
            raise self._refuse(LifetimeReason.IDENTITY_UNKNOWN)
        selected = {resource_id}
        while True:
            expanded = selected | {
                key
                for key, record in self.records.items()
                if record.entry.parent_resource_id in selected
                or record.dependency in selected
            }
            if expanded == selected:
                return selected
            selected = expanded

    async def observe(
        self, resource_id: ResourceId | None
    ) -> tuple[ResourceObservation, ...]:
        deadline = self.deadline()
        with self._ordinary_call(deadline):
            return await self._observe_call(resource_id, deadline)

    async def _observe_call(
        self, resource_id: ResourceId | None, deadline: int
    ) -> tuple[ResourceObservation, ...]:
        await self._ready_deadline(deadline)
        return tuple(
            self._observation(self.records[key], deadline)
            for key in self._selected(resource_id)
        )

    def _observation(
        self, record: ResourceRecord, deadline: int
    ) -> ResourceObservation:
        if record.process is not None and record.process.closed:
            record.observed_live_processes = 0
            record.observed_remaining_pipes = 0
        if record.recovered is not None and record.recovered.closed:
            record.observed_live_processes = 0
        if self.clock.monotonic_ns() < deadline:
            if record.process is not None and not record.process.closed:
                observed = record.process.observe(deadline)
                record.observed_live_processes = len(observed.live_members)
                record.observed_remaining_pipes = int(not observed.capture_eof)
            if record.recovered is not None and not record.recovered.closed:
                record.observed_live_processes = len(
                    record.recovered.observe(deadline).live_members
                )
        return ResourceObservation(
            resource_id=record.entry.resource_id,
            kind=record.entry.kind,
            revision=record.entry.revision,
            state=record.entry.state,
            pending_acquisition_count=sum(
                not operation.task.done()
                and operation.resource_id == record.entry.resource_id
                for operation in self.operations.values()
            ),
            live_owned_process_count=record.observed_live_processes,
            remaining_pipe_count=record.observed_remaining_pipes,
            remaining_tree_count=int(
                record.directory is not None and not record.directory.closed
            ),
            reason=record.entry.reason,
        )

    def set_original_outcome(self, outcome: OriginalOutcome) -> None:
        if self.original_outcome is OriginalOutcome.COMPLETE:
            self.original_outcome = outcome
        if outcome is OriginalOutcome.CANCELLED:
            self.diagnostics.emit(
                "cancelled", LifetimeReason.CANCELLED, len(self.records)
            )

    def finalize_command_outcome(self, outcome: OriginalOutcome) -> None:
        if self.invocation_cleanup.result.done():
            raise RuntimeError("command_outcome_already_closed")
        self.set_original_outcome(outcome)
        self._command_outcome_pending = False
        self.cleanup_changed.set()

    def retain_unverified_resources(self) -> None:
        self.invocation_cleanup.failed = True
        self.cleanup_changed.set()

    def request_close(
        self, resource_id: ResourceId | None
    ) -> asyncio.Future[ClosureReport]:
        control = (
            self.invocation_cleanup
            if resource_id is None
            else self.records[resource_id].cleanup
            if resource_id in self.records
            else None
        )
        if control is None:
            raise self._refuse(LifetimeReason.IDENTITY_UNKNOWN)
        if control.start is not None:
            return control.result
        start = self.clock.monotonic_ns()
        control.start = start
        control.cooperative = start + duration_ns(self.limits.cooperative_seconds)
        control.term = control.cooperative + duration_ns(self.limits.term_seconds)
        control.killed = control.term + duration_ns(
            self.limits.kill_observation_seconds
        )
        control.final = control.killed + duration_ns(self.limits.drain_seconds)
        control.selected = self._selected(resource_id)
        if (
            resource_id is None
            or self._pi_waiting in control.selected
            or any(key in control.selected for key in self._pi_leased)
        ):
            self._pi_stage_stopped.set()
        if resource_id is None:
            self.admission_open = False
            self.closure_started.set()
        self._fence(control.selected)
        self.closures[resource_id] = control.result
        if resource_id is not None and self.invocation_cleanup.result.done():
            control.final = min(control.final, self.invocation_cleanup.final)
            self._finish_terminal_join(resource_id, control)
            return control.result
        control.terminal_join = resource_id is not None and (
            self.invocation_cleanup.removing_root
            or any(
                self.records[key].runtime_binding is not None
                for key in control.selected
            )
        )
        self._tighten_helper_constraints()
        self.cleanup_changed.set()
        return control.result

    def _finish_terminal_join(
        self, resource_id: ResourceId, control: CleanupControl
    ) -> None:
        full = self.invocation_cleanup.result.result()
        self._finish_cleanup(
            resource_id,
            control,
            safe=full.state is CleanupOutcome.CLOSED
            and all(
                self.records[key].entry.state is ResourceState.CLOSED
                for key in control.selected
            ),
        )

    def _fence(self, selected: set[str]) -> None:
        for key in selected:
            record = self.records[key]
            record.fenced = True
            if record.process is not None:
                record.process.close_gate()
            if record.supervisor is not None:
                record.supervisor.stop()

    async def close(self, resource_id: ResourceId | None) -> ClosureReport:
        return await asyncio.shield(self.request_close(resource_id))

    def _cleanup_controls(self) -> tuple[tuple[ResourceId | None, CleanupControl], ...]:
        return (
            (None, self.invocation_cleanup),
            *(
                (key, record.cleanup)
                for key, record in self.records.items()
                if record.cleanup is not None
            ),
        )

    def _cleanup_pending(self, selected: set[str]) -> bool:
        publication = self._pi_publication
        return (
            not self._bootstrap.done()
            or (
                publication is not None
                and not publication.selected.isdisjoint(selected)
            )
            or any(
                (record.supervision is not None and not record.supervision.done())
                or (
                    record.entry.acquisition_id is not None
                    and record.entry.registration is None
                    and record.process is None
                    and (
                        record.runtime_binding is not None
                        or (
                            record.entry.parent_resource_id is not None
                            and self.records[
                                record.entry.parent_resource_id
                            ].runtime_binding
                            is not None
                        )
                    )
                    and record.entry.state is not ResourceState.CLOSED
                )
                for key, record in self.records.items()
                if key in selected
            )
            or any(
                not operation.task.done()
                and (operation.resource_id is None or operation.resource_id in selected)
                for operation in self.operations.values()
            )
        )

    def _cleanup_done(self, task: asyncio.Task[None]) -> None:
        consume_failure(task)
        self.cleanup_changed.set()

    def _start_cleanup_effect(
        self,
        control: CleanupControl,
        resource_id: ResourceId | None,
        effect: Coroutine[object, object, None],
    ) -> None:
        permit = CleanupPermit(resource_id, control.final)
        task = asyncio.create_task(effect)
        self.cleanup_effect = CleanupEffect(task, control, permit)
        self.mutations.cleanup_task = task
        self.mutations.cleanup_permit = permit
        self._tighten_helper_constraints()
        task.add_done_callback(self._cleanup_done)

    def _owns_helper(
        self,
        resource_id: ResourceId | None,
        control: CleanupControl,
        origin: HelperOrigin,
    ) -> bool:
        if resource_id is None:
            return True
        if origin.cleanup is not None:
            return origin.cleanup.resource_id in control.selected
        publication = self._pi_publication
        if (
            publication is not None
            and origin.task is publication.task
            and publication.runtime_id in control.selected
        ):
            return True
        return any(
            operation.task is origin.task and operation.resource_id in control.selected
            for operation in self.operations.values()
        ) or any(
            self.records[key].supervision is origin.task for key in control.selected
        )

    def _tighten_helper_constraints(self) -> None:
        effect = self.cleanup_effect
        for resource_id, control in self._cleanup_controls():
            if control.start is None:
                continue
            if effect is not None and (
                resource_id is None or effect.permit.resource_id in control.selected
            ):
                effect.permit.final = min(effect.permit.final, control.final)
            for origin in self.mutations.origins.values():
                if self._owns_helper(resource_id, control, origin):
                    origin.tighten(
                        control.cooperative, control.term, control.final, self.limits
                    )

    def _signal_cleanup_helpers(self) -> None:
        for helper, origin in self.mutations.origins.items():
            now = self.clock.monotonic_ns()
            if (
                helper.closed
                or helper.anchor.exited
                or origin.final is None
                or now >= origin.final
            ):
                continue
            stage = (
                2
                if origin.kill is not None and now >= origin.kill
                else 1
                if origin.term is not None and now >= origin.term
                else 0
            )
            if stage > origin.signalled and helper.signal(
                signal.SIGKILL if stage == 2 else signal.SIGTERM,
                origin.final,
            ):
                origin.signalled = stage
                self.diagnostics.emit(
                    "escalated", LifetimeReason.RESOURCE_LIVE, len(self.records)
                )

    async def _fence_runtime_registry(
        self,
        record: ResourceRecord,
        registration: LocalRuntimeRegistration,
        deadline: int,
    ) -> None:
        binding = registration.binding
        root = self.records[binding.state_root_resource_id].directory
        registry = record.registry_identity
        if (
            root is None
            or root.closed
            or binding != record.runtime_binding
            or registry is None
        ):
            raise self._refuse(LifetimeReason.IDENTITY_MISMATCH)
        await self.mutations.perform(
            FenceRuntimeMutation(
                directory=root.identity,
                registry=registry,
                binding=binding,
                runner=registration.runner.process,
                retirement_id=record.entry.resource_id,
            ),
            root,
            deadline,
        )
        record.registry_fenced = True

    async def _remove_cleanup_tree(self, record: ResourceRecord, deadline: int) -> None:
        directory = record.directory
        parent_id = record.entry.parent_resource_id
        parent = (
            self.mutations.directory
            if parent_id is None
            else self.records[parent_id].directory
        )
        if directory is None or parent is None:
            raise LifetimeError(LifetimeReason.IDENTITY_UNKNOWN)
        await self.mutations.perform(
            RemoveTreeMutation(directory=parent.identity, target=directory.identity),
            parent,
            deadline,
        )
        self.mutations.prune()
        directory.close()

    async def _publish_cleanup(self, control: CleanupControl) -> None:
        await self._persist(control.final)
        control.published = True

    async def _settle_pi_for_cleanup(
        self,
        runtime: ResourceRecord,
        scope: tuple[ResourceRecord, ...],
        control: CleanupControl,
    ) -> None:
        await self._persist_pi_settlement(runtime, scope, control.final)
        if self.clock.monotonic_ns() >= control.final:
            raise self._refuse(LifetimeReason.EFFECT_UNSETTLED)
        self._credit_pi_settlement(scope)

    async def _publish_command_outcome(self, control: CleanupControl) -> None:
        await self._persist(control.final)
        control.published = False

    async def _remove_cleanup_root(self, control: CleanupControl) -> None:
        root = self.mutations.root
        directory = self.mutations.directory
        if root is None or directory is None:
            raise LifetimeError(LifetimeReason.IDENTITY_UNKNOWN)
        await self.mutations.perform(
            RemoveTreeMutation(directory=root.identity, target=directory.identity),
            root,
            control.final,
            final_removal=control.final_removal,
        )
        self.mutations.prune()
        self.mutations.release()
        if control.final_removal is not None:
            control.final_removal.record_release()

    def _cleanup_processes(
        self,
        records: list[ResourceRecord],
        deadline: int,
        *,
        release: bool,
        stop: CleanupControl | None = None,
    ) -> bool:
        settled = True
        now = self.clock.monotonic_ns()
        requested: signal.Signals | None = None
        if stop is not None:
            if now >= stop.term:
                requested = signal.SIGKILL
            elif now >= stop.cooperative:
                requested = signal.SIGTERM
        escalation = 2 if requested is signal.SIGKILL else 1
        for record in reversed(records):
            process = record.process or record.recovered
            supervisor = record.supervisor
            retain_reaper = supervisor is not None and supervisor.activated
            if supervisor is not None and supervisor.activated:
                settled = settled and supervisor.confirmed
            if record.runtime_binding is not None and record.recovered is not None:
                settled = False
            if process is None or process.closed:
                continue
            if self.clock.monotonic_ns() >= deadline:
                return False
            closing_child = (
                process
                if stop is not None and isinstance(process, GatedProcess)
                else None
            )
            if closing_child is None:
                observed = process.observe(deadline)
                reap_ready = True
            else:
                observed, reap_ready = closing_child.observe_for_cleanup(deadline)
            record.observed_live_processes = len(observed.live_members)
            captured = (
                not isinstance(observed, ProcessObservation) or observed.capture_eof
            )
            if isinstance(observed, ProcessObservation):
                record.observed_remaining_pipes = int(not observed.capture_eof)
            collected = record.collected
            if (
                observed.settled
                and captured
                and reap_ready
                and (collected is None or collected.reaped)
            ):
                if release:
                    try:
                        if closing_child is None:
                            process.release(deadline)
                        else:
                            closing_child.release_for_cleanup(deadline)
                    except ProcessError:
                        settled = False
                    else:
                        if collected is not None:
                            collected.close()
                        if supervisor is not None:
                            supervisor.close()
                continue
            settled = False
            if (
                stop is not None
                and requested is not None
                and record.signalled < escalation
                and observed.condition is ProcessCondition.LIVE
                and (not retain_reaper or now >= stop.killed)
            ):
                self.diagnostics.emit(
                    "escalated", LifetimeReason.RESOURCE_LIVE, len(records)
                )
                process.signal(requested, deadline)
                record.signalled = escalation
        return settled

    def _finish_cleanup(
        self, resource_id: ResourceId | None, control: CleanupControl, *, safe: bool
    ) -> None:
        if resource_id is None and self._command_outcome_pending:
            if self.clock.monotonic_ns() < control.final:
                control.failed = control.failed or not safe
                return
            self.finalize_command_outcome(OriginalOutcome.FAILED)
            safe = False
        records = [
            record for key, record in self.records.items() if key in control.selected
        ]
        if resource_id is None:
            for record in records:
                if record.pi_closed_revision is not None:
                    record.entry = self._journal_entry(record)
        if not safe:
            for record in records:
                if record.entry.state is not ResourceState.CLOSED:
                    record.entry = JournalEntry.model_validate(
                        {
                            **record.entry.model_dump(),
                            **{
                                "state": ResourceState.UNKNOWN,
                                "reason": LifetimeReason.EFFECT_UNSETTLED,
                            },
                        }
                    )
        unresolved = [
            record
            for record in records
            if record.entry.state is not ResourceState.CLOSED
        ]
        outcome = CleanupOutcome.CLOSED if safe else CleanupOutcome.UNKNOWN
        report = ClosureReport(
            invocation_id=self.invocation_id,
            resource_id=resource_id,
            revision=self.revision,
            state=outcome,
            original_outcome=self.original_outcome,
            cleanup_outcome=outcome,
            unresolved_count=len(unresolved),
            samples=tuple(
                self._observation(record, control.final)
                for record in unresolved[: self.limits.max_unresolved_samples]
            ),
            cleanup_reference=None
            if safe
            else CleanupReference(invocation_id=self.invocation_id),
        )
        if len(report.model_dump_json().encode()) > CLOSURE_REPORT_BYTES:
            raise LifetimeError(LifetimeReason.CAPACITY_EXCEEDED)
        self.diagnostics.emit(
            "closed" if safe else "unknown",
            LifetimeReason.COMPLETE if safe else LifetimeReason.EFFECT_UNSETTLED,
            len(records),
        )
        if resource_id is None and not safe and self._await_command_outcome:
            self.diagnostics.final_removal_unknown(
                report.revision, control.removing_root, control.final_removal
            )
        control.result.set_result(report)
        self.cleanup_changed.set()

    def _advance_cleanup(
        self, resource_id: ResourceId | None, control: CleanupControl
    ) -> None:
        if resource_id is None:
            control.selected.update(self.records)
            self._fence(control.selected)
        now = self.clock.monotonic_ns()
        if now >= control.final:
            self._finish_cleanup(resource_id, control, safe=False)
            return
        if (
            resource_id is not None
            and control.terminal_join
            and self.invocation_cleanup.result.done()
        ):
            self._finish_terminal_join(resource_id, control)
            return
        records = [
            record for key, record in self.records.items() if key in control.selected
        ]
        pending = self._cleanup_pending(control.selected)
        helpers_settled = self.mutations.pending == 0 and all(
            helper.closed and not helper.descriptors
            for helper in self.mutations.helpers
        )
        settled = self._cleanup_processes(
            records,
            control.final,
            release=not pending and helpers_settled,
            stop=control,
        )
        if self.clock.monotonic_ns() >= control.final:
            self._finish_cleanup(resource_id, control, safe=False)
            return
        snapshot = self.mutations.snapshot
        directory = self.mutations.directory
        if (
            resource_id is None
            and self._await_command_outcome
            and not self._command_outcome_pending
            and not self.mutations.failed
            and snapshot is not None
            and snapshot.original_outcome is not self.original_outcome
            and directory is not None
            and not directory.closed
        ):
            if self.cleanup_effect is None:
                self._start_cleanup_effect(
                    control, None, self._publish_command_outcome(control)
                )
            return
        for record in records:
            registration = record.entry.registration
            if (
                isinstance(registration, LocalRuntimeRegistration)
                and record.entry.state is not ResourceState.CLOSED
                and not record.registry_fenced
            ):
                if (
                    self.cleanup_effect is None
                    and not self.mutations.failed
                    and not control.failed
                ):
                    self._start_cleanup_effect(
                        control,
                        record.entry.resource_id,
                        self._fence_runtime_registry(
                            record, registration, control.final
                        ),
                    )
                elif (
                    resource_id is None
                    and control.failed
                    and record.entry.state is ResourceState.ACTIVE
                    and record.recovered is not None
                    and record.registry_identity is None
                    and self.bootstrap_succeeded
                    and self.cleanup_effect is None
                    and not self.mutations.failed
                    and not pending
                    and helpers_settled
                    and all(
                        item.process is None
                        and (item.recovered is None or item.recovered.closed)
                        for item in records
                    )
                ):
                    self._finish_cleanup(resource_id, control, safe=False)
                return
        if control.terminal_join or pending or not helpers_settled or not settled:
            return
        inventory_ready = (
            self.bootstrap_succeeded
            and self.bootstrap_finished is not None
            and self.bootstrap_finished <= control.cooperative
        )
        if not inventory_ready or self.mutations.failed or control.failed:
            self._finish_cleanup(resource_id, control, safe=False)
            return
        for record in records:
            if record.entry.kind is ResourceKind.BORROWED_SERVICE:
                dependency = self.records.get(record.dependency or "")
                process = (
                    None
                    if dependency is None
                    else dependency.process or dependency.recovered
                )
                if process is None or not process.closed:
                    self._finish_cleanup(resource_id, control, safe=False)
                    return
        if self.cleanup_effect is not None:
            return
        if resource_id is None:
            for runtime_id in self._pi_leased:
                runtime = self.records[runtime_id]
                if runtime.pi_closed_revision is not None:
                    continue
                scope = self._settled_pi_domain(runtime)
                if scope:
                    self._start_cleanup_effect(
                        control,
                        runtime_id,
                        self._settle_pi_for_cleanup(runtime, scope, control),
                    )
                    return
        for record in reversed(records):
            if record.directory is not None and not record.directory.closed:
                self._start_cleanup_effect(
                    control,
                    record.entry.resource_id,
                    self._remove_cleanup_tree(record, control.final),
                )
                return
        for record in records:
            if record.entry.state is not ResourceState.CLOSED:
                record.entry = JournalEntry.model_validate(
                    {
                        **record.entry.model_dump(),
                        **{
                            "state": ResourceState.CLOSED,
                            "reason": LifetimeReason.COMPLETE,
                            "revision": self.revision + 1,
                        },
                    }
                )
        if resource_id is None and self._command_outcome_pending:
            return
        if not control.published:
            self._start_cleanup_effect(
                control, resource_id, self._publish_cleanup(control)
            )
            return
        if resource_id is None:
            if any(
                scoped.start is not None
                and not scoped.result.done()
                and not scoped.terminal_join
                for key, scoped in self._cleanup_controls()
                if key is not None
            ):
                return
            if self.endpoint_count:
                self._finish_cleanup(resource_id, control, safe=False)
                return
            directory = self.mutations.directory
            if directory is None:
                self._finish_cleanup(resource_id, control, safe=False)
                return
            if not directory.closed:
                control.removing_root = True
                if self._await_command_outcome:
                    control.final_removal = self.diagnostics.observe_final_removal(
                        self.clock, control.final
                    )
                self._start_cleanup_effect(
                    control, None, self._remove_cleanup_root(control)
                )
                return
        self._finish_cleanup(resource_id, control, safe=True)

    def _stop_cleanup_reap_waits(self, selected: set[ResourceId]) -> None:
        for key, record in self.records.items():
            if key not in selected and record.process is not None:
                record.process.stop_cleanup_reap_wait()

    async def _drive_cleanup(self) -> None:
        while True:
            self.cleanup_changed.clear()
            effect = self.cleanup_effect
            if effect is not None and effect.task.done():
                if effect.task.cancelled() or effect.task.exception() is not None:
                    effect.control.failed = True
                self.cleanup_effect = None
                self.mutations.cleanup_task = None
                self.mutations.cleanup_permit = None
            reaping = self.mutations.reap_exited()
            self.mutations.prune()
            self._tighten_helper_constraints()
            self._signal_cleanup_helpers()
            active = [
                (key, control)
                for key, control in self._cleanup_controls()
                if control.start is not None and not control.result.done()
            ]
            now = self.clock.monotonic_ns()
            for key, control in active:
                self._advance_cleanup(key, control)
            remaining = [
                (key, control) for key, control in active if not control.result.done()
            ]
            selected = set[str]().union(*(control.selected for _, control in remaining))
            if len(remaining) != len(active):
                self._stop_cleanup_reap_waits(selected)
            active = remaining
            if self.invocation_cleanup.result.done() and not active:
                return
            if not active:
                await self.cleanup_changed.wait()
                continue
            if any(control.final <= now for _, control in active):
                continue
            control_deadline = min(
                instant
                for _, control in active
                for instant in (
                    control.cooperative,
                    control.term,
                    control.killed,
                    control.final,
                )
                if instant > now
            )
            deadline = min(
                (
                    control_deadline,
                    *(
                        instant
                        for origin in self.mutations.origins.values()
                        if origin.final is not None and now < origin.final
                        for instant in (origin.term, origin.kill, origin.final)
                        if instant is not None and instant > now
                    ),
                )
            )
            changed = asyncio.create_task(self.cleanup_changed.wait())
            timeout = asyncio.create_task(self.clock.sleep_until(deadline))
            pending: set[asyncio.Future[None] | asyncio.Task[bool]] = {changed, timeout}
            pending.update(self._process_waiters(selected, include_cleanup_reap=True))
            pending.update(
                helper.anchor.readiness
                for helper in self.mutations.helpers
                if not helper.closed and not helper.anchor.readiness.done()
            )
            pending.update(reaping)
            try:
                await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            finally:
                changed.cancel()
                timeout.cancel()
                for waiter in (changed, timeout):
                    try:
                        await waiter
                    except asyncio.CancelledError:
                        if not waiter.cancelled():
                            raise

    def _process_waiters(
        self, selected: set[str], *, include_cleanup_reap: bool = False
    ) -> set[asyncio.Future[None]]:
        pending: set[asyncio.Future[None]] = set()
        for key in selected:
            record = self.records[key]
            process = record.process or record.recovered
            if process is not None and not process.closed:
                pending.update(process.readiness())
                if include_cleanup_reap and isinstance(process, GatedProcess):
                    reap_change = process.cleanup_reap_change
                    if reap_change is not None:
                        pending.add(reap_change)
                collected = record.collected
                if collected is not None and not collected.next_change.done():
                    pending.add(collected.next_change)
        return pending

    def inventory(self) -> LifetimeInventory:
        return LifetimeInventory(
            resources=len(self.records),
            pending_operations=sum(
                not operation.task.done() for operation in self.operations.values()
            ),
            retained_processes=sum(
                (record.process is not None and not record.process.closed)
                or (record.recovered is not None and not record.recovered.closed)
                for record in self.records.values()
            ),
            retained_trees=sum(
                record.directory is not None and not record.directory.closed
                for record in self.records.values()
            ),
            endpoint_count=self.endpoint_count,
            control_bytes=self.control_bytes + self.input_control_bytes,
            execution_bytes=self.execution_bytes + self.input_execution_bytes,
            ordinary_owners=len(self.ordinary_slots),
            cleanup_driver_tasks=int(not self._cleanup_driver.done()),
            cleanup_effect_tasks=int(
                self.cleanup_effect is not None and not self.cleanup_effect.task.done()
            ),
            closure_results=sum(
                control.result.done() for _, control in self._cleanup_controls()
            ),
            member_capacity=sum(
                record.member_capacity for record in self.records.values()
            ),
            pending_process_readiness=sum(
                len(process.readiness())
                + int(
                    isinstance(process, GatedProcess)
                    and (reap_change := process.cleanup_reap_change) is not None
                    and not reap_change.done()
                )
                for record in self.records.values()
                if (process := record.process or record.recovered) is not None
                and not process.closed
            ),
            helpers=self.mutations.inventory(),
        )

    def dispose_recovery_observers(self) -> bool:
        if (
            not self._bootstrap.done()
            or not self._cleanup_driver.done()
            or (self.cleanup_effect is not None and not self.cleanup_effect.task.done())
            or any(not operation.task.done() for operation in self.operations.values())
            or any(not closure.done() for closure in self.closures.values())
            or any(record.process is not None for record in self.records.values())
        ):
            return False
        if not self.mutations.dispose_settled():
            return False
        for record in self.records.values():
            if record.recovered is not None:
                record.recovered.dispose_observation()
            if record.directory is not None:
                record.directory.close()
        return True

    def recovery_dependencies(self) -> tuple[asyncio.Future[object], ...]:
        dependencies: list[asyncio.Future[object]] = [
            cast(asyncio.Future[object], self._bootstrap),
            cast(asyncio.Future[object], self._cleanup_driver),
        ]
        dependencies.extend(
            cast(asyncio.Future[object], operation.task)
            for operation in self.operations.values()
        )
        if self.cleanup_effect is not None:
            dependencies.append(cast(asyncio.Future[object], self.cleanup_effect.task))
        dependencies.extend(
            cast(asyncio.Future[object], helper.anchor.readiness)
            for helper in self.mutations.helpers
        )
        return tuple(dependency for dependency in dependencies if not dependency.done())


@dataclass(frozen=True)
class CallAdmission:
    owner: ParentLifetime
    slot: OrdinarySlot
    deadline: int
    input_charge: "RequestInput | None"


@dataclass
class TransportBudget:
    control_bytes: int = 0
    execution_bytes: int = 0


@dataclass
class RequestInput:
    owner: ParentLifetime
    budget: TransportBudget | None
    control_bytes: int
    execution_bytes: int

    def transfer(self) -> None:
        if self.budget is None:
            self.owner.direct_control_bytes -= self.control_bytes
            self.owner.direct_execution_bytes -= self.execution_bytes
        else:
            self.owner.transport_control_bytes -= self.control_bytes
            self.owner.transport_execution_bytes -= self.execution_bytes
            self.budget.control_bytes -= self.control_bytes
            self.budget.execution_bytes -= self.execution_bytes
        self.control_bytes = 0
        self.execution_bytes = 0


CALL_ADMISSION: ContextVar[CallAdmission | None] = ContextVar(
    "lifetime_call_admission", default=None
)


@contextmanager
def wire_admission(
    owner: ParentLifetime,
    slot: OrdinarySlot,
    deadline: int,
    input_charge: RequestInput | None = None,
) -> Generator[None]:
    if slot not in owner.ordinary_slots or not slot.wire:
        raise LifetimeError(LifetimeReason.IDENTITY_MISMATCH)
    token = CALL_ADMISSION.set(CallAdmission(owner, slot, deadline, input_charge))
    try:
        yield
    finally:
        CALL_ADMISSION.reset(token)


@dataclass(frozen=True)
class RecoveryBinding:
    home: bytes
    state_home: bytes
    platform: str
    uid: int
    process: ProcessIdentity
    loop: asyncio.AbstractEventLoop
    launcher_identity: int | None
    clock_identity: int | None


@dataclass
class RecoveryContext:
    binding: RecoveryBinding
    root: DirectoryIdentity | None = None
    attempts: dict[str, "RecoveryAttempt"] = field(
        default_factory=dict[str, "RecoveryAttempt"]
    )


@dataclass(eq=False)
class RecoveryAttempt:
    registry: "RecoveryAttempts"
    context: RecoveryContext
    reference: CleanupReference
    limits: LifetimeLimits
    owner: ParentLifetime | None = None
    task: asyncio.Task[ClosureReport] | None = None
    dependencies: set[asyncio.Future[object]] = field(
        default_factory=set[asyncio.Future[object]]
    )

    def changed(self, future: asyncio.Future[object]) -> None:
        self.dependencies.discard(future)
        consume_failure(future)
        self.reconcile()

    def reconcile(self) -> None:
        if self.context.binding.loop.is_closed():
            return
        if asyncio.get_running_loop() is not self.context.binding.loop:
            return
        owner = self.owner
        task = self.task
        if owner is None or task is None:
            return
        root = owner.mutations.root
        if root is not None:
            self.registry.bind_root(self, root.identity)
        reaping = owner.mutations.reap_exited()
        if task.done() and owner.dispose_recovery_observers():
            consume_failure(task)
            for dependency in self.dependencies:
                dependency.remove_done_callback(self.changed)
            self.dependencies.clear()
            self.registry.remove(self)
            return
        dependencies = (
            *owner.recovery_dependencies(),
            *(cast(asyncio.Future[object], change) for change in reaping),
            cast(asyncio.Future[object], task),
        )
        for dependency in dependencies:
            if not dependency.done() and dependency not in self.dependencies:
                self.dependencies.add(dependency)
                dependency.add_done_callback(self.changed)


@dataclass(frozen=True)
class RecoveryInventory:
    contexts: int
    attempts: int
    placeholders: int
    active_tasks: int
    completed_tasks: int
    dependency_callbacks: int


class RecoveryAttempts:
    def __init__(self) -> None:
        self.guard = threading.Lock()
        self.context: RecoveryContext | None = None

    def inventory(self) -> RecoveryInventory:
        with self.guard:
            context = self.context
            attempts = () if context is None else tuple(context.attempts.values())
        return RecoveryInventory(
            contexts=int(context is not None),
            attempts=len(attempts),
            placeholders=sum(attempt.owner is None for attempt in attempts),
            active_tasks=sum(
                attempt.task is not None and not attempt.task.done()
                for attempt in attempts
            ),
            completed_tasks=sum(
                attempt.task is not None and attempt.task.done() for attempt in attempts
            ),
            dependency_callbacks=sum(len(attempt.dependencies) for attempt in attempts),
        )

    def bind_root(self, attempt: RecoveryAttempt, root: DirectoryIdentity) -> None:
        with self.guard:
            context = self.context
            if (
                context is not None
                and context is attempt.context
                and context.attempts.get(attempt.reference.invocation_id) is attempt
            ):
                if context.root is not None and context.root != root:
                    raise LifetimeError(LifetimeReason.IDENTITY_MISMATCH)
                context.root = root

    def remove(self, attempt: RecoveryAttempt) -> None:
        with self.guard:
            context = self.context
            if (
                context is not None
                and context is attempt.context
                and context.attempts.get(attempt.reference.invocation_id) is attempt
            ):
                del context.attempts[attempt.reference.invocation_id]
                if not context.attempts:
                    self.context = None

    async def resume(
        self,
        reference: CleanupReference,
        limits: LifetimeLimits,
        *,
        launcher: IOHelperLauncher,
        home: str | bytes,
        state_home: str | bytes,
        clock: Clock | None = None,
    ) -> ClosureReport:
        observed = NativeIdentityReader().read(os.getpid())
        if (
            observed.state is not IdentityState.PRESENT
            or observed.process is None
            or not complete_identity(observed.process.identity)
        ):
            raise LifetimeError(LifetimeReason.IDENTITY_UNKNOWN)
        binding = RecoveryBinding(
            os.fsencode(home),
            os.fsencode(state_home),
            sys.platform,
            os.geteuid(),
            observed.process.identity,
            asyncio.get_running_loop(),
            None if isinstance(launcher, InstalledIOHelperLauncher) else id(launcher),
            None if clock is None else id(clock),
        )
        with self.guard:
            previous = self.context
            retained = (
                tuple(previous.attempts.values())
                if previous is not None and previous.binding == binding
                else ()
            )
        for existing in retained:
            existing.reconcile()
        with self.guard:
            context = self.context
            if context is None:
                context = RecoveryContext(binding)
                self.context = context
            elif context.binding != binding:
                raise LifetimeError(LifetimeReason.IDENTITY_UNKNOWN)
            attempt = context.attempts.get(reference.invocation_id)
            if attempt is not None:
                if attempt.reference != reference or attempt.limits != limits:
                    raise LifetimeError(LifetimeReason.IDENTITY_MISMATCH)
                created = False
            else:
                if context.attempts and context.root is None:
                    raise LifetimeError(LifetimeReason.IDENTITY_UNKNOWN)
                if len(context.attempts) >= limits.max_state_root_invocations:
                    raise LifetimeError(LifetimeReason.CAPACITY_EXCEEDED)
                attempt = RecoveryAttempt(self, context, reference, limits)
                context.attempts[reference.invocation_id] = attempt
                created = True
        if created:
            try:
                owner = ParentLifetime(
                    limits=limits, recovery=reference, launcher=launcher, clock=clock
                )
            except (LifetimeError, OSError, RuntimeError):
                self.remove(attempt)
                raise
            owner.mutations.expected_root = context.root
            attempt.owner = owner
            attempt.task = asyncio.create_task(_resume_owned(owner))
            attempt.reconcile()
        task = attempt.task
        if task is None:
            raise LifetimeError(LifetimeReason.IDENTITY_UNKNOWN)
        return await asyncio.shield(task)


RECOVERY_ATTEMPTS: RecoveryAttempts = RecoveryAttempts()


async def resume_close(
    reference: CleanupReference, limits: LifetimeLimits
) -> ClosureReport:
    launcher = InstalledIOHelperLauncher()
    return await RECOVERY_ATTEMPTS.resume(
        reference,
        limits,
        launcher=launcher,
        home=launcher.home,
        state_home=launcher.state_home,
    )


async def _resume_owned(owner: ParentLifetime) -> ClosureReport:
    try:
        try:
            await owner.ready()
        except StagedRecoveryRefused as refused:
            raise LifetimeError(refused.reason) from refused
        except LifetimeError:
            owner.admission_open = False
        return await owner.close(None)
    finally:
        owner.dispose_recovery_observers()
