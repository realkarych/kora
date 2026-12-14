import asyncio
import json
import os
import signal
import socket
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from kora.conformance.harness import HarnessCase, HarnessCaseContext
from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_FILE,
    PI_READ_TEXT,
    PI_TEXT_ATTEMPTS,
    PiTextAttempt,
)
from kora.plugins.runtime.local.runtime import LocalRuntime, LocalRuntimeConfiguration
from kora.protocols.common import ProtocolContext
from kora.protocols.lifetime import (
    ConformanceLifetime,
    ReservationRequest,
    ResourceKind,
    new_operation_id,
)
from kora.runner.registry import Running

from .launching_context import ContextOwner
from .launching_harness import Adapter


class PiReadContext(ContextOwner):
    @asynccontextmanager
    async def context(
        self, case: HarnessCase, protocol: ProtocolContext
    ) -> AsyncGenerator[HarnessCaseContext]:
        if not self.reported:
            self.reported = True
            assert self.mode == "success"
            assert self.lifetime is not None
            assert self.feedback is not None
            await run_case(self, self.lifetime, self.feedback, protocol)
        async with super().context(case, protocol) as context:
            yield context


def mark_fixture(
    enabled: bool,
    feedback: str,
    attempt: PiTextAttempt | None,
    mark: Literal[b"A", b"C"],
) -> None:
    if not enabled or attempt not in (None, PI_TEXT_ATTEMPTS[1]):
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.setblocking(False)
            sender.sendto(mark, str(Path(feedback).with_name("fx")))
    except (OSError, ValueError):
        return


async def run_case(
    owner: ContextOwner,
    lifetime: ConformanceLifetime,
    feedback: str,
    protocol: ProtocolContext,
    *,
    attempt: PiTextAttempt | None = None,
) -> None:
    context = replace(protocol, attempt_id=None, request_digest=None)
    tree = await lifetime.reserve(
        ReservationRequest(
            operation_id=new_operation_id(), kind=ResourceKind.TEMPORARY_TREE
        )
    )
    root, registration = await owner.acquire_tree(lifetime, tree.token)
    checkout = root / "checkout"
    checkout.mkdir(mode=0o700)
    (root / "pi-home").mkdir(mode=0o700)
    if attempt is None:
        (checkout / PI_READ_FILE).write_text(PI_READ_TEXT)
    async with asyncio.timeout(28):
        runtime = await LocalRuntime.open(
            LocalRuntimeConfiguration(state_root=str(root)),
            context,
            socket_directory=Path(feedback).parent / "sockets",
            conformance=(lifetime, registration),
        )
        try:
            handle = (
                await runtime.submit_pi_read_fixture(context)
                if attempt is None
                else await runtime.submit_pi_text_fixture(attempt, context)
            )
            entry = runtime.registry.entry(runtime.registry.key(handle.attempt_id))
            assert isinstance(entry, Running)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as reporter:
                reporter.setblocking(False)
                loop = asyncio.get_running_loop()
                await loop.sock_connect(reporter, feedback)
                evidence: dict[str, int | str] = {
                    "fixture": os.getpid(),
                    "runner": entry.runner.pid,
                    "root": str(root),
                }
                if attempt is not None:
                    evidence["attempt"] = attempt
                await loop.sock_sendall(reporter, json.dumps(evidence).encode() + b"\n")
                decision = await loop.sock_recv(reporter, 1)
                if decision == b"x":
                    os.kill(os.getpid(), signal.SIGKILL)
                assert decision == b"a"
                mark_fixture(owner.observe_pi_fixture, feedback, attempt, b"A")
        finally:
            await runtime.close()
            mark_fixture(owner.observe_pi_fixture, feedback, attempt, b"C")


@pytest.fixture
def kora_conformance_adapter() -> Adapter:
    return Adapter(PiReadContext())
