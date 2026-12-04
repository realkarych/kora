import asyncio
import os
import signal
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import kora_capture as kora_capture
from kora.conformance.lifetime import LifetimeError, ParentLifetime
from kora.plugins.runtime.local.runtime import LocalRuntime, LocalRuntimeConfiguration
from kora.protocols.errors import KoraProtocolError
from kora.protocols.lifetime import (
    CleanupOutcome,
    LifetimeReason,
    LocalRuntimeBinding,
    LocalRuntimeLaunch,
    LocalRuntimeRegistration,
    ProcessDomain,
    ProcessLaunch,
    ProcessRegistration,
    ReservationRequest,
    ResourceKind,
    TemporaryTreeRegistration,
    TemporaryTreeRequest,
    new_operation_id,
)
from kora.protocols.time import SystemClock
from kora.runner.gate import LOCAL_SUPERVISOR_MODULE
from kora.runner.identity import IdentityState
from tests.conformance.lifetime_support import (
    ControlledLifetimeClock,
    dispose_test_owner,
    limits,
    owned_lifetime,
    stall_barrier,
)
from tests.plugins.runtime.local.test_command import command_workload
from tests.support.local_peers import until
from tests.support.local_runners import short_directory
from tests.support.local_runtime import runtime_context


@pytest.mark.asyncio
async def test_installed_local_runtime_owns_readiness_and_control_descriptors(
    tmp_path: Path,
) -> None:
    async with owned_lifetime(tmp_path) as parent:
        root = await parent.reserve(
            ReservationRequest(
                operation_id=new_operation_id(), kind=ResourceKind.TEMPORARY_TREE
            )
        )
        tree = await parent.acquire(
            root.token, new_operation_id(), TemporaryTreeRequest()
        )
        assert isinstance(tree.registration, TemporaryTreeRegistration)
        base = (
            tmp_path / "Library" / "Application Support"
            if sys.platform == "darwin"
            else tmp_path / "state"
        )
        path = (
            base
            / "kora"
            / "conformance"
            / parent.invocation_id
            / tree.registration.name
        )
        binding = LocalRuntimeBinding(
            execution_domain_id="domain",
            state_root_resource_id=root.token.resource_id,
            attempt_id="attempt",
            launch_nonce=new_operation_id(),
            request_digest="sha256:" + "1" * 64,
        )
        reservation = await parent.reserve(
            ReservationRequest(
                operation_id=new_operation_id(),
                kind=ResourceKind.LOCAL_RUNTIME_DOMAIN,
                parent_resource_id=root.token.resource_id,
                runtime_binding=binding,
            )
        )
        operation = new_operation_id()
        launch = LocalRuntimeLaunch(
            binding=binding,
            launch=ProcessLaunch(
                executable=sys.executable,
                argv=(
                    sys.executable,
                    "-I",
                    "-m",
                    LOCAL_SUPERVISOR_MODULE,
                    str(path),
                    binding.attempt_id,
                    binding.execution_domain_id,
                    binding.launch_nonce,
                ),
                environment=(),
                working_directory_resource_id=root.token.resource_id,
                stdin=None,
                stdout=None,
                stderr=None,
                domain=ProcessDomain.DETACHED,
            ),
        )
        reply = await parent.acquire(reservation.token, operation, launch)
        assert isinstance(reply.registration, LocalRuntimeRegistration)
        assert reply == await parent.acquire(reservation.token, operation, launch)
        pid = reply.registration.runner.process.pid
        assert parent.identities.read(pid).state is IdentityState.PRESENT
        conflicting = launch.model_copy(
            update={
                "binding": binding.model_copy(
                    update={"request_digest": "sha256:" + "2" * 64}
                )
            }
        )
        with pytest.raises(LifetimeError) as refused:
            await parent.acquire(reservation.token, operation, conflicting)
        assert refused.value.reason is LifetimeReason.IDENTITY_MISMATCH
        closing = parent.request_close(None)
        assert (await asyncio.wait_for(closing, 5)).state is CleanupOutcome.CLOSED
        assert parent.identities.read(pid).state is IdentityState.ABSENT
        assert not path.exists()


@pytest.mark.asyncio
async def test_installed_local_runtime_parent_refuses_uncertain_release(
    tmp_path: Path,
    kora_capture: Capture,
) -> None:
    with ExitStack() as held, short_directory() as sockets:
        barrier = stall_barrier(held, tmp_path)
        clock = ControlledLifetimeClock()
        parent = ParentLifetime(
            clock=clock,
            limits=limits(),
            launcher=barrier.launcher(pause_at=12, phase="before"),
        )
        runtime: LocalRuntime | None = None
        try:
            root = await parent.reserve(
                ReservationRequest(
                    operation_id=new_operation_id(), kind=ResourceKind.TEMPORARY_TREE
                )
            )
            tree = await parent.acquire(
                root.token, new_operation_id(), TemporaryTreeRequest()
            )
            assert isinstance(tree.registration, TemporaryTreeRegistration)
            await parent.acknowledge(root.token, tree.operation_id, tree.revision)
            base = (
                tmp_path / "Library" / "Application Support"
                if sys.platform == "darwin"
                else tmp_path / "state"
            )
            path = (
                base
                / "kora"
                / "conformance"
                / parent.invocation_id
                / tree.registration.name
            )
            ctx = runtime_context(kora_capture)
            runtime = await LocalRuntime.open(
                LocalRuntimeConfiguration(state_root=str(path)),
                ctx,
                socket_directory=sockets,
                conformance=(parent, tree.registration),
            )
            attempt = "attempt-1"
            workload = command_workload(
                runtime,
                attempt,
                (
                    sys.executable,
                    "-I",
                    "-c",
                    "from pathlib import Path; Path('executed').touch()",
                ),
            )
            handle = await runtime.submit(workload, ctx)
            starting = asyncio.create_task(runtime.start(handle, ctx))
            actual = SystemClock()
            writer = held.enter_context(
                await barrier.entered(actual.monotonic_ns() + 5_000_000_000, actual)
            )
            controller = next(
                record
                for record in parent.records.values()
                if record.runtime_binding is not None
            )
            supervisor = controller.entry.registration
            assert isinstance(supervisor, LocalRuntimeRegistration)
            command = next(
                record.entry.registration
                for record in parent.records.values()
                if record.entry.parent_resource_id == controller.entry.resource_id
            )
            assert isinstance(command, ProcessRegistration)
            persisted = parent.mutations.snapshot
            assert persisted is not None
            assert command.acquisition_operation_id in persisted.pending_effects
            os.kill(supervisor.runner.process.pid, signal.SIGKILL)
            with pytest.raises(KoraProtocolError):
                await asyncio.wait_for(starting, 5)
            await until(
                lambda: (
                    parent.identities.read(command.process.pid).state
                    is IdentityState.ABSENT
                )
            )
            closing = parent.request_close(None)
            clock.advance(15_000_000_000)
            assert (await asyncio.wait_for(closing, 5)).state is CleanupOutcome.UNKNOWN
            assert path.is_dir()
            assert not (
                path
                / "attempts"
                / runtime.registry.key(attempt).name
                / "candidate"
                / "executed"
            ).exists()
            writer.close()
        finally:
            if runtime is not None:
                await runtime.close()
            await dispose_test_owner(parent, clock)
