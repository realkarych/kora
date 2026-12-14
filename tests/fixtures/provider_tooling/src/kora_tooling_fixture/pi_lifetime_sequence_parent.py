import asyncio
import json
from typing import ClassVar

import pytest

from kora.cli.conformance import CommandResult
from kora.conformance.command import ConformanceCommand
from kora.conformance.journal import JournalSnapshot
from kora.conformance.lifetime import (
    LifetimeError,
    ParentLifetime,
    ResourceRecord,
    Result,
    request_size,
)
from kora.conformance.result import ChildInput
from kora.plugins.runtime.local.pi_read_session import pi_feedback
from kora.plugins.runtime.local.pi_read_stage import PI_TEXT_ATTEMPTS
from kora.protocols.lifetime import (
    LifetimeReason,
    LocalRuntimeLaunch,
    LocalRuntimeRegistration,
    ProcessRegistration,
    ResourceState,
)

from .pi_lifetime_parent import ObservedSettlementParent, main


class ObservedSequenceParent(ObservedSettlementParent):
    _reported: set[bool] | None = None

    async def _report(self, payload: bytes, deadline: int) -> None:
        assert self.pi_stage is not None
        async with (
            asyncio.timeout(
                max(0, (deadline - self.clock.monotonic_ns()) / 1_000_000_000)
            ),
            pi_feedback(self.pi_stage) as endpoint,
        ):
            await asyncio.get_running_loop().sock_sendall(endpoint, payload + b"\n")

    async def _managed_command(
        self, runtime: ResourceRecord, supervisor: ProcessRegistration
    ) -> None:
        await super()._managed_command(runtime, supervisor)
        controller = runtime.supervisor
        assert controller is not None
        stage = controller.stage
        assert stage is not None
        if stage.binding.attempt_id == PI_TEXT_ATTEMPTS[1] and controller.confirmed:
            assert self.settlement_credits == 1
            assert runtime.pi_sdk is not None
            sdk = self.records[runtime.pi_sdk].entry.registration
            assert isinstance(sdk, ProcessRegistration)
            await self._report(
                json.dumps(
                    {
                        "confirmed": stage.binding.attempt_id,
                        "sdk": sdk.model_dump(mode="json"),
                    }
                ).encode(),
                stage.cutoff_ns,
            )

    async def _wait_pi_progress(
        self, pending: set[asyncio.Future[None] | asyncio.Task[Result]], deadline: int
    ) -> None:
        reported = self._reported
        if reported is None:
            self._reported = reported = set[bool]()
        original = self.records[self._pi_leased[-1]]
        fenced = original.registry_fenced
        if fenced not in reported:
            reported.add(fenced)
            task = asyncio.current_task()
            call = next(op for op in self.operations.values() if op.task is task)
            assert isinstance(call.request, LocalRuntimeLaunch)
            assert call.request.binding.attempt_id == PI_TEXT_ATTEMPTS[1]
            assert call.resource_id is not None
            successor = self.records[call.resource_id]
            assert successor.entry.state is ResourceState.RESERVED
            assert successor.entry.acquisition_id is None
            assert successor.process is None
            assert successor.member_capacity == 0
            with pytest.raises(LifetimeError) as ordinary:
                self._require_pi_launch_route(
                    call.request.binding.attempt_id, staged=False
                )
            assert ordinary.value.reason is LifetimeReason.IDENTITY_MISMATCH
            assert self.transport_pending > 0
            assert any(slot.wire and slot.task is task for slot in self.ordinary_slots)
            execution, charged = request_size(call.request)
            assert execution
            assert charged > 0
            assert self.execution_bytes == sum(
                size
                for op in self.operations.values()
                for is_execution, size in (request_size(op.request),)
                if is_execution
            )
            runner = original.entry.registration
            assert isinstance(runner, LocalRuntimeRegistration)
            sdk = (
                None
                if original.pi_sdk is None
                else self.records[original.pi_sdk].entry.registration
            )
            assert sdk is None or isinstance(sdk, ProcessRegistration)
            await self._report(
                json.dumps(
                    {
                        "waiting": call.request.binding.attempt_id,
                        "fenced": fenced,
                        "runner": runner.runner.process.pid,
                        "previous": runner.binding.state_root_resource_id,
                        "next": call.request.binding.state_root_resource_id,
                        "sdk": None if sdk is None else sdk.model_dump(mode="json"),
                        "charged": charged,
                    }
                ).encode(),
                deadline,
            )
        try:
            await super()._wait_pi_progress(pending, deadline)
        except LifetimeError:
            if self._pi_stage_stopped.is_set():
                assert len(self._pi_leased) == 1
                call = next(
                    op
                    for op in self.operations.values()
                    if op.task is asyncio.current_task()
                )
                assert call.resource_id is not None
                successor = self.records[call.resource_id]
                assert successor.entry.acquisition_id is None
                assert successor.process is None
                assert successor.member_capacity == 0
                await self._report(b'{"staged_stop":true}', deadline)
            raise


class ScopedStopParent(ObservedSequenceParent):
    async def _wait_pi_progress(
        self, pending: set[asyncio.Future[None] | asyncio.Task[Result]], deadline: int
    ) -> None:
        original = self.records[self._pi_leased[-1]]
        if original.registry_fenced and not self._pi_stage_stopped.is_set():
            scoped = self.request_close(original.entry.resource_id)
            assert not scoped.done()
            assert not self.closure_started.is_set()
        await super()._wait_pi_progress(pending, deadline)


class PublicationStopParent(ObservedSequenceParent):
    def assert_only_original_admitted(self) -> None:
        assert self.settlement_credits == 0
        assert len(self._pi_leased) == 1

    async def _publish_journal(
        self, snapshot: JournalSnapshot, deadline: int, *, publisher_bytes: int = 0
    ) -> None:
        await super()._publish_journal(
            snapshot, deadline, publisher_bytes=publisher_bytes
        )
        if publisher_bytes and not self.closure_started.is_set():
            publication = self._pi_publication
            assert publication is not None
            original = self.records[publication.runtime_id]
            closing = self.request_close(original.entry.resource_id)
            assert not closing.done()
            assert original.pi_closed_revision is None
            assert self._pi_waiting is not None
            successor = self.records[self._pi_waiting]
            assert successor.entry.state is ResourceState.RESERVED
            assert successor.entry.acquisition_id is None
            assert successor.process is None
            await self._report(b'{"publication_stop":true}', deadline)


class SequenceCommand(ConformanceCommand):
    _lifetime_type: ClassVar[type[ParentLifetime]] = ObservedSequenceParent


class ScopedStopCommand(ConformanceCommand):
    _lifetime_type: ClassVar[type[ParentLifetime]] = ScopedStopParent


class PublicationStopCommand(ConformanceCommand):
    _lifetime_type: ClassVar[type[ParentLifetime]] = PublicationStopParent

    async def run(self, request: ChildInput) -> CommandResult:
        result = await super().run(request)
        assert isinstance(self.owner, PublicationStopParent)
        self.owner.assert_only_original_admitted()
        return result


if __name__ == "__main__":
    raise SystemExit(main(SequenceCommand, pi_text_sequence=True))
