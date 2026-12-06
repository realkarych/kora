import asyncio
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest

from kora.conformance.io_helper import IOHelperLauncher
from kora.conformance.journal import JournalSnapshot
from kora.conformance.lifetime import (
    CLOSURE_CONTROL_BYTES,
    CLOSURE_REPORT_BYTES,
    JOURNAL_PUBLISHER_IDENTITY_BYTES,
    MEMBER_CONTROL_BYTES,
    STAGED_PI_LEAF_REPORT_BYTES,
    LifetimeError,
    ParentLifetime,
    ResourceRecord,
    Result,
    request_size,
)
from kora.conformance.transport import (
    ENVELOPE,
    HEADER,
    HEADER_BYTES,
    CloseReply,
    OrdinaryHeader,
    OrdinaryReply,
    SuccessReply,
    reply_reservation,
)
from kora.protocols.common import BoundaryModel
from kora.protocols.identity import MAX_COUNT, MAX_PID, ProcessIdentity
from kora.protocols.lifetime import (
    CleanupOutcome,
    CleanupReference,
    ClosureReport,
    LifetimeLimits,
    LifetimeReason,
    OriginalOutcome,
    ProcessDomain,
    ProcessLaunch,
    Reservation,
    ReservationRequest,
    ResourceKind,
    ResourceObservation,
    ResourceState,
    TemporaryTreeRequest,
    new_operation_id,
)
from kora.protocols.time import SystemClock
from tests.conformance.lifetime_support import (
    ControlledLifetimeClock,
    dispose_test_owner,
    installed_launcher,
    journal_file,
    limits,
    stall_barrier,
)


def test_control_reservations_cover_maximum_closed_wire_values() -> None:
    identity = ProcessIdentity(
        host_id='"' * 256,
        boot_id='"' * 256,
        pid_namespace='"' * 256,
        pid=MAX_PID,
        start_time=MAX_COUNT,
        leads_group=True,
    )
    observation = ResourceObservation(
        resource_id="f" * 32,
        kind=max(ResourceKind, key=len),
        revision=2**64 - 1,
        state=max(ResourceState, key=len),
        pending_acquisition_count=MAX_COUNT,
        live_owned_process_count=MAX_COUNT,
        remaining_pipe_count=MAX_COUNT,
        remaining_tree_count=MAX_COUNT,
        reason=max(LifetimeReason, key=len),
    )
    report = ClosureReport(
        invocation_id="f" * 32,
        resource_id="e" * 32,
        revision=2**64 - 1,
        state=CleanupOutcome.UNKNOWN,
        original_outcome=OriginalOutcome.CANCELLED,
        cleanup_outcome=CleanupOutcome.UNKNOWN,
        unresolved_count=MAX_COUNT,
        samples=(observation,) * 32,
        cleanup_reference=CleanupReference(invocation_id="f" * 32),
    )
    header = OrdinaryHeader(
        request_id=2**64 - 1,
        verb="acknowledge",
        control_bytes=131072,
        execution_bytes=1048576,
    )

    close = ENVELOPE.dump_json(CloseReply(resource_id="e" * 32, report=report))
    observed = ENVELOPE.dump_json(
        OrdinaryReply(
            request_id=2**64 - 1,
            reply=SuccessReply(value=(observation,) * 256),
        )
    )

    assert len(close) <= CLOSURE_REPORT_BYTES
    assert len(observed) <= reply_reservation("observe", LifetimeLimits())
    assert len(HEADER.dump_json(header)) <= HEADER_BYTES
    assert len(identity.model_dump_json().encode()) + 256 <= MEMBER_CONTROL_BYTES
    publisher = identity.model_copy(update={"leads_group": False})
    assert len(publisher.model_dump_json().encode()) <= JOURNAL_PUBLISHER_IDENTITY_BYTES
    leaf = report.model_copy(update={"samples": (observation,), "unresolved_count": 1})
    assert len(leaf.model_dump_json().encode()) <= STAGED_PI_LEAF_REPORT_BYTES


@pytest.mark.asyncio
async def test_prepaid_control_capacity_refuses_before_effect_and_keeps_close_usable(
    tmp_path: Path,
) -> None:
    clock = ControlledLifetimeClock()
    owner = ParentLifetime(
        clock=clock,
        limits=limits().model_copy(update={"max_control_recovery_bytes": 100000}),
        launcher=installed_launcher(tmp_path),
    )
    admitted: list[Reservation] = []
    refusal = None

    try:
        await owner.ready()
        while refusal is None:
            try:
                admitted.append(
                    await owner.reserve(
                        ReservationRequest(
                            operation_id=new_operation_id(),
                            kind=ResourceKind.TEMPORARY_TREE,
                        )
                    )
                )
            except LifetimeError as error:
                refusal = error.reason
        before = tuple(owner.records)
        report = await asyncio.wait_for(owner.close(None), 5)

        assert refusal is LifetimeReason.CAPACITY_EXCEEDED
        assert 0 < len(admitted) < owner.limits.max_resource_records
        assert len(before) == len(admitted)
        assert (
            owner.control_bytes + owner.mutations.inventory().journal_bytes
            <= owner.limits.max_control_recovery_bytes
        )
        assert owner.control_bytes >= (len(admitted) + 1) * CLOSURE_CONTROL_BYTES
        assert report.state is CleanupOutcome.CLOSED
        assert not owner.ordinary_slots
    finally:
        await dispose_test_owner(owner, clock)


class ProbeInput(BoundaryModel):
    text: str


class CheckpointProbeParent(ParentLifetime):
    async def publish_probe(self, record: ResourceRecord, deadline: int) -> None:
        self._fence({record.entry.resource_id})
        await self._persist_pi_settlement(record, (record,), deadline)

    def probe_control(self, capacity: int) -> None:
        _, framing = request_size(ProbeInput(text=""))
        assert capacity > framing
        request = ProbeInput(text="a" * (capacity - framing))
        self._reserve_direct_input(request).transfer()

    async def publish_again(self) -> None:
        await self._persist(self.deadline())

    def release_probe(self, record: ResourceRecord) -> None:
        self._credit_pi_settlement((record,))

    def start_waiting_probe(
        self, original: ResourceRecord, successor: Reservation
    ) -> asyncio.Task[Result]:
        request = ReservationRequest(
            operation_id=new_operation_id(), kind=ResourceKind.TEMPORARY_TREE
        )

        async def publish() -> Result:
            await self.publish_probe(original, self.deadline())
            return successor

        return self._operation(
            ("reserve", request.operation_id),
            request,
            successor.token.resource_id,
            publish(),
        )


class DelayedPiJournal(CheckpointProbeParent):
    def __init__(self, root: Path, clock: ControlledLifetimeClock) -> None:
        super().__init__(
            clock=clock, launcher=installed_launcher(root), limits=limits()
        )
        self.checkpoint_entered = asyncio.Event()
        self.competing_entered = asyncio.Event()
        self.continue_checkpoint = asyncio.Event()

    async def _publish_journal(
        self, snapshot: JournalSnapshot, deadline: int, *, publisher_bytes: int = 0
    ) -> None:
        if publisher_bytes:
            self.checkpoint_entered.set()
            await self.continue_checkpoint.wait()
        await super()._publish_journal(
            snapshot, deadline, publisher_bytes=publisher_bytes
        )

    async def _persist(self, deadline: int) -> None:
        if self._pi_publication is not None:
            self.competing_entered.set()
        await super()._persist(deadline)


@pytest.mark.asyncio
@pytest.mark.parametrize("close_at", ["before", "during", "late"])
async def test_pi_checkpoint_orders_competing_journal_and_replays_close(
    tmp_path: Path, close_at: str
) -> None:
    clock = ControlledLifetimeClock()
    owner = DelayedPiJournal(tmp_path, clock)
    try:
        await owner.ready()
        tree = await owner.reserve(
            ReservationRequest(
                operation_id=new_operation_id(), kind=ResourceKind.TEMPORARY_TREE
            )
        )
        root = await owner.acquire(
            tree.token, new_operation_id(), TemporaryTreeRequest()
        )
        await owner.acknowledge(tree.token, root.operation_id, root.revision)
        child = await owner.reserve(
            ReservationRequest(
                operation_id=new_operation_id(),
                kind=ResourceKind.PROCESS_DOMAIN,
                parent_resource_id=tree.token.resource_id,
            )
        )
        resource = child.token.resource_id
        acquired = await owner.acquire(
            child.token,
            new_operation_id(),
            ProcessLaunch(
                executable=sys.executable,
                argv=(sys.executable, "-c", "pass"),
                environment=(),
                working_directory_resource_id=tree.token.resource_id,
                stdin=None,
                stdout=None,
                stderr=None,
                domain=ProcessDomain.DETACHED,
            ),
        )
        await owner.acknowledge(child.token, acquired.operation_id, acquired.revision)
        record = owner.records[resource]
        assert record.process is not None
        deadline = owner.deadline()
        await record.process.settle(deadline)
        record.process.release(deadline)
        if close_at == "before":
            closed = await owner.close(resource)
            assert closed.state is CleanupOutcome.CLOSED
        before_checkpoint = record.entry

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            write = tasks.create_task(owner.publish_probe(record, deadline))
            try:
                await owner.checkpoint_entered.wait()
                request = ReservationRequest(
                    operation_id=new_operation_id(), kind=ResourceKind.TEMPORARY_TREE
                )
                assert (
                    owner.charged_journal_bytes
                    > owner.mutations.inventory().journal_bytes
                )
                competing = tasks.create_task(owner.reserve(request))
                await owner.competing_entered.wait()
                (observed,) = await owner.observe(resource)
                assert observed.state is before_checkpoint.state
                assert not competing.done()
                if close_at == "during":
                    closing = owner.request_close(resource)
                    assert owner.request_close(resource) is closing
                    assert not closing.done()
            finally:
                owner.continue_checkpoint.set()
            await write
            await competing

        if close_at != "late":
            report = await owner.close(resource)
            assert report.state is CleanupOutcome.CLOSED
            assert report is owner.request_close(resource).result()
        saved = JournalSnapshot.model_validate_json(
            journal_file(tmp_path, owner.invocation_id).read_bytes()
        )
        (saved_record,) = [
            entry for entry in saved.entries if entry.resource_id == resource
        ]
        assert saved_record.state is ResourceState.CLOSED
        assert saved_record.registration == acquired.registration
        assert record.pi_closed_revision is not None
        assert saved.revision > record.pi_closed_revision
        members = record.member_capacity
        assert members > 0
        assert record.pi_role is None
        previous_charge = owner.control_bytes
        owner.release_probe(record)
        assert record.member_capacity == 0
        assert owner.control_bytes == previous_charge - members * MEMBER_CONTROL_BYTES
        if close_at == "before":
            assert saved_record == before_checkpoint
            assert saved_record.revision == record.pi_closed_revision

        if close_at == "late":
            owner.retain_unverified_resources()
            assert (await owner.close(None)).state is CleanupOutcome.UNKNOWN
            late = owner.request_close(resource)
            report = await asyncio.shield(late)
            assert report.state is CleanupOutcome.UNKNOWN
            assert report.unresolved_count == 0
            assert not report.samples
            assert report is owner.request_close(resource).result()
    finally:
        await dispose_test_owner(owner, clock)


@pytest.mark.asyncio
async def test_unconfirmed_pi_checkpoint_retains_admission_charge_and_close_owner(
    tmp_path: Path,
) -> None:
    with ExitStack() as resources:
        barrier = stall_barrier(resources, tmp_path)
        launcher: IOHelperLauncher = barrier.launcher(phase="after", pause_at=4)
        clock = ControlledLifetimeClock()
        owner = CheckpointProbeParent(clock=clock, launcher=launcher, limits=limits())
        try:
            async with asyncio.timeout(10):
                request = ReservationRequest(
                    operation_id=new_operation_id(), kind=ResourceKind.TEMPORARY_TREE
                )
                original = await owner.reserve(request)
                successor = await owner.reserve(
                    request.model_copy(update={"operation_id": new_operation_id()})
                )
                saved = owner.mutations.snapshot
                assert saved is not None
                record = owner.records[original.token.resource_id]
                publishing = owner.start_waiting_probe(record, successor)
                actual = SystemClock()
                resources.enter_context(
                    await barrier.entered(actual.monotonic_ns() + 5_000_000_000, actual)
                )
                helper = owner.mutations.helpers[-1]
                origin = owner.mutations.origins[helper]
                written = JournalSnapshot.model_validate_json(
                    journal_file(tmp_path, owner.invocation_id).read_bytes()
                )
                assert written.revision > saved.revision
                assert owner.mutations.snapshot is saved
                owner.request_close(successor.token.resource_id)
                control = owner.records[successor.token.resource_id].cleanup
                assert control is not None
                assert origin.final == control.final

                charged = owner.charged_journal_bytes
                available_with_old_journal = (
                    owner.limits.max_control_recovery_bytes
                    - owner.control_bytes
                    - owner.input_control_bytes
                    - owner.mutations.inventory().journal_bytes
                )
                with pytest.raises(LifetimeError) as waiting:
                    owner.probe_control(available_with_old_journal)
                assert waiting.value.reason is LifetimeReason.CAPACITY_EXCEEDED
                publishing.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await publishing
                assert not helper.closed
                assert owner.mutations.snapshot is saved
                assert not owner.admission_open
                assert record.pi_closed_revision is None
                assert owner.charged_journal_bytes == charged
                with pytest.raises(LifetimeError) as failed:
                    owner.probe_control(available_with_old_journal)
                assert failed.value.reason is LifetimeReason.CAPACITY_EXCEEDED
                with pytest.raises(LifetimeError) as blocked:
                    await owner.publish_again()
                assert blocked.value.reason is LifetimeReason.JOURNAL_UNAVAILABLE
                assert written == JournalSnapshot.model_validate_json(
                    journal_file(tmp_path, owner.invocation_id).read_bytes()
                )
        finally:
            await dispose_test_owner(owner, clock)
