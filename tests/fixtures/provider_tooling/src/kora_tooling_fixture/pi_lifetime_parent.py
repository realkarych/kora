import asyncio
import os
import socket
import stat
import sys
from pathlib import Path

from kora.__main__ import CLI_COMPONENT, CONFORMANCE_FINISHED, run_interruptible
from kora.cli.conformance import CommandResult
from kora.conformance.command import ConformanceCommand
from kora.conformance.result import ChildInput, InputFiles
from kora.observability import LoggingSettings, configure_process
from kora.plugins.harness.pi.installation import verify_pi_installation
from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_FIXTURES,
    PI_TEXT_FIXTURES,
    PiReadInputs,
)
from kora.protocols.common import BoundaryModel
from kora.protocols.lifetime import OriginalOutcome
from kora.protocols.metadata import ProtocolName
from kora.protocols.time import SystemClock
from kora.runner.filesystem import DirectoryAnchor

DARWIN_TCP_CONNECTION_INFO: int = 0x106
DARWIN_TCP_LISTEN: bytes = b"\x01"


class ParentInput(BoundaryModel):
    inputs: PiReadInputs
    descriptor: int
    listener: tuple[int, int, int]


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
        name="launching",
        fixtures=PI_TEXT_FIXTURES if pi_text_sequence else PI_READ_FIXTURES,
        files=InputFiles(configuration=config, fixture_data=data),
        harness_output_profile="terminal-text" if pi_text_sequence else None,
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
        ).run(request)
        diagnostics.logger(CLI_COMPONENT).emit(
            CONFORMANCE_FINISHED,
            **result.model_dump(exclude={"cleanup"}, exclude_none=True, mode="json"),
        )
        return result
    finally:
        diagnostics.shutdown()


def main(
    command_type: type[ConformanceCommand] = ConformanceCommand,
    *,
    pi_text_sequence: bool = False,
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
