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
from kora.plugins.runtime.local.spawn import runner_environment
from kora.protocols.errors import KoraProtocolError
from kora.protocols.lifetime import (
    ActivationResult,
    CleanupOutcome,
    EnvironmentVariable,
    LifetimeReason,
    LocalRuntimeBinding,
    LocalRuntimeLaunch,
    LocalRuntimeRegistration,
    OriginalOutcome,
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
from tests.conformance.test_installed_conformance import (
    installed_conformance as installed_conformance,
)
from tests.conformance.test_installed_conformance import installed_launching_run
from tests.plugins.runtime.local.test_command import command_workload
from tests.support.local_peers import until
from tests.support.local_runners import short_directory
from tests.support.local_runtime import runtime_context
from tests.support.provider_tooling import InstalledTooling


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
        runtime_request = ReservationRequest(
            operation_id=new_operation_id(),
            kind=ResourceKind.LOCAL_RUNTIME_DOMAIN,
            parent_resource_id=root.token.resource_id,
            runtime_binding=binding,
        )
        with pytest.raises(LifetimeError) as unopened:
            await parent.reserve(runtime_request)
        assert unopened.value.reason is LifetimeReason.IDENTITY_MISMATCH
        await parent.acknowledge(root.token, tree.operation_id, tree.revision)
        reservation = await parent.reserve(
            runtime_request.model_copy(update={"operation_id": new_operation_id()})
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
                environment=tuple(
                    EnvironmentVariable(name=name, value=value)
                    for name, value in runner_environment(sys.platform, path).items()
                ),
                working_directory_resource_id=root.token.resource_id,
                stdin=None,
                stdout=None,
                stderr=None,
                domain=ProcessDomain.DETACHED,
            ),
        )
        environment = (
            *launch.launch.environment,
            EnvironmentVariable(name="LD_PRELOAD", value="/foreign"),
        )
        untrusted = launch.model_copy(
            update={
                "launch": launch.launch.model_copy(update={"environment": environment})
            }
        )
        with pytest.raises(LifetimeError) as rejected_launch:
            await parent.acquire(reservation.token, new_operation_id(), untrusted)
        assert rejected_launch.value.reason is LifetimeReason.IDENTITY_MISMATCH
        assert parent.records[reservation.token.resource_id].process is None
        call = asyncio.create_task(parent.acquire(reservation.token, operation, launch))
        mark = ("acquire", operation)
        await until(lambda: mark in parent.operations)
        ownership = parent.operations[mark].task
        assert not ownership.done()
        ownership.add_done_callback(lambda _: call.cancel())
        with pytest.raises(asyncio.CancelledError):
            await call
        durable = parent.mutations.snapshot
        assert durable is not None
        persisted = next(
            item for item in durable.entries if item.acquisition_id == operation
        )
        assert isinstance(persisted.registration, LocalRuntimeRegistration)
        reply = await parent.acquire(reservation.token, operation, launch)
        assert reply.registration == persisted.registration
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
        scoped = parent.request_close(reservation.token.resource_id)
        late = await parent.acknowledge(reservation.token, operation, reply.revision)
        assert late.result is ActivationResult.CLOSING
        assert not scoped.done()
        assert path.is_dir()
        closing = parent.request_close(None)
        assert (await asyncio.wait_for(closing, 5)).state is CleanupOutcome.CLOSED
        assert (await asyncio.wait_for(scoped, 5)).state is CleanupOutcome.CLOSED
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


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["complete", "fixture_exit"])
async def test_installed_local_runtime_parent_confirms_closure(
    installed_conformance: InstalledTooling, tmp_path: Path, ending: str
) -> None:
    report, pid, root, code, output = await installed_launching_run(
        installed_conformance, tmp_path, f"runtime_{ending}"
    )

    expected = (
        OriginalOutcome.COMPLETE if ending == "complete" else OriginalOutcome.FAILED
    )
    assert (code == 0) is (ending == "complete"), report.model_dump_json()
    assert report.cleanup is not None
    assert report.cleanup.original_outcome is expected
    assert report.cleanup.state is CleanupOutcome.CLOSED
    assert not root.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert str(root).encode() not in output
