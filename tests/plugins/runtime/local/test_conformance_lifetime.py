import asyncio
import errno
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
from kora.runner.filesystem import DirectoryAnchor, open_private_file
from kora.runner.gate import LOCAL_SUPERVISOR_MODULE
from kora.runner.identity import GroupObservation, IdentityState, NativeIdentityReader
from kora.runner.registry import (
    CONFORMANCE_REGISTRY_ENV,
    LOCK_RETRY_NS,
    LockOutcome,
    Unsubmitted,
    lineage_of,
    open_domain,
)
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
from tests.support.local_runners import short_directory, starting_entry, written
from tests.support.local_runtime import runtime_context, stopped_holder


def descriptor_identities() -> dict[int, tuple[int, int, int]]:
    descriptors: dict[int, tuple[int, int, int]] = {}
    for name in os.listdir("/dev/fd"):
        descriptor = int(name)
        try:
            info = os.fstat(descriptor)
        except OSError as error:
            if error.errno != errno.EBADF:
                raise
        else:
            descriptors[descriptor] = (info.st_dev, info.st_ino, info.st_mode)
    return descriptors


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
        directory = DirectoryAnchor.open_path(path)
        try:
            opened = open_domain(
                directory,
                lineage_of(NativeIdentityReader()),
                lambda: "domain",
                new_operation_id,
            )
            assert not isinstance(opened, LockOutcome)
            registry_identity = opened[1].identity
            opened[1].close()
        finally:
            directory.close()
        reservation = await parent.reserve(
            runtime_request.model_copy(update={"operation_id": new_operation_id()})
        )
        operation = new_operation_id()
        launch_environment = runner_environment(sys.platform, path)
        launch_environment[CONFORMANCE_REGISTRY_ENV] = (
            registry_identity.model_dump_json()
        )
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
                    for name, value in launch_environment.items()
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


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", ["empty", "mismatch", "replaced_registry"])
async def test_runtime_registry_fence_refuses_the_resumed_writer(
    tmp_path: Path, kora_capture: Capture, existing: str
) -> None:
    clock = ControlledLifetimeClock()
    writer_clock = ControlledLifetimeClock()
    owner = ParentLifetime(
        clock=clock, limits=limits(), launcher=installed_launcher(tmp_path)
    )
    with short_directory() as sockets:
        runtime: LocalRuntime | None = None
        try:
            path, tree = await active_runtime_tree(owner, tmp_path)
            ctx = runtime_context(kora_capture, writer_clock)
            local = runtime = await LocalRuntime.open(
                LocalRuntimeConfiguration(state_root=str(path)),
                ctx,
                socket_directory=sockets,
                conformance=(owner, tree),
            )
            workload = command_workload(
                local, "attempt-1", (sys.executable, "-I", "-c", "pass")
            )
            key = local.registry.key(workload.attempt_id)
            lock_name = f"{key.name}.lock"
            os.close(
                open_private_file(
                    local.registry.directory, lock_name, os.O_RDWR | os.O_CREAT
                )
            )
            with stopped_holder(path / "registry" / lock_name):
                submission = asyncio.create_task(local.submit(workload, ctx))
                retry = writer_clock.monotonic_ns() + LOCK_RETRY_NS
                await until(lambda: retry in writer_clock.waiters.values())
            record = next(
                item
                for item in owner.records.values()
                if item.runtime_binding is not None
            )
            assert record.acquisition is not None
            registration = record.entry.registration
            assert isinstance(registration, LocalRuntimeRegistration)
            assert await local.entry(key) is None

            def closed_slot() -> bool:
                entry = local.registry.entry(key)
                return isinstance(entry, Unsubmitted) and entry.gate_closed

            foreign = (
                starting_entry(sockets, registration.binding.launch_nonce)
                if existing == "mismatch"
                else None
            )
            if foreign is not None:
                assert foreign.request_digest != registration.binding.request_digest
                await written(local, workload.attempt_id, foreign, ctx)
            if existing == "replaced_registry":
                (path / "registry").rename(path / "old-registry")
                (path / "registry").mkdir(mode=0o700)
            scoped = owner.request_close(record.entry.resource_id)
            if existing == "empty":
                await until(lambda: record.registry_fenced)
                assert closed_slot()
                assert path.is_dir()
                assert not scoped.done()
                writer_clock.advance(LOCK_RETRY_NS)
                with pytest.raises(KoraProtocolError) as refused:
                    await asyncio.wait_for(submission, 5)
                assert refused.value.code == "deadline_expired"
                assert closed_slot()
                with pytest.raises(KoraProtocolError) as status:
                    await local.status(key.handle(), ctx)
                assert status.value.code == "attempt_not_submitted"
                assert path.is_dir()
                await local.close()
                closing = owner.request_close(None)
                assert (
                    await asyncio.wait_for(closing, 5)
                ).state is CleanupOutcome.CLOSED
                assert (
                    await asyncio.wait_for(scoped, 5)
                ).state is CleanupOutcome.CLOSED
                assert not path.exists()
            else:
                await until(lambda: owner.mutations.failed)
                assert await local.entry(key) == foreign
                writer_clock.advance(LOCK_RETRY_NS)
                process = record.process
                assert process is not None
                await until(lambda: process.closed)
                clock.advance(10_000_000_000)
                with pytest.raises(KoraProtocolError) as mismatch:
                    await asyncio.wait_for(submission, 5)
                assert mismatch.value.code == (
                    "workload_conflict"
                    if foreign is not None
                    else "lineage_unavailable"
                )
                assert (
                    await asyncio.wait_for(scoped, 5)
                ).state is CleanupOutcome.UNKNOWN
                assert await local.entry(key) == foreign
                assert path.is_dir()
            assert (
                owner.identities.read(registration.runner.process.pid).state
                is IdentityState.ABSENT
            )
        finally:
            writer_clock.advance(LOCK_RETRY_NS)
            await dispose_test_owner(owner, clock)
            if runtime is not None:
                await runtime.close()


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
    descriptors = descriptor_identities()
    with ExitStack() as held, short_directory() as sockets:
        barrier = stall_barrier(held, tmp_path)
        clock = ControlledLifetimeClock()
        parent = ParentLifetime(
            clock=clock,
            limits=limits(),
            launcher=barrier.launcher(pause_at=13, phase="before"),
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
            command_record = next(
                record
                for record in parent.records.values()
                if record.entry.parent_resource_id == controller.entry.resource_id
            )
            command = command_record.entry.registration
            assert isinstance(command, ProcessRegistration)
            watch = command_record.collected
            assert watch is not None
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
            await until(lambda: watch.reaped)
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
    assert descriptor_identities() == descriptors
