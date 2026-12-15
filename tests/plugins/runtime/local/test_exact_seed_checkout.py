import asyncio
import errno
import os
import shutil
import sys
import zlib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import FrameType
from typing import Final, Literal, cast

import pytest

from kora.conformance.capture import Capture, Pipe
from kora.conformance.common import CONFORMANCE_COMPONENT, check, kora_capture
from kora.executor.digests import plan_digest
from kora.executor.entry import CheckoutResult, Executor
from kora.executor.failures import ExecutorError
from kora.executor.launcher import LaunchSpec, PipeFeed, ProcessLauncher, StepOutcome
from kora.executor.steps import Areas
from kora.ir.vcs_ref_json import canonical_bytes
from kora.observability import Level, LoggingSettings, configure_process
from kora.plugins.runtime.local.bound_checkout import BoundCheckout
from kora.plugins.runtime.local.channel import workload_digest
from kora.plugins.runtime.local.reaper import AdoptedReaper
from kora.plugins.runtime.local.workspace import (
    Admitted,
    CheckoutOnly,
    RegisteringLauncher,
    checkout_admission,
    runner_tools,
)
from kora.plugins.vcs.git import seed_objects
from kora.protocols.common import ProtocolContext
from kora.protocols.deadlines import DEADLINE_GRACE, ExecutionDeadline
from kora.protocols.errors import KoraProtocolError
from kora.protocols.lifetime import ProcessRegistration
from kora.protocols.runtime import Workload
from kora.protocols.secret_value import SecretScope
from kora.protocols.vcs import CheckoutRequest
from kora.runner.identity import ArgumentMatch, NativeIdentityReader
from kora.runner.native_io import observed
from kora.testing.local import TestingLocal as LocalComposition
from kora.testing.seed_checkout import (
    FIXTURE_TIMEOUT_NS,
    SeedCheckout,
    SeedCheckoutPhase,
)
from tests.plugins.runtime.local.testing_support import completed_script, composition
from tests.support.event_loop import turn
from tests.support.local_peers import until
from tests.support.local_runtime import protocol_error, runtime_context

__all__ = ["kora_capture"]

pytestmark = pytest.mark.asyncio

TRANSFER_BYTES: Final = 65_536
TRACE_BYTES: Final = 16_384
GIT_TIMEOUT_NS: Final = 10_000_000_000
FILES: Final = (
    ("seed.txt", b"testing composition\n"),
    (
        "script.json",
        b'{"end":"cli_exit_without_result","on_interrupt":"ignore","steps":[]}',
    ),
)
OBJECT_TYPES: Final = (b"commit", b"tree", b"blob", b"blob")


def descriptors() -> set[str]:
    return set(os.listdir("/dev/fd"))


def assert_reaped(registration: ProcessRegistration) -> None:
    with pytest.raises(ChildProcessError):
        os.waitpid(registration.process.pid, os.WNOHANG)


def assert_descriptor_closed(descriptor: int) -> None:
    with pytest.raises(OSError, match=rf"^\[Errno {errno.EBADF}\]") as closed:
        os.fstat(descriptor)
    assert closed.value.errno == errno.EBADF


@dataclass
class SourceObservation:
    local: LocalComposition
    candidate: Path
    baseline: set[str]
    phases: list[SeedCheckoutPhase] = field(default_factory=list[SeedCheckoutPhase])
    registrations: list[ProcessRegistration] = field(
        default_factory=list[ProcessRegistration]
    )

    async def observe(
        self, phase: SeedCheckoutPhase, registration: ProcessRegistration
    ) -> None:
        assert not self.candidate.exists()
        source = self.local.seed_checkout.source.anchor
        assert not source.closed
        os.fstat(source.descriptor)
        if phase is SeedCheckoutPhase.SOURCE_SETTLED:
            assert_reaped(registration)
            assert descriptors() == self.baseline
        else:
            reader = NativeIdentityReader()
            argv = (
                (sys.executable, "-I", "-m", "kora.runner.gate")
                if phase is SeedCheckoutPhase.PREPARED
                else await native_source_argv(self.local)
            )
            await until(
                lambda: (
                    reader.carries(registration.process.pid, argv)
                    is ArgumentMatch.EQUAL
                )
            )
            observed = reader.read(registration.process.pid).process
            assert observed is not None
            assert observed.identity == registration.process
        self.phases.append(phase)
        self.registrations.append(registration)

    def assert_released(self) -> None:
        registration, *following = self.registrations
        assert all(other == registration for other in following)
        assert_reaped(registration)
        assert descriptors() == self.baseline


async def git_operation(
    local: LocalComposition,
    directory: Path,
    arguments: tuple[str, ...],
    *,
    stdin: bytes = b"",
    trace: bool = False,
) -> StepOutcome:
    environment = local.seed_checkout.environment()
    if trace:
        environment["GIT_TRACE_REFS"] = "1"
    return await bounded_command(
        (local.seed_checkout.argv[0], *arguments), directory, environment, stdin
    )


async def bounded_command(
    argv: tuple[str, ...], directory: Path, environment: dict[str, str], stdin: bytes
) -> StepOutcome:
    outcome = await ProcessLauncher().run(
        LaunchSpec(
            argv=argv,
            cwd=directory,
            env=environment,
            stdin=stdin,
            timeout_ns=GIT_TIMEOUT_NS,
            stdout_limit=TRANSFER_BYTES + 1,
            stderr_limit=TRACE_BYTES,
        )
    )
    check(outcome.succeeded, "fixture Git failed to return complete output")
    check(not outcome.stdout_overflow, "fixture Git stdout exceeded capture limit")
    check(outcome.stderr_dropped == 0, "fixture Git stderr exceeded capture limit")
    return outcome


async def native_source_argv(local: LocalComposition) -> tuple[str, ...]:
    git, *args = local.seed_checkout.argv
    if sys.platform == "darwin" and git == "/usr/bin/git":
        installed = await bounded_command(
            ("/usr/bin/xcrun", "--find", "git"),
            local.remote,
            local.seed_checkout.environment(),
            b"",
        )
        git = installed.stdout.strip().decode()
        assert Path(git).is_absolute()
    return (git, *args)


async def moved_ref(local: LocalComposition) -> bytes:
    source = ("--git-dir=.",)
    tree_id = local.seed_checkout.object_ids[1]
    identity = ("-c", "user.name=Kora", "-c", "user.email=kora@example.invalid")
    advanced = await git_operation(
        local,
        local.remote,
        (*source, *identity, "commit-tree", tree_id, "-p", local.commit),
        stdin=b"Move the fixture branch\n",
    )
    new_commit = advanced.stdout.strip().decode("ascii")
    assert new_commit != local.commit
    await git_operation(
        local,
        local.remote,
        (*source, "update-ref", "refs/heads/kora", new_commit, local.commit),
    )
    await git_operation(
        local,
        local.remote,
        (
            *source,
            *identity,
            "tag",
            "-a",
            "-m",
            "Trace control",
            "trace-control",
            new_commit,
        ),
    )
    return advanced.stdout


async def observe_source_batch(local: LocalComposition, advanced: bytes) -> None:
    assert "GIT_TRACE_REFS" not in local.seed_checkout.environment()
    object_ids = local.seed_checkout.object_ids
    assert len(set(object_ids)) == 4
    stdin = b"".join(object_id.encode("ascii") + b"\n" for object_id in object_ids)
    batch = await git_operation(
        local, local.remote, local.seed_checkout.argv[1:], stdin=stdin, trace=True
    )
    check(not batch.stderr, "exact source batch emitted ref trace or diagnostics")
    assert 0 < len(batch.stdout) <= TRANSFER_BYTES
    frames = BytesIO(batch.stdout)
    for object_id, object_type in zip(object_ids, OBJECT_TYPES, strict=True):
        header = frames.readline()
        oid, kind, size = header.rstrip(b"\n").split(b" ")
        assert header.endswith(b"\n")
        assert (oid, kind) == (object_id.encode("ascii"), object_type)
        assert len(frames.read(int(size))) == int(size)
        assert frames.read(1) == b"\n"
    assert not frames.read(1)

    lookup = await git_operation(
        local,
        local.remote,
        ("--git-dir=.", "rev-parse", "--verify", "refs/heads/kora"),
        trace=True,
    )
    assert lookup.stdout == advanced
    check(
        b"read_raw_ref: refs/heads/kora" in lookup.stderr,
        "positive control did not trace a real source ref lookup",
    )
    enumeration = await git_operation(
        local, local.remote, ("--git-dir=.", "for-each-ref"), trace=True
    )
    check(
        b"iterator_advance: refs/tags/trace-control" in enumeration.stderr,
        "positive control did not trace source ref enumeration",
    )


async def test_exact_seed_checkout_survives_branch_movement(
    tmp_path: Path, kora_capture: Capture
) -> None:
    baseline = descriptors()
    async with composition(tmp_path.resolve(), kora_capture) as local:
        source_descriptor = local.seed_checkout.source.anchor.descriptor
        advanced = await moved_ref(local)
        await observe_source_batch(local, advanced)
        candidate = local.root / "exact-candidate"
        observations = SourceObservation(local, candidate, descriptors())

        async with local.exact_seed_checkout(
            candidate, observe_source=observations.observe
        ) as checkout:
            candidate_descriptor = checkout.anchor.descriptor
            assert checkout.path == candidate
            assert not checkout.anchor.closed
            head = (candidate / ".git/HEAD").read_bytes()
            assert head == local.commit.encode() + b"\n"
            for name, content in FILES:
                assert (candidate / name).read_bytes() == content
            inventory = await git_operation(
                local,
                candidate,
                ("cat-file", "--batch-all-objects", "--batch-check=%(objectname)"),
            )
            assert sorted(inventory.stdout.decode("ascii").splitlines()) == sorted(
                local.seed_checkout.object_ids
            )
            tracked = await git_operation(local, candidate, ("ls-files", "-z"))
            assert tracked.stdout == b"script.json\0seed.txt\0"

        assert observations.phases == [
            SeedCheckoutPhase.PREPARED,
            SeedCheckoutPhase.ACTIVATED,
            SeedCheckoutPhase.SOURCE_SETTLED,
        ]
        assert not candidate.exists()
        assert_descriptor_closed(candidate_descriptor)
        observations.assert_released()

    assert_descriptor_closed(source_descriptor)
    assert descriptors() == baseline
    diagnostics = kora_capture.finish()
    source_markers = ("refs/heads/kora", "trace-control", local.commit, str(tmp_path))
    check(
        not any(
            marker in str(record) for record in diagnostics for marker in source_markers
        ),
        "runtime diagnostics exposed fixture source content",
    )


async def test_exact_seed_checkout_shutdown_settles_after_caller_cancellation(
    tmp_path: Path, kora_capture: Capture
) -> None:
    baseline = descriptors()
    async with composition(tmp_path.resolve(), kora_capture) as local:
        source = local.seed_checkout.source.anchor
        root = local.seed_checkout.root.anchor
        owned_descriptors = (source.descriptor, root.descriptor)

        closing = asyncio.create_task(local.close())
        asyncio.get_running_loop().call_soon(closing.cancel)
        with pytest.raises(asyncio.CancelledError):
            await closing
        async with asyncio.timeout(10):
            while not (source.closed and root.closed):
                await turn()

        for descriptor in owned_descriptors:
            assert_descriptor_closed(descriptor)

    assert descriptors() == baseline


async def test_testing_local_shutdown_refuses_new_workloads_before_runtime_close(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with composition(tmp_path.resolve(), kora_capture) as local:
        command_id, agent_id = "closing-command", "closing-agent"
        source = completed_script()
        registry = local.root / "state" / "registry"
        cells = tuple(
            registry / f"{local.runtime.registry.key(attempt_id).name}.{suffix}"
            for attempt_id in (command_id, agent_id)
            for suffix in ("json", "lock")
        )

        async def request_workloads() -> tuple[str, str]:
            command = await protocol_error(local.run_command(command_id))
            agent = await protocol_error(local.run_agent(agent_id, source))
            assert not local.runtime.executor.closed
            return command.code, agent.code

        async with asyncio.TaskGroup() as tasks, asyncio.timeout(10):
            tasks.create_task(local.close())
            refused = tasks.create_task(request_workloads())

        assert refused.result() == ("runtime_closed", "runtime_closed")
        assert all(not cell.exists() for cell in cells)


@pytest.mark.parametrize("source_only", [False, True])
async def test_exact_seed_checkout_shutdown_revokes_prepared_source(
    tmp_path: Path, kora_capture: Capture, source_only: bool
) -> None:
    baseline = descriptors()
    async with composition(tmp_path.resolve(), kora_capture) as local:
        source = local.seed_checkout.source.anchor
        root = local.seed_checkout.root.anchor
        owned_descriptors = (source.descriptor, root.descriptor)
        candidate = local.root / "exact-candidate"
        observations = SourceObservation(local, candidate, descriptors())
        prepared = asyncio.Event()
        resumed = asyncio.Event()

        async def pause_prepared(
            phase: SeedCheckoutPhase, registration: ProcessRegistration
        ) -> None:
            await observations.observe(phase, registration)
            if phase is SeedCheckoutPhase.PREPARED:
                prepared.set()
                await resumed.wait()

        async def prepare() -> str:
            if source_only:
                with pytest.raises(KoraProtocolError) as refused:
                    await local.seed_checkout.verify_objects(
                        lambda: local.commit == local.seed_checkout.object_ids[0],
                        pause_prepared,
                        deadline_ns=local.ctx.clock.monotonic_ns() + FIXTURE_TIMEOUT_NS,
                    )
                return refused.value.code
            with pytest.raises(KoraProtocolError) as refused:
                async with local.exact_seed_checkout(
                    candidate, observe_source=pause_prepared
                ):
                    pytest.fail("checkout reached a candidate after fixture shutdown")
            return refused.value.code

        async with asyncio.TaskGroup() as tasks, asyncio.timeout(10):
            pending = tasks.create_task(prepare())
            try:
                await prepared.wait()
                with pytest.raises(KoraProtocolError) as active:
                    await local.close()
                assert active.value.code == "testing_seed_cleanup_unresolved"
                assert not source.closed
                assert not root.closed
            finally:
                resumed.set()
            checkout_refusal = await pending

        assert checkout_refusal == "testing_seed_binding_invalid"
        assert observations.phases == [SeedCheckoutPhase.PREPARED]
        assert_reaped(observations.registrations[0])
        assert not candidate.exists()
        await local.close()
        for descriptor in owned_descriptors:
            assert_descriptor_closed(descriptor)

    assert descriptors() == baseline


@pytest.mark.parametrize(
    "swap_at", [SeedCheckoutPhase.PREPARED, SeedCheckoutPhase.ACTIVATED]
)
async def test_exact_seed_checkout_refuses_same_commit_in_replaced_repository(
    tmp_path: Path, kora_capture: Capture, swap_at: SeedCheckoutPhase
) -> None:
    baseline = descriptors()
    async with composition(tmp_path.resolve(), kora_capture) as local:
        source_descriptor = local.seed_checkout.source.anchor.descriptor
        original = local.root / "original.git"
        replacement = local.root / "replacement.git"
        shutil.copytree(local.remote, replacement)
        equal_commit = await git_operation(
            local,
            replacement,
            ("--git-dir=.", "rev-parse", "--verify", "refs/heads/kora"),
        )
        assert equal_commit.stdout.strip().decode("ascii") == local.commit
        assert replacement.stat().st_ino != local.remote.stat().st_ino
        candidate = local.root / "exact-candidate"
        observations = SourceObservation(local, candidate, descriptors())

        async def replace_at_boundary(
            phase: SeedCheckoutPhase, registration: ProcessRegistration
        ) -> None:
            await observations.observe(phase, registration)
            if phase is swap_at:
                local.remote.rename(original)
                replacement.rename(local.remote)
                assert os.fstat(source_descriptor).st_ino == original.stat().st_ino

        with pytest.raises(KoraProtocolError) as refused:
            async with local.exact_seed_checkout(
                candidate, observe_source=replace_at_boundary
            ):
                pytest.fail("replacement repository was admitted")

        assert refused.value.code == "testing_seed_binding_invalid"
        assert swap_at in observations.phases
        assert SeedCheckoutPhase.SOURCE_SETTLED not in observations.phases
        assert not candidate.exists()
        observations.assert_released()

    assert_descriptor_closed(source_descriptor)
    assert descriptors() == baseline


@pytest.mark.parametrize("malformed", ["missing", "over_limit"])
async def test_exact_seed_checkout_refuses_invalid_source_frames(
    tmp_path: Path, kora_capture: Capture, malformed: Literal["missing", "over_limit"]
) -> None:
    async with composition(tmp_path.resolve(), kora_capture) as local:
        checkout = local.seed_checkout
        object_ids = checkout.object_ids
        request = (
            b"\n".join(object_id.encode("ascii") for object_id in object_ids) + b"\n"
        )
        original = await git_operation(
            local, local.remote, checkout.argv[1:], stdin=request
        )
        object_id = object_ids[-1]
        loose = local.remote / "objects" / object_id[:2] / object_id[2:]
        loose.unlink()
        if malformed == "over_limit":
            payload = FILES[-1][1]
            grown = (
                TRANSFER_BYTES
                + 1
                - len(original.stdout)
                + len(payload)
                + len(str(len(payload)))
                - len(str(TRANSFER_BYTES))
            )
            assert len(str(grown)) == len(str(TRANSFER_BYTES))
            loose.write_bytes(zlib.compress(f"blob {grown}\0".encode() + b"x" * grown))
        malformed_batch = await git_operation(
            local, local.remote, checkout.argv[1:], stdin=request
        )
        if malformed == "over_limit":
            assert len(malformed_batch.stdout) == TRANSFER_BYTES + 1
        else:
            assert malformed_batch.stdout.endswith(object_id.encode() + b" missing\n")

        candidate = local.root / "exact-candidate"
        observations = SourceObservation(local, candidate, descriptors())

        with pytest.raises(KoraProtocolError) as refused:
            async with local.exact_seed_checkout(
                candidate, observe_source=observations.observe
            ):
                pytest.fail("invalid source object frames were admitted")

        assert refused.value.code == "testing_seed_transfer_invalid"
        assert observations.phases == [
            SeedCheckoutPhase.PREPARED,
            SeedCheckoutPhase.ACTIVATED,
        ]
        assert not candidate.exists()
        observations.assert_released()


@pytest.mark.parametrize("source_only", [False, True])
@pytest.mark.parametrize(
    "cancel_at", [SeedCheckoutPhase.PREPARED, SeedCheckoutPhase.ACTIVATED]
)
async def test_exact_seed_checkout_cancellation_settles_its_source(
    tmp_path: Path,
    kora_capture: Capture,
    cancel_at: SeedCheckoutPhase,
    source_only: bool,
) -> None:
    baseline = descriptors()
    async with composition(tmp_path.resolve(), kora_capture) as local:
        source_descriptor = local.seed_checkout.source.anchor.descriptor
        candidate = local.root / "exact-candidate"
        observations = SourceObservation(local, candidate, descriptors())
        reached = asyncio.Event()
        hold = asyncio.Event()

        async def pause_at_boundary(
            phase: SeedCheckoutPhase, registration: ProcessRegistration
        ) -> None:
            await observations.observe(phase, registration)
            if phase is cancel_at:
                reached.set()
                await hold.wait()

        async def prepare() -> None:
            if source_only:
                await local.seed_checkout.verify_objects(
                    lambda: local.commit == local.seed_checkout.object_ids[0],
                    pause_at_boundary,
                    deadline_ns=local.ctx.clock.monotonic_ns() + FIXTURE_TIMEOUT_NS,
                )
                pytest.fail("cancelled verification returned a source")
            async with local.exact_seed_checkout(
                candidate, observe_source=pause_at_boundary
            ):
                pytest.fail("cancelled preparation reached candidate checkout")

        async with asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(prepare())
            async with asyncio.timeout(10):
                await reached.wait()
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending

        assert observations.phases[-1] is cancel_at
        assert not candidate.exists()
        observations.assert_released()

    assert_descriptor_closed(source_descriptor)
    assert descriptors() == baseline


async def test_seed_verification_refuses_unrelated_commit(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with composition(tmp_path.resolve(), kora_capture) as local:
        source = local.seed_checkout
        tree = await git_operation(
            local,
            local.remote,
            ("--git-dir=.", "hash-object", "-t", "tree", "-w", "--stdin"),
        )
        commit = await git_operation(
            local,
            local.remote,
            (
                "--git-dir=.",
                "-c",
                "user.name=kora",
                "-c",
                "user.email=kora@example.invalid",
                "commit-tree",
                tree.stdout.decode("ascii").strip(),
            ),
            stdin=b"Seed testing repository\n",
        )
        other = commit.stdout.decode("ascii").strip()
        conflicting = SeedCheckout(
            BoundCheckout.capture(local.root),
            BoundCheckout.capture(local.remote),
            source.git,
            source.object_format,
            (other, *source.object_ids[1:]),
            local.ctx.clock,
        )

        try:
            with pytest.raises(KoraProtocolError) as refused:
                await conflicting.verify_objects(
                    lambda: (
                        conflicting.source.anchor.identity
                        == source.source.anchor.identity
                    ),
                    deadline_ns=local.ctx.clock.monotonic_ns() + FIXTURE_TIMEOUT_NS,
                )
        finally:
            await conflicting.close()

        assert refused.value.code == "testing_seed_transfer_invalid"
        assert not (local.root / "candidate").exists()


@pytest.mark.parametrize("remove", [True, False])
async def test_seed_verification_refuses_object_change_at_settlement(
    tmp_path: Path, kora_capture: Capture, remove: bool
) -> None:
    async with composition(tmp_path.resolve(), kora_capture) as local:
        source = local.seed_checkout
        oid = source.object_ids[0]
        loose = local.remote / "objects" / oid[:2] / oid[2:]
        observed = SourceObservation(local, local.root / "candidate", descriptors())

        async def change(
            phase: SeedCheckoutPhase, registration: ProcessRegistration
        ) -> None:
            await observed.observe(phase, registration)
            if phase is SeedCheckoutPhase.SOURCE_SETTLED:
                if remove:
                    loose.unlink()
                else:
                    loose.rename(loose.with_suffix(".original"))
                    loose.write_bytes(b"changed")

        with pytest.raises(KoraProtocolError) as refused:
            await source.verify_objects(
                lambda: local.commit == source.object_ids[0],
                change,
                deadline_ns=local.ctx.clock.monotonic_ns() + FIXTURE_TIMEOUT_NS,
            )

        assert refused.value.code == "testing_seed_binding_invalid"
        assert observed.phases[-1] is SeedCheckoutPhase.SOURCE_SETTLED
        observed.assert_released()


def admission(work: Workload) -> Admitted:
    encoded = canonical_bytes(work.model_dump(mode="json"))
    received = Workload.model_validate_json(encoded)
    assert workload_digest(received) == workload_digest(work)
    admitted = checkout_admission(received)
    assert isinstance(admitted, Admitted)
    return admitted


def seed_pins(request: Admitted) -> seed_objects.SeedPins:
    data = request.plan.steps[1].stdin
    assert data is not None
    return seed_objects.SeedPins.decode(data)


async def prepare(
    request: Admitted,
    ctx: ProtocolContext,
    attempt: Path,
) -> CheckoutResult:
    plan = request.plan
    source = request.source
    candidate = attempt / "candidate"
    control = attempt / "control"
    candidate.mkdir(mode=0o700, parents=True)
    control.mkdir(mode=0o700)
    reaper = AdoptedReaper()
    refusals = CheckoutOnly()
    executor = Executor(
        runner_tools(plan.required_tools),
        RegisteringLauncher(reaper),
        refusals,
        refusals,
        refusals,
    )
    reaper.start()
    try:
        result = await executor.prepare_workspace(
            plan,
            CheckoutRequest(
                repo=source.repo,
                rev=source.rev,
                root=str(candidate),
                attempt_id=attempt.name,
                branch=source.branch,
            ),
            Areas(candidate, control, None),
            (),
            False,
            ctx,
        )
    finally:
        joining = asyncio.create_task(reaper.stop())
        cancelled = await observed(joining)
        joining.result()
        assert not any(control.iterdir())
    if cancelled:
        raise asyncio.CancelledError
    return result


@contextmanager
def observing(observer: Callable[[FrameType, str, object], None]) -> Generator[None]:
    previous = sys.getprofile()
    sys.setprofile(observer)
    try:
        yield
    finally:
        sys.setprofile(previous)


@dataclass
class NativeReads:
    files: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])
    names: list[str] = field(default_factory=list[str])
    swap: Callable[[], None] | None = None

    def observe(self, frame: FrameType, event: str, operation: object) -> None:
        if (
            event != "c_call"
            or frame.f_globals.get("__name__") != seed_objects.__name__
        ):
            return
        if operation is os.open:
            name = frame.f_locals.get("name", "/")
            assert isinstance(name, str)
            self.names.append(name)
        if operation is os.pread:
            fd = frame.f_locals["fd"]
            assert isinstance(fd, int)
            if self.swap is not None:
                swap, self.swap = self.swap, None
                swap()
            status = os.fstat(fd)
            self.files.append((status.st_dev, status.st_ino))

    def read(self, pins: seed_objects.SeedPins) -> None:
        with observing(self.observe), seed_objects.original_source(pins) as source:
            seed_objects.decode_objects(pins, source.files)


def loose(repository: Path, oid: str) -> Path:
    return repository / "objects" / oid[:2] / oid[2:]


def identities(pins: seed_objects.SeedPins) -> list[tuple[int, int]]:
    return [
        (item.st_dev, item.st_ino)
        for item in (loose(pins.source, oid).stat() for oid in pins.ids)
    ]


async def test_workload_checkout_uses_original_seed(
    tmp_path: Path, kora_capture: Capture
) -> None:
    baseline = descriptors()
    root = tmp_path.resolve() / "{candidate_root}"
    attempt = tmp_path / "attempt-1"
    candidate = attempt / "candidate"
    async with composition(root, kora_capture) as local:
        work = await local.workload(attempt.name)
        request = admission(work)
        pins = seed_pins(request)
        advanced = (await moved_ref(local)).strip().decode("ascii")
        await git_operation(
            local, local.remote, ("update-ref", "refs/heads/main", advanced)
        )
        await git_operation(
            local, local.remote, ("symbolic-ref", "HEAD", "refs/heads/main")
        )
        agent = admission(await local.workload("attempt-2", completed_script()))
        assert agent == request
        native = NativeReads()
        initial = identities(pins)
        opened = descriptors()

        with local.hold_seed():
            native.read(pins)
            result = await prepare(request, local.ctx, attempt)

        assert descriptors() == opened
        assert native.files == initial
        assert native.names == [
            *pins.source.parts,
            "config",
            "objects",
            "info",
            "pack",
            *(part for oid in pins.ids for part in (oid[:2], oid[2:])),
        ]
        assert pins.source == local.remote
        assert request.source.rev == pins.ids[0] == local.commit != advanced
        assert result.commit == result.base_commit == local.commit
        assert result.branch == request.source.branch == "kora-attempt"
        assert result.plan_digest == plan_digest(request.plan)
        assert not request.plan.credentials
        assert not request.plan.files
        assert all(step.cwd == "candidate" for step in request.plan.steps)
        assert [
            step.argv[1:] for step in request.plan.steps if step.argv[0] == "git"
        ] == [
            ("init", "--quiet", "--template=", f"--object-format={pins.object_format}"),
            ("checkout", "--quiet", "-B", "kora-attempt", local.commit, "--"),
            ("rev-parse", "--verify", "--end-of-options", "HEAD^0"),
            ("symbolic-ref", "--short", "HEAD"),
        ]
        for step, mode in zip(
            request.plan.steps[1::4], ("copy", "verify"), strict=True
        ):
            assert step.argv[-5:] == (
                "-I",
                seed_objects.__file__,
                "--git",
                local.seed_checkout.git,
                mode,
            )
            assert step.stdin == pins.encode()
        assert set(entry.name for entry in candidate.iterdir()) == {
            ".git",
            "seed.txt",
            "script.json",
        }
        assert (
            candidate / ".git/HEAD"
        ).read_bytes() == b"ref: refs/heads/kora-attempt\n"
        assert (
            candidate / ".git/refs/heads/kora-attempt"
        ).read_bytes() == local.commit.encode() + b"\n"
        for name, expected in FILES:
            assert (candidate / name).read_bytes() == expected
        for oid in pins.ids:
            assert not loose(candidate / ".git", oid).samefile(loose(local.remote, oid))
        assert not (candidate / ".git/objects/info/alternates").exists()
        inventory = await git_operation(
            local,
            candidate,
            ("cat-file", "--batch-all-objects", "--batch-check=%(objectname)"),
        )
        assert sorted(inventory.stdout.decode().splitlines()) == sorted(pins.ids)

    assert descriptors() == baseline
    records = kora_capture.finish()
    assert [
        record.get("outcome")
        for record in records
        if record["event"] == "executor.phase.finished"
    ] == ["ready"]
    assert all(value not in str(records) for value in (str(root), *pins.ids))


def replace_entry(path: Path) -> None:
    original = path.rename(path.with_name(path.name + "-original"))
    if original.is_dir():
        shutil.copytree(original, path)
    else:
        shutil.copyfile(original, path)


@pytest.mark.parametrize(
    "changed",
    [
        "parent",
        "root",
        "repository",
        "objects",
        "fanout",
        "file",
        "alias",
        "hardlink",
        "missing",
        "altered",
        "config",
        "pack",
        "redirect",
        "closed",
    ],
)
async def test_workload_checkout_rejects_replacement(
    tmp_path: Path, kora_capture: Capture, changed: str
) -> None:
    baseline = descriptors()
    parent = tmp_path.resolve() / "original"
    attempt = tmp_path / "attempt-1"
    async with composition(parent / "root", kora_capture) as local:
        request = admission(await local.workload(attempt.name))
        pins = seed_pins(request)
        target = loose(local.remote, pins.ids[-1])
        entries = {
            "parent": parent,
            "root": local.root,
            "repository": local.remote,
            "objects": target.parent.parent,
            "fanout": target.parent,
            "file": target,
            "config": local.remote / "config",
        }
        native = NativeReads()
        if changed == "closed":
            await local.close()
        elif changed in entries:
            replace_entry(entries[changed])
        elif changed == "alias":
            target.symlink_to(target.rename(tmp_path / "elsewhere"))
        elif changed == "hardlink":
            (tmp_path / "elsewhere").hardlink_to(target)
        elif changed == "altered":
            target.chmod(0o600)
            target.write_bytes(b"private-marker")
        elif changed == "missing":
            target.unlink()
        elif changed == "pack":
            (target.parent.parent / "pack/added").touch()
        else:
            (target.parent.parent / "info/alternates").write_bytes(b"private-marker")
        before = descriptors()

        with pytest.raises((ValueError, OSError)):
            native.read(pins)
        with pytest.raises(ExecutorError) as failed:
            await prepare(request, local.ctx, attempt)
        unavailable = await protocol_error(local.workload("attempt-2"))

        assert unavailable.code == (
            "runtime_closed" if changed == "closed" else "testing_seed_binding_invalid"
        )
        assert failed.value.code == "step_failed"
        assert failed.value.exit_code == 1
        assert native.files == []
        assert not (attempt / "candidate/seed.txt").exists()
        assert not loose(attempt / "candidate/.git", pins.ids[0]).exists()
        assert descriptors() == before

    assert descriptors() == baseline
    records = kora_capture.finish()
    assert [
        record.get("step")
        for record in records
        if record["event"] == "executor.step.failed"
    ] == [1]
    assert all(
        value not in str(records)
        for value in (str(tmp_path), "private-marker", *pins.ids)
    )


async def test_workload_checkout_holds_original_during_read(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with composition(tmp_path.resolve() / "fixture", kora_capture) as local:
        request = admission(await local.workload("attempt-1"))
        pins = seed_pins(request)
        initial = identities(pins)
        native = NativeReads(swap=lambda: replace_entry(local.remote))
        before = descriptors()

        async def swap_during_transfer() -> None:
            with local.hold_seed():
                with pytest.raises(ValueError, match="invalid seed"):
                    native.read(pins)
                with pytest.raises(ExecutorError, match="step_failed"):
                    await prepare(request, local.ctx, tmp_path / "attempt-1")

        with pytest.raises(KoraProtocolError, match="testing_seed_binding_invalid"):
            await swap_during_transfer()

        assert native.files == initial
        assert set(native.files).isdisjoint(identities(pins))
        assert descriptors() == before


@dataclass
class Launched:
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    pids: list[int] = field(default_factory=list[int])
    collected: list[int] = field(default_factory=list[int])
    barrier: int = 2
    change: Callable[[], None] | None = None

    def observe(self, frame: FrameType, event: str, argument: object) -> None:
        if event != "return":
            return
        if frame.f_code is RegisteringLauncher.started.__code__:
            self.pids.append(frame.f_locals["pid"])
        if isinstance(frame.f_locals.get("self"), PipeFeed) and frame.f_locals.get(
            "written"
        ):
            self.ready.set()
        if frame.f_code is RegisteringLauncher.collected.__code__:
            self.collected.append(frame.f_locals["pid"])
            if self.change is not None and len(self.collected) == self.barrier:
                self.change()

    def verify(self, expected: int) -> None:
        assert len(self.pids) == expected
        assert self.collected == self.pids
        for pid in self.pids:
            with pytest.raises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)


@pytest.mark.parametrize("action", ["stop", "cancel", "expired"])
async def test_workload_checkout_settles_on_stop(
    tmp_path: Path, kora_capture: Capture, action: str
) -> None:
    baseline = descriptors()
    tasks = asyncio.all_tasks()
    attempt = tmp_path / "attempt-1"
    async with composition(tmp_path.resolve() / "fixture", kora_capture) as local:
        request = admission(await local.workload(attempt.name))
        before = descriptors()
        launched = Launched()
        source = local.seed_checkout.source.anchor
        stamp = identities(seed_pins(request))

        async def run() -> CheckoutResult:
            with local.hold_seed():
                return await prepare(request, local.ctx, attempt)

        async with asyncio.timeout(10):
            with observing(launched.observe):
                if action == "expired":
                    deadline = ExecutionDeadline(
                        at=local.ctx.clock.now(),
                        scope_kind="attempt",
                        scope_id=attempt.name,
                        clock_uncertainty=timedelta(),
                        grace=DEADLINE_GRACE,
                    )
                    local.ctx = replace(local.ctx, deadline=deadline)
                    refusal = await protocol_error(local.workload("expired"))
                    assert refusal.code == "deadline_expired"
                    with pytest.raises(ExecutorError, match="deadline_due"):
                        await prepare(request, local.ctx, attempt)
                else:
                    pending = asyncio.create_task(run())
                    await launched.ready.wait()
                    if action == "stop":
                        refusal = await protocol_error(local.close())
                        assert refusal.code == "testing_seed_cleanup_unresolved"
                        assert not source.closed
                        assert (
                            await protocol_error(local.workload("later"))
                        ).code == "runtime_closed"
                        assert all(
                            any(
                                os.path.samestat(
                                    os.fstat(fd), loose(local.remote, oid).stat()
                                )
                                for fd in held_descriptors()
                            )
                            for oid in local.seed_checkout.object_ids
                        )
                    else:
                        pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending

        launched.verify(0 if action == "expired" else 2)
        assert identities(seed_pins(request)) == stamp
        assert descriptors() == before
        assert not (attempt / "candidate/seed.txt").exists()
        await local.close()
        assert source.closed

    assert descriptors() == baseline
    assert asyncio.all_tasks() == tasks


def held_descriptors() -> list[int]:
    found: list[int] = []
    for name in descriptors():
        try:
            os.fstat(int(name))
        except OSError as error:
            if error.errno != errno.EBADF:
                raise
        else:
            found.append(int(name))
    return found


@pytest.mark.parametrize(
    "changed", ["head", "branch", "text", "mode", "extra", "source"]
)
async def test_workload_checkout_requires_final_candidate(
    tmp_path: Path, kora_capture: Capture, changed: str
) -> None:
    async with composition(tmp_path.resolve() / "fixture", kora_capture) as local:
        request = admission(await local.workload("attempt-1"))
        attempt = tmp_path / "attempt-1"
        candidate = attempt / "candidate"
        files = {
            "head": candidate / ".git/HEAD",
            "branch": candidate / ".git/refs/heads/kora-attempt",
            "text": candidate / "seed.txt",
            "extra": candidate / "unexpected",
        }

        def change() -> None:
            if changed == "source":
                replace_entry(local.remote)
            elif changed == "mode":
                files["text"].chmod(0o700)
            else:
                files[changed].write_bytes(b"unexpected\n")

        launched = Launched(barrier=5, change=change)

        with (
            observing(launched.observe),
            pytest.raises(ExecutorError) as failed,
            local.hold_seed(),
        ):
            await prepare(request, local.ctx, attempt)

        launched.verify(6)
        assert failed.value.code == "step_failed"
        assert failed.value.exit_code == 1


async def test_workload_refuses_wrong_selection_and_malformed_seed(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with composition(tmp_path.resolve() / "fixture", kora_capture) as local:
        pins = seed_pins(admission(await local.workload("attempt-1")))
        local.commit = pins.ids[-1]
        original = loose(local.remote, pins.ids[0]).read_bytes()
        corrupt = (
            original[:-1],
            original + b"extra",
            original + original,
            zlib.compress(b"commit 2\0x"),
            zlib.compress(b"blob 1\0x"),
            zlib.compress(b"commit 1\0x"),
            zlib.compress(b"x" * (TRANSFER_BYTES + 1)),
            b"x" * (TRANSFER_BYTES + 1),
        )

        with pytest.raises(KoraProtocolError, match="testing_seed_binding_invalid"):
            await local.workload("attempt-2")
        with seed_objects.original_source(pins) as opened:
            damaged = tmp_path / "invalid"
            for body in corrupt:
                damaged.write_bytes(body)
                with (
                    damaged.open("rb") as source,
                    pytest.raises(ValueError, match="invalid seed"),
                ):
                    seed_objects.decode_objects(
                        pins, (source.fileno(), *opened.files[1:])
                    )

            damaged.write_bytes(b"x" * TRANSFER_BYTES)
            with (
                damaged.open("rb") as source,
                pytest.raises(ValueError, match="invalid seed"),
            ):
                seed_objects.decode_objects(pins, (*opened.files[:3], source.fileno()))


async def test_workload_checkout_refuses_with_failed_sink(tmp_path: Path) -> None:
    baseline = descriptors()
    pipe = Pipe.open()
    pipe.close_read_end()
    diagnostics = configure_process(
        CONFORMANCE_COMPONENT,
        LoggingSettings(level=Level.DEBUG),
        "broken-seed-sink",
        lambda: datetime.now(UTC),
        pipe.write_end,
    )
    capture = Capture(diagnostics, SecretScope(diagnostics), pipe, 5)
    try:
        async with composition(tmp_path.resolve() / "fixture", capture) as local:
            request = admission(await local.workload("attempt-1"))
            replace_entry(local.remote)

            with pytest.raises(ExecutorError, match="step_failed"):
                await prepare(request, local.ctx, tmp_path / "attempt-1")
            await until(lambda: diagnostics.state.snapshot().sink_failed)

            assert diagnostics.state.snapshot().sink_failures > 0
            assert not (tmp_path / "attempt-1/candidate/seed.txt").exists()
    finally:
        capture.scope.release()
        drained = diagnostics.shutdown(5)
        pipe.close_write_end()
    assert drained
    assert not diagnostics.writer_is_alive()
    assert descriptors() == baseline


async def test_workload_checkout_partial_owner_open_releases_files(
    tmp_path: Path, kora_capture: Capture
) -> None:
    root = tmp_path.resolve() / "fixture"
    sockets = tmp_path / "sockets"
    sockets.touch()
    before = descriptors()

    refusal = await protocol_error(
        LocalComposition.open(root, sockets, runtime_context(kora_capture))
    )

    assert refusal.code == "socket_directory_unsafe"
    assert (root / "repository.git/config").is_file()
    assert descriptors() == before


async def test_workload_checkout_refuses_previously_cancelled_task(
    tmp_path: Path, kora_capture: Capture
) -> None:
    async with composition(tmp_path.resolve() / "fixture", kora_capture) as local:
        attempt = tmp_path / "attempt-1"
        request = admission(await local.workload(attempt.name))
        started = asyncio.Event()

        async def cancelled() -> CheckoutResult:
            started.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.Event().wait()
            with local.hold_seed():
                return await prepare(request, local.ctx, attempt)

        async with asyncio.timeout(10):
            pending = asyncio.create_task(cancelled())
            await started.wait()
            pending.cancel()
            refusal = await protocol_error(pending)

        assert refusal.code == "workload_busy"
        assert not attempt.exists()


@pytest.mark.parametrize("invalid", [False, True])
async def test_workload_checkout_cancellation_waits_for_reaper(
    tmp_path: Path, kora_capture: Capture, invalid: bool
) -> None:
    async with composition(tmp_path.resolve() / "fixture", kora_capture) as local:
        attempt = tmp_path / "attempt-1"
        request = admission(await local.workload(attempt.name))
        before = descriptors()
        stops: list[asyncio.Task[object]] = []

        def cancel_at_join(frame: FrameType, event: str, argument: object) -> None:
            if event != "call" or frame.f_code is not observed.__code__ or stops:
                return
            if frame.f_back is None or frame.f_back.f_code is not prepare.__code__:
                return
            joining = frame.f_locals["observation"]
            assert isinstance(joining, asyncio.Task)
            stops.append(cast(asyncio.Task[object], joining))
            owner = asyncio.current_task()
            assert owner is not None
            owner.cancel()

        async def run() -> CheckoutResult:
            with local.hold_seed():
                if invalid:
                    replace_entry(local.remote)
                return await prepare(request, local.ctx, attempt)

        async with asyncio.timeout(10):
            with observing(cancel_at_join):
                pending = asyncio.create_task(run())
                if invalid:
                    with pytest.raises(ExecutorError, match="step_failed"):
                        await pending
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await pending

        (joined,) = stops
        assert joined.done()
        assert joined.result() is None
        assert descriptors() == before
        await local.close()
        assert local.seed_checkout.source.anchor.closed
