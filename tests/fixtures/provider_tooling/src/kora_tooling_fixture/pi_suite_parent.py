import asyncio
import json
from typing import ClassVar

from kora.cli.conformance import CommandResult
from kora.conformance.command import ConformanceCommand
from kora.conformance.controllers import HELPER_ORIGIN_BYTES
from kora.conformance.lifetime import (
    CLEANUP_DRIVER_BYTES,
    CLOSURE_CONTROL_BYTES,
    STAGED_PI_LEAF_REPORT_BYTES,
    LifetimeError,
    ParentLifetime,
    ResourceRecord,
)
from kora.conformance.result import ChildInput
from kora.plugins.runtime.local.pi_read_session import pi_feedback
from kora.plugins.runtime.local.pi_read_stage import PI_SUITE_ATTEMPTS, PI_SUITE_READS
from kora.protocols.lifetime import (
    CleanupOutcome,
    LifetimeReason,
    LocalRuntimeRegistration,
    OriginalOutcome,
    ProcessRegistration,
)

from .pi_lifetime_parent import ObservedSettlementParent, main


class SuiteParent(ObservedSettlementParent):
    observed: tuple[tuple[str, int, int, int | None], ...] = ()
    highest_control: int = 0

    refused_successor: bool = False

    async def _settle_pi_predecessor(
        self, record: ResourceRecord, deadline: int
    ) -> None:
        try:
            await super()._settle_pi_predecessor(record, deadline)
        except LifetimeError as refused:
            self.refused_successor = (
                record.pi_closed_revision is not None
                and refused.reason is LifetimeReason.EFFECT_UNSETTLED
            )
            raise

    def _require_journal_capacity(self, journal_bytes: int) -> None:
        super()._require_journal_capacity(journal_bytes)
        self.highest_control = max(
            self.highest_control,
            journal_bytes + self.control_bytes + self.input_control_bytes,
        )

    def _credit_pi_settlement(self, scope: tuple[ResourceRecord, ...]) -> None:
        previous = self.settlement_credits
        super()._credit_pi_settlement(scope)
        assert self.settlement_credits == previous + 1
        runtime, *leaves = scope
        saved = self.mutations.snapshot
        assert saved is not None
        assert saved.format == 2
        assert saved.staged is not None
        assert saved.staged.runtime == runtime.entry.resource_id
        fixture = self.records[saved.staged.fixture].entry.registration
        assert isinstance(fixture, ProcessRegistration)
        assert runtime.supervisor is not None
        assert runtime.supervisor.stage is not None
        assert runtime.supervisor.stage.fixture == fixture.process
        binding = runtime.entry.registration
        assert isinstance(binding, LocalRuntimeRegistration)
        assert binding.binding.attempt_id == PI_SUITE_ATTEMPTS[previous]
        process_ids: dict[str, int] = {}
        for leaf in leaves:
            registration = leaf.entry.registration
            role = leaf.pi_role
            assert role is not None
            assert isinstance(registration, ProcessRegistration)
            process_ids[role] = registration.process.pid
        assert ("read" in process_ids) == (binding.binding.attempt_id in PI_SUITE_READS)
        self.observed += (
            (
                binding.binding.attempt_id,
                binding.runner.process.pid,
                process_ids["sdk"],
                process_ids.get("read"),
            ),
        )


class SuiteCommand(ConformanceCommand):
    _lifetime_type: ClassVar[type[ParentLifetime]] = SuiteParent

    async def run(self, request: ChildInput) -> CommandResult:
        owner = self.owner
        ordinary_control = (
            CLOSURE_CONTROL_BYTES
            + CLEANUP_DRIVER_BYTES
            + (owner.limits.max_outstanding_operations + 1) * HELPER_ORIGIN_BYTES
        )
        assert owner.control_bytes == ordinary_control + 65_536 + 149_760
        result = await super().run(request)
        if result.outcome is not OriginalOutcome.COMPLETE:
            if (
                result.outcome is OriginalOutcome.FAILED
                and isinstance(owner, SuiteParent)
                and owner.refused_successor
            ):
                assert result.cleanup is not None
                assert result.cleanup.state is CleanupOutcome.UNKNOWN
                assert owner.pi_stage is not None
                await self.report(owner)
            return result
        assert isinstance(owner, SuiteParent)
        assert result.completed == result.expected == 10
        assert result.cleanup is not None
        assert result.cleanup.state is CleanupOutcome.CLOSED
        inventory = owner.inventory()
        assert inventory.resources == 42
        assert inventory.retained_processes == inventory.retained_trees == 0
        assert inventory.pending_operations == inventory.endpoint_count == 0
        assert owner.settlement_credits == len(PI_SUITE_ATTEMPTS)
        assert len(owner.settled_leaves) == len(PI_SUITE_ATTEMPTS) + len(PI_SUITE_READS)
        assert 0 < owner.highest_control <= 1_048_576
        for leaf in owner.settled_leaves:
            late = owner.request_close(leaf)
            report = await asyncio.shield(late)
            assert owner.request_close(leaf) is late
            assert report.state is CleanupOutcome.CLOSED
            assert report.resource_id == leaf
            assert len(report.model_dump_json().encode()) <= STAGED_PI_LEAF_REPORT_BYTES
        await self.report(owner)
        return result

    async def report(self, owner: SuiteParent) -> None:
        assert owner.pi_stage is not None
        async with asyncio.timeout(5), pi_feedback(owner.pi_stage) as endpoint:
            await asyncio.get_running_loop().sock_sendall(
                endpoint,
                json.dumps(
                    {
                        "settled": owner.observed,
                        "records": owner.inventory().resources,
                        "observed_control": owner.highest_control,
                    }
                ).encode()
                + b"\n",
            )


if __name__ == "__main__":
    raise SystemExit(main(SuiteCommand, pi_suite=True))
