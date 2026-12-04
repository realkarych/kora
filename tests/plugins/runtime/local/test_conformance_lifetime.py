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
from kora.runner.identity import GroupObservation, IdentityState, NativeIdentityReader
from tests.conformance.lifetime_support import (
    ControlledLifetimeClock,
    dispose_test_owner,
    installed_launcher,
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


async def active_runtime_tree(
    parent: ParentLifetime, home: Path
) -> tuple[Path, TemporaryTreeRegistration]:
    reserved = await parent.reserve(
        ReservationRequest(
            operation_id=new_operation_id(), kind=ResourceKind.TEMPORARY_TREE
        )
    )
    acquired = await parent.acquire(
        reserved.token, new_operation_id(), TemporaryTreeRequest()
    )
    tree = acquired.registration
    assert isinstance(tree, TemporaryTreeRegistration)
    await parent.acknowledge(reserved.token, acquired.operation_id, acquired.revision)
    base = (
        home / "Library" / "Application Support"
        if sys.platform == "darwin"
        else home / "state"
    )
    return base / "kora" / "conformance" / parent.invocation_id / tree.name, tree


class BoundaryGroupObservation(NativeIdentityReader):
    def __init__(self, clock: ControlledLifetimeClock) -> None:
        super().__init__(clock=clock)
        self.phase_clock = clock
        self.pending_group: int | None = None

    def group(
        self, process_group_id: int, deadline_ns: int | None = None
    ) -> GroupObservation:
        observed = super().group(process_group_id, deadline_ns)
        if process_group_id == self.pending_group:
            self.pending_group = None
            self.phase_clock.advance(2)
        return observed


@pytest.mark.asyncio
async def test_scoped_runtime_close_rechecks_force_boundary_after_native_scan(
    tmp_path: Path, kora_capture: Capture
) -> None:
    clock = ControlledLifetimeClock()
    identities = BoundaryGroupObservation(clock)
    owner = ParentLifetime(
        clock=clock,
        limits=limits(),
        identities=identities,
        launcher=installed_launcher(tmp_path),
    )
    with short_directory() as sockets:
        runtime: LocalRuntime | None = None
        try:
            path, tree = await active_runtime_tree(owner, tmp_path)
            ctx = runtime_context(kora_capture)
            runtime = await LocalRuntime.open(
                LocalRuntimeConfiguration(state_root=str(path)),
                ctx,
                socket_directory=sockets,
                conformance=(owner, tree),
            )
            workload = command_workload(
                runtime, "attempt-1", (sys.executable, "-I", "-c", "pass")
            )
            await asyncio.wait_for(runtime.submit(workload, ctx), 5)
            record = next(
                item
                for item in owner.records.values()
                if item.runtime_binding is not None
            )
            registration = record.entry.registration
            assert isinstance(registration, LocalRuntimeRegistration)
            process = record.process
            assert process is not None
            pid = registration.runner.process.pid
            os.kill(pid, signal.SIGSTOP)
            await until(lambda: os.waitpid(pid, os.WUNTRACED | os.WNOHANG)[0] == pid)
            scoped = owner.request_close(record.entry.resource_id)
            assert record.cleanup is not None
            identities.pending_group = registration.runner.process_group_id
            clock.advance(record.cleanup.killed - clock.monotonic_ns() - 1)
            await until(lambda: process.closed)
            assert process.returncode == -signal.SIGKILL
            assert identities.pending_group is None
            assert not scoped.done()
            assert path.is_dir()
        finally:
            await dispose_test_owner(owner, clock)
            if runtime is not None:
                await runtime.close()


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
            path, tree = await active_runtime_tree(parent, tmp_path)
            ctx = runtime_context(kora_capture)
            runtime = await LocalRuntime.open(
                LocalRuntimeConfiguration(state_root=str(path)),
                ctx,
                socket_directory=sockets,
                conformance=(parent, tree),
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
            handle = await asyncio.wait_for(runtime.submit(workload, ctx), 5)
            starting = asyncio.create_task(runtime.start(handle, ctx))
            actual = SystemClock()
            writer = held.enter_context(
                await barrier.entered(actual.monotonic_ns() + 5_000_000_000, actual)
            )
            helper = parent.mutations.helpers[-1]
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
            assert helper.signal(signal.SIGKILL)
            await until(lambda: helper.closed and parent.mutations.pending == 0)
            assert parent.mutations.snapshot == persisted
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
            await dispose_test_owner(parent, clock)
            if runtime is not None:
                await runtime.close()
