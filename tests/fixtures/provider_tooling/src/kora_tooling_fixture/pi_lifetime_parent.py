import asyncio
import os
import socket
import stat
import sys
from pathlib import Path
from typing import ClassVar

from kora.__main__ import CLI_COMPONENT, CONFORMANCE_FINISHED, run_interruptible
from kora.cli.conformance import CommandResult
from kora.conformance.command import ConformanceCommand
from kora.conformance.lifetime import (
    CLOSURE_REPORT_BYTES,
    MEMBER_CONTROL_BYTES,
    STAGED_PI_LEAF_REPORT_BYTES,
    ParentLifetime,
    ResourceRecord,
)
from kora.conformance.result import ChildInput, InputFiles
from kora.observability import LoggingSettings, configure_process
from kora.plugins.harness.pi.installation import verify_pi_installation
from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_FIXTURES,
    PI_SUITE_FIXTURES,
    PI_TEXT_FIXTURES,
    PiReadInputs,
)
from kora.protocols.common import BoundaryModel
from kora.protocols.lifetime import (
    LocalRuntimeRegistration,
    OriginalOutcome,
    ResourceId,
    ResourceState,
)
from kora.protocols.metadata import ProtocolName
from kora.protocols.time import SystemClock
from kora.runner.filesystem import DirectoryAnchor

DARWIN_TCP_CONNECTION_INFO: int = 0x106
DARWIN_TCP_LISTEN: bytes = b"\x01"


class ParentInput(BoundaryModel):
    inputs: PiReadInputs
    descriptor: int
    listener: tuple[int, int, int]


class ObservedSettlementParent(ParentLifetime):
    settlement_credits: int = 0
    settled_leaves: tuple[ResourceId, ...] = ()

    def _credit_pi_settlement(self, scope: tuple[ResourceRecord, ...]) -> None:
        runtime, *leaves = scope
        registration = runtime.entry.registration
        assert isinstance(registration, LocalRuntimeRegistration)
        root = self.records[registration.binding.state_root_resource_id]
        assert root.directory is not None
        assert not root.directory.closed
        assert root.entry.state is ResourceState.ACTIVE
        assert runtime.entry.state is not ResourceState.CLOSED
        assert runtime.registry_fenced
        assert runtime.process is not None
        assert runtime.process.closed
        assert runtime.process.returncode is not None
        assert leaves
        assert all(
            leaf.recovered is not None and leaf.recovered.closed for leaf in leaves
        )
        assert runtime.supervisor is not None
        assert runtime.supervisor.stage is not None
        assert {leaf.pi_role for leaf in leaves} == set(runtime.supervisor.stage.roles)
        saved = self.mutations.snapshot
        assert saved is not None
        selected = {record.entry.resource_id for record in scope}
        closed = {
            entry.resource_id: entry
            for entry in saved.entries
            if entry.resource_id in selected
        }
        before = self.control_bytes
        process_credit = (
            sum(record.member_capacity for record in scope) * MEMBER_CONTROL_BYTES
        )
        assert process_credit > 0
        report_credit = len(leaves) * (
            CLOSURE_REPORT_BYTES - STAGED_PI_LEAF_REPORT_BYTES
        )
        for record in scope:
            entry = closed[record.entry.resource_id]
            assert entry.state is ResourceState.CLOSED
            assert entry.registration == record.entry.registration
            assert entry.acquisition_id == record.entry.acquisition_id
        super()._credit_pi_settlement(scope)
        assert self.control_bytes == before - process_credit - report_credit
        super()._credit_pi_settlement(scope)
        assert self.control_bytes == before - process_credit - report_credit
        self.settlement_credits += 1
        self.settled_leaves += tuple(leaf.entry.resource_id for leaf in leaves)


class ReadSettlementCommand(ConformanceCommand):
    _lifetime_type: ClassVar[type[ParentLifetime]] = ObservedSettlementParent

    async def run(self, request: ChildInput) -> CommandResult:
        result = await super().run(request)
        if result.outcome is OriginalOutcome.COMPLETE:
            assert isinstance(self.owner, ObservedSettlementParent)
            assert self.owner.settlement_credits == 1
            assert len(self.owner.settled_leaves) == 2
            assert result.cleanup is not None
            for leaf in self.owner.settled_leaves:
                late = self.owner.request_close(leaf)
                report = await asyncio.shield(late)
                assert self.owner.request_close(leaf) is late
                assert report.state is result.cleanup.state
                assert report.resource_id == leaf
                assert not report.samples
                assert (
                    len(report.model_dump_json().encode())
                    <= STAGED_PI_LEAF_REPORT_BYTES
                )
        return result


class RetainedSettlementParent(ObservedSettlementParent):
    def _credit_pi_settlement(self, scope: tuple[ResourceRecord, ...]) -> None:
        super()._credit_pi_settlement(scope)
        self.retain_unverified_resources()


class RetainedSettlementCommand(ReadSettlementCommand):
    _lifetime_type: ClassVar[type[ParentLifetime]] = RetainedSettlementParent


def verify_listener(receipt: ParentInput) -> None:
    descriptor = receipt.descriptor
    if descriptor <= 3:
        raise ValueError("invalid_listener")
    try:
        os.set_inheritable(descriptor, False)
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISSOCK(metadata.st_mode)
            or (metadata.st_dev, metadata.st_ino, metadata.st_uid) != receipt.listener
        ):
            raise ValueError("invalid_listener")
        with socket.socket(fileno=os.dup(descriptor)) as observed:
            if (
                observed.family != socket.AF_INET
                or observed.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE)
                != socket.SOCK_STREAM
                or observed.getsockname() != ("127.0.0.1", receipt.inputs.port)
                or not is_listening(observed)
            ):
                raise ValueError("invalid_listener")
    finally:
        os.close(descriptor)


def is_listening(listener: socket.socket) -> bool:
    if sys.platform == "darwin":
        return (
            listener.getsockopt(socket.IPPROTO_TCP, DARWIN_TCP_CONNECTION_INFO, 1)
            == DARWIN_TCP_LISTEN
        )
    return listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) == 1


async def exercise(
    receipt: ParentInput,
    config: str,
    data: str,
    command_type: type[ConformanceCommand],
    *,
    pi_text_sequence: bool,
    pi_suite: bool,
) -> CommandResult:
    clock = SystemClock()
    verify_listener(receipt)
    installation = Path(receipt.inputs.installation)
    directory = DirectoryAnchor.open_path(installation)
    try:
        if directory.identity != receipt.inputs.identity:
            raise ValueError("invalid_installation")
        await asyncio.to_thread(
            verify_pi_installation,
            installation,
            clock.monotonic_ns() + 30_000_000_000,
            clock,
            expected_digest=receipt.inputs.manifest,
            expected_directory=receipt.inputs.identity,
        )
        directory.verify()
    finally:
        directory.close()
    request = ChildInput(
        protocol=ProtocolName.HARNESS,
        name="pi" if pi_suite else "launching",
        fixtures=PI_SUITE_FIXTURES
        if pi_suite
        else PI_TEXT_FIXTURES
        if pi_text_sequence
        else PI_READ_FIXTURES,
        files=InputFiles(configuration=config, fixture_data=data),
        harness_output_profile="terminal-text"
        if pi_text_sequence or pi_suite
        else None,
    )
    diagnostics = configure_process(
        CLI_COMPONENT, LoggingSettings(), os.urandom(16).hex(), clock.now
    )
    try:
        result = await command_type(
            diagnostics,
            pi_stage=receipt.inputs,
            clock=clock,
            pi_text_sequence=pi_text_sequence,
            pi_suite=pi_suite,
        ).run(request)
        diagnostics.logger(CLI_COMPONENT).emit(
            CONFORMANCE_FINISHED,
            **result.model_dump(exclude={"cleanup"}, exclude_none=True, mode="json"),
        )
        return result
    finally:
        diagnostics.shutdown()


def main(
    command_type: type[ConformanceCommand] = ReadSettlementCommand,
    *,
    pi_text_sequence: bool = False,
    pi_suite: bool = False,
) -> int:
    try:
        receipt, config, data = sys.argv[1:]
        inputs = ParentInput.model_validate_json(receipt)
        result, interrupted = asyncio.run(
            run_interruptible(
                exercise(
                    inputs,
                    config,
                    data,
                    command_type,
                    pi_text_sequence=pi_text_sequence,
                    pi_suite=pi_suite,
                )
            )
        )
    except (OSError, ValueError):
        result = CommandResult(outcome=OriginalOutcome.FAILED, reason="refused")
        interrupted = False
    if result is None:
        assert interrupted
        result = CommandResult(outcome=OriginalOutcome.CANCELLED, reason="cancelled")
    sys.stdout.write(result.model_dump_json() + "\n")
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
