import asyncio
import os
import signal
import socket
import sys
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

from kora.cli import CLI_COMPONENT
from kora.cli.conformance import CommandResult
from kora.conformance.diagnostics import RemovalPhase
from kora.conformance.lifetime import ParentLifetime
from kora.observability import Level, LoggingSettings, configure_process
from kora.protocols.lifetime import CleanupOutcome, OriginalOutcome
from kora.protocols.time import SystemClock


def utc_now() -> datetime:
    return datetime.now(UTC)


async def run(home: Path, mode: str) -> None:
    sys.path.append(str(Path(__file__).resolve().parents[2]))
    from tests.conformance.lifetime_support import (
        ControlledLifetimeClock,
        dispose_test_owner,
        limits,
        read_probe,
        stall_barrier,
    )
    from tests.support.event_loop import turn

    levels = {} if mode == "disabled" else {"conformance.lifetime": Level.DEBUG}
    diagnostics = configure_process(
        CLI_COMPONENT,
        LoggingSettings(component_levels=levels),
        "final-removal",
        utc_now,
    )
    clock = ControlledLifetimeClock()
    actual = SystemClock()
    with ExitStack() as resources:
        barrier = stall_barrier(resources, home)
        owner = ParentLifetime(
            await_command_outcome=True,
            clock=clock,
            limits=limits(),
            launcher=barrier.launcher(
                phase="before" if mode == "fallback" else "after",
                pause_at=4,
                resist_term=mode in {"kill", "nonzero_after_term"},
            ),
        )
        try:
            await asyncio.wait_for(owner.ready(), 5)
            directory = owner.mutations.directory
            root = owner.mutations.root
            assert directory is not None
            assert root is not None
            owner.finalize_command_outcome(OriginalOutcome.FAILED)
            closing = owner.request_close(None)
            control = owner.invocation_cleanup
            if mode == "early":
                clock.advance(control.final - clock.monotonic_ns())
                assert not control.removing_root
                result = await asyncio.wait_for(asyncio.shield(closing), 5)
            else:
                deadline = actual.monotonic_ns() + 5_000_000_000
                writer = resources.enter_context(
                    await barrier.entered(deadline, actual)
                )
                helper = owner.mutations.helpers[-1]
                assert control.removing_root
                assert not helper.anchor.exited
                assert not closing.done()
                observation = control.final_removal
                if mode == "disabled":
                    assert observation is None
                else:
                    assert observation is not None
                    if mode == "fallback":
                        helper.endpoint.shutdown(socket.SHUT_RD)
                        while owner.cleanup_effect is not None:
                            assert actual.monotonic_ns() < deadline
                            await turn()
                        assert not helper.closed
                    else:
                        while observation.reply is RemovalPhase.UNCONFIRMED:
                            assert actual.monotonic_ns() < deadline
                            await turn()
                        assert observation.reply is RemovalPhase.BEFORE
                if mode in {"positive", "fallback"}:
                    writer.close()
                elif mode == "nonzero_exit":
                    assert writer.write(b"x") == 1
                elif mode in {"term", "kill", "nonzero_after_term"}:
                    origin = owner.mutations.origins[helper]
                    assert origin.term is not None
                    assert origin.kill is not None
                    clock.advance(origin.term - clock.monotonic_ns())
                    if mode != "term":
                        assert await read_probe(
                            barrier.reading, deadline, actual
                        ) == bytes((signal.SIGTERM,))
                        assert not helper.anchor.exited
                        if mode == "kill":
                            clock.advance(origin.kill - clock.monotonic_ns())
                        else:
                            assert writer.write(b"x") == 1
                else:
                    clock.advance(control.final - clock.monotonic_ns())
                result = await asyncio.wait_for(asyncio.shield(closing), 5)
                if mode == "positive":
                    assert observation is not None
                    assert observation.reap is RemovalPhase.BEFORE
                    assert observation.release is RemovalPhase.BEFORE
                    assert owner.mutations.claim is None
                    assert directory.closed
                    assert root.closed
                if mode in {
                    "fallback",
                    "nonzero_exit",
                    "term",
                    "kill",
                    "nonzero_after_term",
                }:
                    assert observation is not None
                    assert helper.final_removal is observation
                    if mode == "fallback":
                        assert observation.reply is RemovalPhase.UNCONFIRMED
                    assert observation.reap is RemovalPhase.NONZERO_BEFORE
                    assert observation.release is RemovalPhase.UNCONFIRMED
                    assert helper.closed
                    assert helper.channel.closed
                    assert helper.anchor.exited
                    expected_status = {"term": -signal.SIGTERM, "kill": -signal.SIGKILL}
                    assert helper.process.returncode == expected_status.get(mode, 1)
                    assert owner.mutations.claim is not None
                    assert not directory.closed
                    assert not root.closed
                if mode in {"held", "disabled"}:
                    assert not helper.closed
                    writer.close()
                    assert await asyncio.wait_for(helper.settle(control.final + 1), 5)
            assert result.state is (
                CleanupOutcome.CLOSED if mode == "positive" else CleanupOutcome.UNKNOWN
            )
            report = CommandResult(
                outcome=result.original_outcome,
                reason="refused"
                if result.state is CleanupOutcome.CLOSED
                else "cleanup_unknown",
                invocation_id=result.invocation_id,
                cleanup=result,
            )
            os.write(1, report.model_dump_json().encode())
        finally:
            try:
                await dispose_test_owner(owner, clock)
                assert owner.inventory().helpers.directory_descriptors == 0
                assert owner.inventory().helpers.claim_descriptors == 0
            finally:
                diagnostics.shutdown()


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1]), sys.argv[2]))
