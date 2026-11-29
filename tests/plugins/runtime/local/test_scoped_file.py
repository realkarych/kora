import asyncio
import fcntl
import os
import signal
import socket
import sys
import threading
import unicodedata
from collections.abc import AsyncGenerator, Callable, Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import ParamSpec, TypeVar

import pytest

from kora.conformance.capture import Capture, captured
from kora.conformance.common import utc_now
from kora.observability import Level, LoggingSettings
from kora.plugins.runtime.local.bound_checkout import BoundCheckout
from kora.plugins.runtime.local.command import COMPONENT
from kora.plugins.runtime.local.file_role_protocol import (
    READ_BYTES,
    ROLE_MODULE,
    Commit,
    Correlation,
    Done,
    Frame,
    MutationTerminal,
    Prepare,
    Prepared,
    ReadAction,
    ReadSize,
    Refused,
    RoleReady,
    digest,
    receive,
    record_bytes,
    send,
)
from kora.plugins.runtime.local.reaper import AdoptedReaper
from kora.plugins.runtime.local.scoped_file import (
    NativeReadCall,
    OwnedFile,
    ReadAdmission,
    ReadCall,
    ReadFailure,
    ReadProof,
    ScopedFile,
    ScopedReadError,
)
from kora.plugins.runtime.local.workspace_target import WorkspaceTargetProof
from kora.protocols.lifetime import (
    EnvironmentVariable,
    ProcessDomain,
    ProcessLaunch,
    ProcessOutput,
    ProcessRegistration,
    new_operation_id,
)
from kora.protocols.time import Clock, SystemClock
from kora.runner.channels import BoundedChannel, DescriptorReadiness
from kora.runner.identity import (
    IdentityObservation,
    IdentityReader,
    IdentityState,
    NativeIdentityReader,
)
from kora.runner.native_io import NativeExecutor
from kora.runner.processes import GatedProcess, mapped_deadline_ns, start_gated
from tests.plugins.runtime.local.frames_support import StepClock, frame
from tests.plugins.runtime.local.test_scoped_shell import (
    assert_gone,
    gate_descriptors,
    subreaper,
)
from tests.plugins.runtime.local.test_workspace_target import (
    apfs_aliases,
    checkout_path,
    count_ancestry_names,
    fill_files,
    native_file_key,
    native_names,
    native_spelling_workspace,
)
from tests.runner.test_gated_process_settlement import (
    LeaderIdentity,
    OffsetClock,
)
from tests.support.local_peers import until

MARKER = "read-private-recovery-marker"
WINDOW_NS = 16_000_000_000
WITNESS_STDERR_BYTES = 16 * 8192


def cutoff(clock: Clock) -> int:
    return clock.monotonic_ns() + WINDOW_NS


class VerifyBarrier:
    def __init__(self, visit: int) -> None:
        self.visit = visit
        self.count = 0
        self.passed = asyncio.Event()
        self.proceed = threading.Event()
        self.loop = asyncio.get_running_loop()

    def verified(self) -> None:
        self.count += 1
        if self.count == self.visit:
            self.loop.call_soon_threadsafe(self.passed.set)
            assert self.proceed.wait(WINDOW_NS / 1_000_000_000)


class ReceiptReaper(AdoptedReaper):
    def __init__(self, *, refuse_release: bool = False) -> None:
        super().__init__(grace_ns=0, interval=0.02)
        self.receipts: list[int] = []
        self.refuse_release = refuse_release

    def release(self, pid: int) -> None:
        super().release(pid)
        self.receipts.append(pid)
        if self.refuse_release:
            self.refuse_release = False
            raise OSError("test-owned acknowledgement after wait")


class WitnessRead(ScopedFile):
    def __init__(
        self,
        checkout: BoundCheckout,
        *,
        attempt: object,
        session: object,
        diagnostics: Capture,
        clock: Clock,
        reaper: ReceiptReaper,
        barrier: VerifyBarrier | None,
        identities: IdentityReader | None,
        peer: tuple[str, ...],
        block_term: bool,
        substitute_registration: bool,
    ) -> None:
        super().__init__(
            checkout,
            attempt=attempt,
            session=session,
            attempt_token=diagnostics.scope.admit(MARKER),
            secrets=diagnostics.scope,
            clock=clock,
            reaper=reaper,
            identities=identities,
        )
        self.checkout = checkout
        self.barrier = barrier
        self.peer = peer
        self.block_term = block_term
        self.substitute_registration = substitute_registration
        self.gates: list[GatedProcess] = []
        self.executed = asyncio.Event()

    def _verify(self, cutoff: int) -> None:
        super()._verify(cutoff)
        if self.barrier is not None:
            self.barrier.verified()

    def observe_operation(self) -> OwnedFile | None:
        return self._active

    async def _execute(
        self, owned: OwnedFile, native: NativeExecutor
    ) -> str | MutationTerminal:
        result = await super()._execute(owned, native)
        self.executed.set()
        return result

    async def _read(
        self,
        owned: OwnedFile,
        gate: GatedProcess,
        registration: ProcessRegistration,
        channel: BoundedChannel,
        prepare: Prepare,
    ) -> bytes | MutationTerminal | None:
        if self.substitute_registration:
            registration = registration.model_copy()
        return await super()._read(owned, gate, registration, channel, prepare)

    def _launch(self, owned: OwnedFile, cutoff: int) -> GatedProcess:
        if self.peer:
            gate = start_gated(
                role_launch(self.checkout.path, self.peer, cutoff),
                owned.correlation.operation,
                self.checkout.anchor.descriptor,
                owned.call.cutoff_ns,
                self._clock,
                self._identities,
                raw_stdio=True,
                wait_owner=self._reaper,
            )
        elif self.block_term:
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
            try:
                gate = super()._launch(owned, cutoff)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        else:
            gate = super()._launch(owned, cutoff)
        self.gates.append(gate)
        return gate


def role_launch(root: Path, recipe: tuple[str, ...], deadline: int) -> ProcessLaunch:
    return ProcessLaunch(
        executable=sys.executable,
        argv=(sys.executable, "-I", *recipe, str(deadline)),
        environment=tuple(
            EnvironmentVariable(name=name, value=value)
            for name, value in (
                ("PATH", "/usr/bin:/bin"),
                ("PWD", str(root)),
                ("KORA_ATTEMPT_TOKEN", MARKER),
            )
        ),
        working_directory_resource_id=new_operation_id(),
        stdin=None,
        stdout=None,
        stderr=ProcessOutput.CAPTURE,
        domain=ProcessDomain.DETACHED,
    )


@dataclass(frozen=True)
class ReadFixture:
    owner: WitnessRead
    attempt: object
    session: object
    reaper: ReceiptReaper
    clock: Clock

    def call(self, path: str, current: Callable[[], bool] = lambda: True) -> ReadCall:
        return ReadCall(
            self.attempt,
            self.session,
            NativeReadCall(),
            ReadAction(path=path),
            cutoff(self.clock),
            current,
        )

    async def read(self, path: str) -> str:
        call = self.call(path)
        prepared = await self.owner.prepare(call)
        return await self.owner.complete(
            prepared.handle, ReadAdmission(call, ReadProof.INDEPENDENT)
        )


@pytest.fixture
def read_diagnostics() -> Generator[Capture]:
    with captured(
        COMPONENT, LoggingSettings(level=Level.DEBUG), "scoped-read", utc_now
    ) as diagnostics:
        yield diagnostics


@asynccontextmanager
async def read_fixture(
    root: Path,
    diagnostics: Capture,
    *,
    clock: Clock | None = None,
    barrier: VerifyBarrier | None = None,
    identities: IdentityReader | None = None,
    peer: tuple[str, ...] = (),
    refuse_release: bool = False,
    shared: ReceiptReaper | None = None,
    block_term: bool = False,
    substitute_registration: bool = False,
) -> AsyncGenerator[ReadFixture]:
    checkout = BoundCheckout.capture(root)
    reaper = ReceiptReaper(refuse_release=refuse_release) if shared is None else shared
    clock = SystemClock() if clock is None else clock
    attempt, session = object(), object()
    with subreaper():
        reaper.start()
        owner = WitnessRead(
            checkout,
            attempt=attempt,
            session=session,
            diagnostics=diagnostics,
            clock=clock,
            reaper=reaper,
            barrier=barrier,
            identities=identities,
            peer=peer,
            block_term=block_term,
            substitute_registration=substitute_registration,
        )
        try:
            yield ReadFixture(owner, attempt, session, reaper, clock)
        finally:
            if barrier is not None:
                barrier.proceed.set()
            try:
                assert await owner.settle(cutoff(clock))
            finally:
                if shared is None:
                    await reaper.stop()
                checkout.close()


def assert_reaped(gate: GatedProcess, reaper: ReceiptReaper) -> int:
    registration = gate.registration
    assert registration is not None
    assert gate.closed
    assert not gate.gate_close_failed
    assert gate.returncode is not None
    pid = registration.process.pid
    assert reaper.receipts.count(pid) == 1
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    assert_gone(registration.process)
    assert not gate.readiness()
    return gate.returncode


@dataclass(frozen=True)
class DirectRead:
    call: ReadCall
    correlation: Correlation


@asynccontextmanager
async def direct_role(
    active: ReadFixture, *, window: int = WINDOW_NS
) -> AsyncGenerator[tuple[GatedProcess, BoundedChannel, DirectRead, int]]:
    owned = DirectRead(
        replace(active.call("target"), cutoff_ns=active.clock.monotonic_ns() + window),
        Correlation(
            operation=new_operation_id(), generation=1, nonce=new_operation_id()
        ),
    )
    deadline = mapped_deadline_ns(owned.call.cutoff_ns, active.clock)
    root = active.owner.checkout
    gate = start_gated(
        role_launch(root.path, ("-m", ROLE_MODULE), deadline),
        owned.correlation.operation,
        root.anchor.descriptor,
        owned.call.cutoff_ns,
        active.clock,
        raw_stdio=True,
        wait_owner=active.reaper,
    )
    try:
        registration = await gate.prepare()
        await gate.acknowledge()
        yield gate, gate.borrow_channel(registration), owned, deadline
    finally:
        if not gate.closed:
            release = cutoff(active.clock)
            gate.signal(signal.SIGKILL, release)
            await gate.settle(release)
            await gate.drain(release)
            gate.release(release)


async def finish_role(gate: GatedProcess, active: ReadFixture) -> int:
    deadline = cutoff(active.clock)
    await gate.settle(deadline)
    await gate.drain(deadline)
    result = gate.release(deadline)
    assert result == assert_reaped(gate, active.reaper)
    return result


def independent(root: Path, lexical: str, resolved: str) -> WorkspaceTargetProof:
    return WorkspaceTargetProof(
        lexical=lexical,
        resolved=resolved,
        key=native_file_key(root / resolved),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"", "строка ☃".encode()])
async def test_scoped_read_requires_one_exact_body_including_empty(
    tmp_path: Path, body: bytes, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_bytes(body)
    async with read_fixture(root, read_diagnostics) as active:
        async with direct_role(active) as (gate, channel, owned, deadline):
            release = owned.call.cutoff_ns
            ready, _ = await receive(channel, release, Frame.READY, RoleReady)
            action = owned.call.action
            await send(
                channel,
                release,
                Frame.PREPARE,
                Prepare(
                    call=owned.correlation, ready=ready, action=action, cutoff=deadline
                ),
            )
            prepared, payload = await receive(
                channel, release, Frame.PREPARED, Prepared
            )
            assert prepared.call == owned.correlation
            assert prepared.action == digest(record_bytes(action))
            assert not isinstance(prepared.outcome, Refused)
            assert prepared.outcome.target == independent(root, "target", "target")
            commit = Commit(
                call=owned.correlation,
                prepared=digest(payload),
                challenge=new_operation_id(),
            )
            await send(channel, release, Frame.COMMIT, commit)
            done, _ = await receive(channel, release, Frame.DONE, Done)
            assert done == Done(commit=commit, outcome=ReadSize(size=len(body)))
            assert await channel.read_typed_frame(
                release, {Frame.READ_BODY: len(body)}
            ) == (Frame.READ_BODY, body)
            await channel.expect_eof(release)
            assert channel.closed
            assert await finish_role(gate, active) == 0
        assert await active.read("target") == body.decode()
        installed = active.owner.gates[-1]
        launch = getattr(installed, "_launch", None)
        assert isinstance(launch, ProcessLaunch)
        assert launch.argv[:4] == (sys.executable, "-I", "-m", ROLE_MODULE)
        assert {item.name: item.value for item in launch.environment} == {
            "PATH": "/usr/bin:/bin",
            "PWD": str(root),
            "KORA_ATTEMPT_TOKEN": MARKER,
        }
        assert assert_reaped(installed, active.reaper) == 0


@pytest.mark.asyncio
async def test_scoped_read_rejects_stale_cross_bound_and_concurrent_admission(
    tmp_path: Path, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("owned read")
    (root / "different").write_text("other object")
    async with read_fixture(root, read_diagnostics) as active:
        for changed in ({"attempt": object()}, {"session": object()}):
            with pytest.raises(ScopedReadError) as wrong_binding:
                await active.owner.prepare(replace(active.call("target"), **changed))
            assert wrong_binding.value.reason is ReadFailure.REJECTED
            assert not active.owner.gates

        call = active.call("target")
        admitted = ReadAdmission(call, independent(root, "target", "target"))
        prepared = await active.owner.prepare(call)
        with pytest.raises(ScopedReadError) as busy:
            await active.owner.prepare(active.call("target"))
        assert busy.value.reason is ReadFailure.BUSY
        with pytest.raises(ScopedReadError) as handle:
            await active.owner.complete(object(), admitted)
        assert handle.value.reason is ReadFailure.REJECTED
        async with read_fixture(
            root, read_diagnostics, shared=active.reaper
        ) as sibling:
            other = sibling.call("target")
            other_prep = await sibling.owner.prepare(other)
            with pytest.raises(ScopedReadError) as cross_owner:
                await sibling.owner.complete(prepared.handle, admitted)
            assert cross_owner.value.reason is ReadFailure.REJECTED
            assert (
                await sibling.owner.complete(
                    other_prep.handle, ReadAdmission(other, ReadProof.INDEPENDENT)
                )
                == "owned read"
            )
        assert await active.owner.complete(prepared.handle, admitted) == "owned read"
        with pytest.raises(ScopedReadError) as replay:
            await active.owner.prepare(call)
        assert replay.value.reason is ReadFailure.REJECTED
        with pytest.raises(ScopedReadError) as handle_replay:
            await active.owner.complete(prepared.handle, admitted)
        assert handle_replay.value.reason is ReadFailure.REJECTED

        wrong_calls = (
            replace(call, native_call=NativeReadCall()),
            replace(call, action=ReadAction(path="different")),
            replace(call, attempt=object()),
            replace(call, session=object()),
        )
        for wrong in wrong_calls:
            current = active.call("target")
            next_prep = await active.owner.prepare(current)
            with pytest.raises(ScopedReadError) as stale:
                await active.owner.complete(prepared.handle, admitted)
            assert stale.value.reason is ReadFailure.REJECTED
            with pytest.raises(ScopedReadError) as rejected:
                await active.owner.complete(
                    next_prep.handle, ReadAdmission(wrong, ReadProof.INDEPENDENT)
                )
            assert rejected.value.reason is ReadFailure.REJECTED
            assert not active.owner.occupied
            assert_reaped(active.owner.gates[-1], active.reaper)

        current = active.call("target")
        next_prep = await active.owner.prepare(current)
        with pytest.raises(ScopedReadError) as wrong_target:
            await active.owner.complete(
                next_prep.handle,
                ReadAdmission(current, independent(root, "target", "different")),
            )
        assert wrong_target.value.reason is ReadFailure.REJECTED
        abandoned = await active.owner.prepare(active.call("target"))
        assert abandoned.handle is not next_prep.handle
        assert await active.owner.settle(cutoff(active.clock))
        assert await active.read("target") == "owned read"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation", ["leaf", "checkout", "ancestor", "freshness", None]
)
async def test_scoped_read_binds_path_root_and_physical_target(
    tmp_path: Path, mutation: str | None, read_diagnostics: Capture
) -> None:
    outer = tmp_path.resolve() / "outer"
    outer.mkdir()
    root = checkout_path(outer)
    leaf = root / "target"
    leaf.write_text("initial")
    (root / "alias").symlink_to("target")
    barrier = VerifyBarrier(2)
    async with read_fixture(root, read_diagnostics, barrier=barrier) as active:
        call = active.call(str(root / "alias"))
        evidence = independent(root, "alias", "target")
        prepared = await active.owner.prepare(call)
        assert prepared.target == evidence
        completing = asyncio.create_task(
            active.owner.complete(prepared.handle, ReadAdmission(call, evidence))
        )
        try:
            await asyncio.wait_for(barrier.passed.wait(), WINDOW_NS / 1_000_000_000)
            original = leaf.stat()
            if mutation is None:
                with pytest.raises(ScopedReadError) as duplicate:
                    await active.owner.complete(
                        prepared.handle, ReadAdmission(call, evidence)
                    )
                assert duplicate.value.reason is ReadFailure.REJECTED
                assert not completing.done()
            if mutation == "leaf":
                leaf.rename(root / "retained")
                leaf.write_text("replacement")
                assert native_file_key(leaf) != evidence.key
            elif mutation == "checkout":
                root.rename(outer / "retained")
                root.mkdir()
                leaf.write_text("replacement")
            elif mutation == "ancestor":
                outer.rename(outer.with_name("retained"))
                outer.mkdir()
                root.mkdir()
                leaf.write_text("replacement")
            elif mutation == "freshness":
                leaf.write_text("replacement of a different size")
                assert native_file_key(leaf) == evidence.key
                assert leaf.stat().st_size != original.st_size
        finally:
            barrier.proceed.set()
        if mutation is None:
            assert await completing == "initial"
        else:
            with pytest.raises(ScopedReadError) as refused:
                await completing
            assert refused.value.reason is ReadFailure.REFUSED
        assert_reaped(active.owner.gates[-1], active.reaper)
        assert barrier.count == 2


@pytest.mark.asyncio
async def test_scoped_read_refuses_unprovable_paths(
    tmp_path: Path, read_diagnostics: Capture
) -> None:
    base = tmp_path.resolve()
    root = checkout_path(base)
    (base / "outside").touch()
    (root / "target").touch()
    (root / "escape").symlink_to("../outside")
    (root / "cycle").symlink_to("cycle")
    (root / "hard").hardlink_to(root / "target")
    os.mkfifo(root / "pipe")
    cursor = root
    path = "/".join("a" for _ in range(17))
    for _ in range(16):
        cursor /= "a"
        cursor.mkdir()
    (cursor / "a").touch()
    async with read_fixture(root, read_diagnostics) as active:
        for spelling in ("escape", "cycle", "target", "hard", "pipe", "missing/a"):
            with pytest.raises(ScopedReadError) as refusal:
                await active.read(spelling)
            assert refusal.value.reason is ReadFailure.REFUSED
            assert_reaped(active.owner.gates[-1], active.reaper)
        previous = len(active.owner.gates)
        for spelling in (
            "@target",
            "~/target",
            " target",
            "target ",
            "target\u2003suffix",
            "\ufefftarget",
            "target\r",
            "./target",
            "a/../target",
            "a//target",
            "target/",
            str(base / "outside"),
            "x" * 256,
            path,
        ):
            with pytest.raises(ScopedReadError) as refusal:
                await active.read(spelling)
            assert refusal.value.reason is ReadFailure.REJECTED
            assert len(active.owner.gates) == previous
        (root / "native space").write_text("literal")
        assert await active.read("native space") == "literal"


if sys.platform == "darwin":

    @pytest.mark.asyncio
    async def test_scoped_read_apfs_refuses_case_only_same_inode_and_unicode_alias(
        tmp_path: Path, read_diagnostics: Capture
    ) -> None:
        parent = tmp_path.resolve()
        with native_spelling_workspace(parent, True) as root:
            assert apfs_aliases(root)
            leaf = root / "target"
            leaf.write_text("initial")
            (root / "café").write_text("exact Unicode")
            stored = next(
                name
                for name in native_names(root)
                if unicodedata.normalize("NFC", name) == "café"
            )
            equivalent = unicodedata.normalize(
                "NFD" if stored == "café" else "NFC", stored
            )
            assert equivalent != stored
            assert native_file_key(root / equivalent) == native_file_key(root / stored)
            barrier = VerifyBarrier(2)
            async with read_fixture(root, read_diagnostics, barrier=barrier) as active:
                call = active.call(leaf.name)
                evidence = independent(root, leaf.name, leaf.name)
                prepared = await active.owner.prepare(call)
                completing = asyncio.create_task(
                    active.owner.complete(
                        prepared.handle, ReadAdmission(call, evidence)
                    )
                )
                try:
                    await asyncio.wait_for(
                        barrier.passed.wait(), WINDOW_NS / 1_000_000_000
                    )
                    renamed = leaf.with_name("Target")
                    leaf.rename(renamed)
                    assert leaf.name not in native_names(root)
                    assert renamed.name in native_names(root)
                    assert (
                        native_file_key(leaf)
                        == native_file_key(renamed)
                        == evidence.key
                    )
                finally:
                    barrier.proceed.set()
                with pytest.raises(ScopedReadError) as case:
                    await completing
                assert case.value.reason is ReadFailure.REFUSED
                assert await active.read(stored) == "exact Unicode"
                with pytest.raises(ScopedReadError) as unicode_alias:
                    await active.read(equivalent)
                assert unicode_alias.value.reason is ReadFailure.REFUSED
                for gate in active.owner.gates:
                    assert_reaped(gate, active.reaper)
        assert not os.path.ismount(root.parent)


@pytest.mark.asyncio
async def test_scoped_read_enforces_native_visit_and_operation_limits(
    tmp_path: Path, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    ranked = fill_files(root, 4097)
    assert len(ranked) == 4097
    before = gate_descriptors()
    async with read_fixture(root, read_diagnostics) as active:
        assert await active.read(ranked[4095]) == ""
        with pytest.raises(ScopedReadError) as excess:
            await active.read(ranked[4096])
        assert excess.value.reason is ReadFailure.REFUSED
    for name in ranked:
        (root / name).unlink()
    ancestry = count_ancestry_names(root)
    remaining = 8192 - ancestry
    assert remaining > 0
    checked = root
    components: list[str] = []
    while remaining >= 4096:
        for index in range(4096):
            (checked / f"entry-{index:05}").mkdir()
        name = native_names(checked)[4094]
        components.append(name)
        checked /= name
        remaining -= 4095
    assert remaining > 0
    ranked = fill_files(checked, remaining + 1)
    assert 2 * (ancestry + 4095 * len(components) + remaining) == 16384
    async with read_fixture(root, read_diagnostics) as active:
        assert await active.read("/".join((*components, ranked[-2]))) == ""
        path = "/".join((*components, ranked[-1]))
        call = active.call(path)
        prepared = await active.owner.prepare(call)
        assert prepared.target.key == native_file_key(checked / ranked[-1])
        with pytest.raises(ScopedReadError) as excess:
            await active.owner.complete(
                prepared.handle, ReadAdmission(call, ReadProof.INDEPENDENT)
            )
        assert excess.value.reason is ReadFailure.REFUSED
        assert_reaped(active.owner.gates[-1], active.reaper)
    assert gate_descriptors() == before


@asynccontextmanager
async def registered_sibling(
    active: ReadFixture,
) -> AsyncGenerator[tuple[GatedProcess, asyncio.StreamReader, asyncio.StreamWriter]]:
    command = "import os; os.write(1, b'ready'); os.write(1, os.read(0, 1))"
    launch = role_launch(
        active.owner.checkout.path, ("-c", command), cutoff(active.clock)
    )
    sibling = start_gated(
        launch,
        new_operation_id(),
        active.owner.checkout.anchor.descriptor,
        cutoff(active.clock),
        active.clock,
        stdio_limit=8192,
        wait_owner=active.reaper,
    )
    try:
        await sibling.prepare()
        await sibling.acknowledge()
        reader, writer = sibling.borrow_stdio()
        assert await asyncio.wait_for(reader.readexactly(5), 4) == b"ready"
        yield sibling, reader, writer
    finally:
        if not sibling.closed:
            sibling.signal(signal.SIGKILL, cutoff(active.clock))
            await finish_role(sibling, active)


class ObservedIdentity(LeaderIdentity):
    def __init__(self) -> None:
        super().__init__()
        self.observed = asyncio.Event()

    def read(self, pid: int) -> IdentityObservation:
        result = super().read(pid)
        if self.mode == "unknown":
            self.observed.set()
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["responsive", "stopped", "unverified"])
async def test_scoped_read_escalates_exact_pre_ack_child_while_verifier_is_held(
    tmp_path: Path, condition: str, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("after cleanup")
    barrier = VerifyBarrier(1)
    identities = ObservedIdentity()
    clock = OffsetClock()
    async with read_fixture(
        root,
        read_diagnostics,
        barrier=barrier,
        identities=identities,
        clock=clock,
        block_term=condition == "stopped",
    ) as active:
        async with registered_sibling(active) as (sibling, reader, writer):
            call = active.call("target")
            preparing = asyncio.create_task(active.owner.prepare(call))
            pid = None
            try:
                await asyncio.wait_for(barrier.passed.wait(), WINDOW_NS / 1_000_000_000)
                (gate,) = active.owner.gates
                registration = gate.registration
                assert registration is not None
                pid = registration.process.pid
                if condition != "responsive":
                    os.kill(pid, signal.SIGSTOP)
                    stopped, status = await asyncio.to_thread(
                        os.waitpid, pid, os.WUNTRACED
                    )
                    assert stopped == pid
                    assert os.WIFSTOPPED(status)
                if condition == "unverified":
                    identities.pin(registration)
                    identities.mode = "unknown"
                assert not await active.owner.settle(clock.monotonic_ns())
                pending = active.owner.settle(clock.monotonic_ns() + 20_000_000)
                assert not await pending
                assert active.owner.occupied
                assert not preparing.done()
                for _ in range(2):
                    with pytest.raises(ScopedReadError) as busy:
                        await active.owner.prepare(active.call("target"))
                    assert busy.value.reason is ReadFailure.BUSY
                    assert not await active.owner.settle(clock.monotonic_ns())
                    assert len(active.owner.gates) == barrier.count == 1
                if condition == "unverified":
                    await asyncio.wait_for(identities.observed.wait(), 4)
                    assert gate.returncode is None
                    assert pid not in active.reaper.receipts
                    assert NativeIdentityReader().read(pid).process is not None
                else:
                    await until(lambda: gate.closed)
                    observed = assert_reaped(gate, active.reaper)
                    if condition == "stopped":
                        assert observed == -signal.SIGKILL
                    else:
                        assert observed >= 0
                    assert active.owner.occupied
                    assert not preparing.done()
                    assert read_diagnostics.scope.registered_count() > 0
                assert sibling.returncode is None
                writer.write(b"a")
                await writer.drain()
                assert await asyncio.wait_for(reader.readexactly(1), 4) == b"a"
                assert await finish_role(sibling, active) == 0
            finally:
                if condition == "unverified" and pid is not None:
                    identities.mode = "native"
                    os.kill(pid, signal.SIGCONT)
                barrier.proceed.set()
            with pytest.raises(ScopedReadError) as stopped_call:
                await preparing
            assert stopped_call.value.reason is ReadFailure.STOPPED
            assert await active.owner.settle(cutoff(clock))
            assert_reaped(gate, active.reaper)
            assert await active.read("target") == "after cleanup"


REAL_ROLE_WITNESS = """
import errno
import fcntl
import os
import stat
import sys
Descriptor = tuple[int, int, int, int, int]
def require(condition: bool, exit_status: int) -> None:
    if not condition:
        raise SystemExit(exit_status)
def descriptor_inventory() -> dict[int, Descriptor]:
    seen: set[int] = set()
    try:
        with os.scandir('/dev/fd') as entries:
            for index, entry in enumerate(entries):
                require(index < 32, 85)
                seen.add(int(entry.name))
    except (OSError, ValueError):
        raise SystemExit(85) from None
    held: dict[int, Descriptor] = {}
    try:
        for fd in seen:
            try:
                info = os.fstat(fd)
            except OSError as error:
                if error.errno != errno.EBADF:
                    raise
            else:
                held[fd] = (
                    info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode),
                    fcntl.fcntl(fd, fcntl.F_GETFL), fcntl.fcntl(fd, fcntl.F_GETFD),
                )
    except OSError:
        raise SystemExit(86) from None
    return held
before_ctypes = descriptor_inventory()
require(before_ctypes.keys() == {0, 1, 2}, 87)
import ctypes
after_ctypes = descriptor_inventory()
require(all(after_ctypes.get(fd) == value for fd, value in before_ctypes.items()), 94)
opened = after_ctypes.keys() - before_ctypes.keys()
if opened:
    require(
        len(opened) == 1
        and sys.platform == 'linux'
        and os.uname().machine == 'x86_64'
        and sys.implementation.name == 'cpython'
        and sys.version_info[:3] == (3, 15, 0)
        and sys.version_info.releaselevel == 'final',
        95,
    )
    device, inode, kind, access, flags = after_ctypes[opened.pop()]
    try:
        executable = os.stat('/proc/self/exe')
    except OSError:
        raise SystemExit(96) from None
    require(
        kind == stat.S_IFREG
        and (device, inode) == (executable.st_dev, executable.st_ino)
        and (access & (os.O_ACCMODE | os.O_PATH)) == os.O_RDONLY
        and bool(flags & fcntl.FD_CLOEXEC),
        96,
    )
from kora.plugins.runtime.local.file_role import main
provided = {'PATH', 'PWD', 'KORA_ATTEMPT_TOKEN'}
implicit = {'LC_CTYPE'}
if sys.platform == 'darwin':
    implicit.add('__CF_USER_TEXT_ENCODING')
require(provided <= set(os.environ) <= provided | implicit, 81)
require(os.environ['PATH'] == '/usr/bin:/bin', 82)
require(os.environ['PWD'] == os.getcwd(), 83)
require(os.environ['KORA_ATTEMPT_TOKEN'] == 'read-private-recovery-marker', 84)
require(descriptor_inventory() == after_ctypes, 97)
require(os.fstat(0) == os.fstat(1), 88)
observed = []
def audit(event, values):
    if event == 'socket.__new__' and not observed:
        try:
            os.fstat(1)
        except OSError as error:
            require(error.errno == errno.EBADF, 89)
        else:
            raise SystemExit(89)
        observed.append(event)
try:
    sys.addaudithook(audit)
except RuntimeError:
    raise SystemExit(90) from None
block = b's' * 8192
for _ in range(16):
    remaining = memoryview(block)
    while remaining:
        try:
            written = os.write(2, remaining)
        except OSError:
            raise SystemExit(91) from None
        require(0 < written <= len(remaining), 92)
        remaining = remaining[written:]
sys.argv = ['role', sys.argv[-1]]
result = main()
require(observed == ['socket.__new__'], 93)
raise SystemExit(result)
"""


PEER = """
import asyncio
import os
import signal
import socket
import sys
from pathlib import Path
from kora.plugins.runtime.local.file_role_protocol import (
    Commit, Done, Frame, Prepare, Prepared, ReadSize, RoleReady, TargetReady,
    digest, record_bytes, receive, send,
)
from kora.plugins.runtime.local.workspace_target import WorkspaceTarget, workspace_cwd
from kora.protocols.lifetime import new_operation_id
from kora.protocols.time import SystemClock
from kora.runner.channels import BoundedChannel, ChannelError, TYPED_HEADER

case = sys.argv[1]
cutoff = int(sys.argv[-1])
clock = SystemClock()
negative_ready = {'no-ready', 'malformed-ready', 'wrong-lineage', 'other-registration'}
async def go():
    if case in negative_ready:
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    os.close(1)
    with (
        socket.socket(fileno=0) as endpoint,
        workspace_cwd(os.environ['PWD']) as checkout,
    ):
        channel = BoundedChannel(endpoint, clock)
        target = WorkspaceTarget(checkout, cutoff, clock)
        try:
            await conversation(channel, target)
        except ChannelError:
            return
        finally:
            target.close()
            channel.close()
async def witness_no_action(channel):
    byte = await asyncio.get_running_loop().sock_recv(channel._endpoint, 1)
    Path('observed-ready-byte' if byte else 'observed-ready-eof').touch()
    assert not byte
async def conversation(channel, target):
    ready = RoleReady(version='1', root=target.root)
    if case in ('pre-ready', 'no-ready'):
        Path('awaiting-ready').touch()
        if case == 'no-ready':
            await witness_no_action(channel)
            return
        while not Path('release-ready').exists():
            await asyncio.sleep(0.001)
    if case == 'malformed-ready':
        await channel.write_typed_frame(Frame.READY, b'{}', cutoff)
        await witness_no_action(channel)
        return
    if case == 'wrong-lineage':
        ready = ready.model_copy(update={'root': ready.root.model_copy(
            update={'lineage': 'sha256:' + '0' * 64}
        )})
    await send(channel, cutoff, Frame.READY, ready)
    if case in negative_ready:
        await witness_no_action(channel)
        return
    request, _ = await receive(channel, cutoff, Frame.PREPARE, Prepare)
    Path('received-prepare').touch()
    correlation = request.call
    if case == 'wrong-generation':
        correlation = correlation.model_copy(
            update={'generation': correlation.generation + 1}
        )
    proof = target.prepare(request.action.path)
    payload = Prepared(call=correlation, action=digest(record_bytes(request.action)),
                       outcome=TargetReady(target=proof))
    await send(channel, cutoff, Frame.PREPARED, payload)
    if case == 'early-prefix':
        await channel._write(b'\\x00', cutoff)
        await channel.expect_eof(cutoff)
        return
    if case in ('early-eof', 'wrong-generation'):
        return
    if case in ('hold-commit', 'stop-issued', 'lost-issued', 'partial-commit'):
        Path('awaiting-commit').touch()
        if case == 'partial-commit':
            while not Path('inspect-partial').exists():
                await asyncio.sleep(0.001)
            prefix = channel._endpoint.recv(TYPED_HEADER.size, socket.MSG_PEEK)
            length, kind = TYPED_HEADER.unpack(prefix)
            assert kind == Frame.COMMIT and 0 < length <= 512
            Path('observed-partial').touch()
        while not Path('release-commit').exists():
            await asyncio.sleep(0.001)
    commit, _ = await receive(channel, cutoff, Frame.COMMIT, Commit)
    assert commit.call == request.call
    assert commit.prepared == digest(record_bytes(payload))
    actual = commit
    if case == 'challenge':
        actual = commit.model_copy(update={'challenge': new_operation_id()})
    if case == 'no-terminal':
        return
    if case == 'oversize-done':
        done = Done(commit=actual, outcome=ReadSize(size=8192))
        malformed = record_bytes(done).replace(b'8192}', b'8193}')
        await channel.write_typed_frame(Frame.DONE, malformed, cutoff)
        await channel.expect_eof(cutoff)
        return
    body = b'a'
    length = 0 if case == 'missing-empty-body' else len(body)
    await send(
        channel, cutoff, Frame.DONE, Done(commit=actual, outcome=ReadSize(size=length))
    )
    if case in ('missing-empty-body', 'missing-body'):
        return
    if case == 'truncated-body':
        await channel._write(TYPED_HEADER.pack(1, Frame.READ_BODY), cutoff)
        return
    if case == 'oversize-body':
        await channel._write(TYPED_HEADER.pack(8193, Frame.READ_BODY), cutoff)
        await channel.expect_eof(cutoff)
        return
    if case == 'short-body':
        body = b''
    if case == 'long-body':
        body = b'aa'
    await channel.write_typed_frame(Frame.READ_BODY, body, cutoff)
    if case == 'nonzero-exit':
        Path('exact-body-sent').touch()
        raise SystemExit(37)
    if case == 'second-body':
        await channel.write_typed_frame(Frame.READ_BODY, body, cutoff)
    if case == 'duplicate-terminal':
        await send(
            channel, cutoff, Frame.DONE,
            Done(commit=actual, outcome=ReadSize(size=length)),
        )
    if case == 'trailing-byte':
        await channel._write(b'\\x00', cutoff)
    if case == 'stop-after-body':
        Path('body-sent').touch()
        await channel.expect_eof(cutoff)
asyncio.run(go())
"""


@contextmanager
def inheritable_file() -> Generator[int]:
    with open(os.devnull, "rb") as source:
        inherited = fcntl.fcntl(source.fileno(), fcntl.F_DUPFD, 129)
        try:
            assert os.get_inheritable(inherited)
            yield inherited
        finally:
            os.close(inherited)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "real-witness",
        "pre-ready",
        "no-ready",
        "malformed-ready",
        "wrong-lineage",
        "other-registration",
    ],
)
async def test_scoped_read_post_exec_ready_precedes_action_bytes(
    tmp_path: Path, case: str, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("a")
    command = (
        ("-c", REAL_ROLE_WITNESS) if case == "real-witness" else ("-c", PEER, case)
    )
    with inheritable_file() as descriptor:
        async with read_fixture(
            root,
            read_diagnostics,
            peer=command,
            substitute_registration=case == "other-registration",
        ) as active:
            await check_ready_case(root, case, active)
        assert os.get_inheritable(descriptor)


async def check_ready_case(root: Path, case: str, active: ReadFixture) -> None:
    operation = asyncio.create_task(active.read("target"))
    if case in ("pre-ready", "no-ready"):
        await until((root / "awaiting-ready").exists)
        gate = active.owner.gates[-1]
        assert getattr(gate, "_activated", None) is True
        channel = framed(gate)
        assert read_waiter(channel) is not None
        assert write_waiter(channel) is None
        assert not (root / "received-prepare").exists()
        if case == "pre-ready":
            (root / "release-ready").touch()
        else:
            active.owner.stop()
    if case == "real-witness":
        try:
            result = await operation
        except ScopedReadError as error:
            gate = active.owner.gates[-1] if active.owner.gates else None
            discarded = gate.capture_bytes if gate is not None else 0
            raise AssertionError(
                {
                    "outcome": error.reason.value,
                    "gate_present": gate is not None,
                    "activated": getattr(gate, "_activated", None),
                    "closed": gate.closed if gate is not None else None,
                    "returncode": gate.returncode if gate is not None else None,
                    "stderr_discarded_bounded": min(discarded, WITNESS_STDERR_BYTES),
                    "stderr_above_witness": discarded > WITNESS_STDERR_BYTES,
                    "occupied": active.owner.occupied,
                }
            ) from error
        assert result == "a"
        gate = active.owner.gates[-1]
        assert gate.capture_bytes == WITNESS_STDERR_BYTES
        actual = getattr(gate, "_launch", None)
        assert isinstance(actual, ProcessLaunch)
        assert tuple(item.name for item in actual.environment) == (
            "PATH",
            "PWD",
            "KORA_ATTEMPT_TOKEN",
        )
    elif case == "pre-ready":
        assert await operation == "a"
        assert (root / "received-prepare").exists()
    else:
        with pytest.raises(ScopedReadError):
            await operation
        assert (root / "observed-ready-eof").exists()
        assert not (root / "observed-ready-byte").exists()
    assert assert_reaped(active.owner.gates[-1], active.reaper) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["initial", "header", "body", "cutoff", "missing-generation", "path"]
)
async def test_scoped_read_initial_prepare_is_bounded_by_launch_cutoff(
    tmp_path: Path, case: str, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("a")
    async with read_fixture(root, read_diagnostics) as active:
        async with direct_role(active, window=1_600_000_000) as (
            gate,
            channel,
            owned,
            deadline,
        ):
            initial = owned.call.cutoff_ns
            ready, _ = await receive(channel, initial, Frame.READY, RoleReady)
            request = Prepare(
                call=owned.correlation,
                ready=ready,
                action=ReadAction(path="unavailable" if case == "path" else "target"),
                cutoff=deadline + int(case == "cutoff"),
            )
            payload = record_bytes(request)
            if case == "missing-generation":
                payload = payload.replace(b'"generation":1,', b"")
            encoded = frame(Frame.PREPARE, payload)
            if case != "initial":
                count = {"header": 2, "body": len(encoded) - 1}.get(case, len(encoded))
                await asyncio.get_running_loop().sock_sendall(
                    endpoint(channel), encoded[:count]
                )
            if case == "path":
                prepared, _ = await receive(channel, initial, Frame.PREPARED, Prepared)
                assert prepared.call == request.call
                assert prepared.outcome == Refused(code="path")
                await channel.expect_eof(initial)
                assert await finish_role(gate, active) == 0
            else:
                assert await finish_role(gate, active) == 72
                if case in ("initial", "header", "body"):
                    assert active.clock.monotonic_ns() >= initial


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "wrong-generation",
        "challenge",
        "no-terminal",
        "missing-empty-body",
        "missing-body",
        "truncated-body",
        "short-body",
        "long-body",
        "second-body",
        "duplicate-terminal",
        "trailing-byte",
        "oversize-done",
        "oversize-body",
        "nonzero-exit",
    ],
)
async def test_scoped_read_refuses_unmatched_terminal_or_body(
    tmp_path: Path, case: str, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("a")
    before = gate_descriptors()
    async with read_fixture(root, read_diagnostics, peer=("-c", PEER, case)) as active:
        with pytest.raises(ScopedReadError) as refusal:
            await active.read("target")
        assert refusal.value.reason is ReadFailure.LOST
        status = assert_reaped(active.owner.gates[-1], active.reaper)
        if case == "nonzero-exit":
            assert (root / "exact-body-sent").exists()
            assert status == 37
        assert not active.owner.occupied
    assert gate_descriptors() == before


def framed(gate: GatedProcess) -> BoundedChannel:
    candidate = getattr(gate, "_stdio", None)
    assert isinstance(candidate, BoundedChannel)
    return candidate


def read_waiter(channel: BoundedChannel) -> DescriptorReadiness | None:
    waiter = getattr(channel, "_reader", None)
    assert waiter is None or isinstance(waiter, DescriptorReadiness)
    return waiter


def write_waiter(channel: BoundedChannel) -> DescriptorReadiness | None:
    waiter = getattr(channel, "_writer", None)
    assert waiter is None or isinstance(waiter, DescriptorReadiness)
    return waiter


def endpoint(channel: BoundedChannel) -> socket.socket:
    descriptor = getattr(channel, "_endpoint", None)
    assert isinstance(descriptor, socket.socket)
    return descriptor


def saturate(channel: BoundedChannel) -> int:
    count = 0
    transport = endpoint(channel)
    for size in (1024, 1):
        for _ in range(4096):
            try:
                count += transport.send(b"~" * size)
            except BlockingIOError:
                break
        else:
            raise AssertionError("send buffer did not block")
    return count


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "early-prefix",
        "early-eof",
        "partial-commit",
        "hold-commit",
        "lost-issued",
        "stop-issued",
    ],
)
async def test_scoped_read_observes_peer_through_final_guarded_send(
    tmp_path: Path, case: str, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("a")
    async with read_fixture(root, read_diagnostics, peer=("-c", PEER, case)) as active:
        live = True
        guarded = 0
        filled = 0

        def current() -> bool:
            nonlocal guarded, filled
            owner = active.owner.observe_operation()
            if owner is not None and owner.commit is not None and not owner.issued:
                channel = framed(active.owner.gates[-1])
                if getattr(channel, "_writing", None):
                    guarded += 1
                    if guarded == 2 and case == "partial-commit":
                        filled = saturate(channel)
            return live

        call = active.call("target", current)
        preparing = asyncio.create_task(active.owner.prepare(call))
        await until(lambda: bool(active.owner.gates))
        owned = active.owner.observe_operation()
        assert owned is not None
        if case in ("early-prefix", "early-eof"):
            await until(owned.stopped.is_set)
            (observed,) = await asyncio.gather(preparing, return_exceptions=True)
            if isinstance(observed, ScopedReadError):
                assert observed.reason is ReadFailure.LOST
            else:
                assert not isinstance(observed, BaseException)
                with pytest.raises(ScopedReadError):
                    await active.owner.complete(
                        observed.handle, ReadAdmission(call, ReadProof.INDEPENDENT)
                    )
            assert not owned.issued
        else:
            prepared = await preparing
            await until((root / "awaiting-commit").exists)
            channel = framed(active.owner.gates[-1])
            reader = read_waiter(channel)
            assert reader is not None
            assert not reader.ready.done()
            completing = asyncio.create_task(
                active.owner.complete(
                    prepared.handle, ReadAdmission(call, ReadProof.INDEPENDENT)
                )
            )
            if case == "partial-commit":
                await until(lambda: write_waiter(channel) is not None)
                writer = write_waiter(channel)
                assert writer is not None
                assert not writer.ready.done()
                assert read_waiter(channel) is reader
                assert guarded == 2
                assert filled > 0
                assert not owned.issued
                (root / "inspect-partial").touch()
                await until((root / "observed-partial").exists)
                assert write_waiter(channel) is writer
                assert not writer.ready.done()
                assert not owned.issued
                active.owner.stop()
            else:
                await until(lambda: owned.issued)
                assert guarded == 2
                assert read_waiter(channel) is reader
                assert not reader.ready.done()
                if case == "lost-issued":
                    live = False
                elif case == "stop-issued":
                    active.owner.stop()
                (root / "release-commit").touch()
            if case == "hold-commit":
                assert await completing == "a"
            else:
                with pytest.raises(ScopedReadError) as refusal:
                    await completing
                expected = (
                    ReadFailure.LOST if case == "lost-issued" else ReadFailure.STOPPED
                )
                assert refusal.value.reason is expected
            assert owned.issued == (case != "partial-commit")
            assert read_waiter(channel) is None
            assert write_waiter(channel) is None
            assert channel.closed
        assert await active.owner.settle(cutoff(active.clock))
        assert_reaped(active.owner.gates[-1], active.reaper)


@pytest.mark.asyncio
async def test_scoped_read_stops_masks_and_proves_actual_release(
    tmp_path: Path, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    leaf = root / "target"
    private = "private café"
    read_diagnostics.scope.register(private)
    read_diagnostics.scope.register("q" * 8)
    clock = StepClock()
    before = gate_descriptors()
    async with read_fixture(root, read_diagnostics, clock=clock) as active:
        boundary = "é" * 4096
        leaf.write_text(boundary)
        assert len(leaf.read_bytes()) == READ_BYTES
        assert await active.read("target") == boundary
        for body in (
            leaf.read_bytes() + b"x",
            b"\xc0\xaf",
            b"qqqqqqqq|" * (READ_BYTES // 9),
        ):
            leaf.write_bytes(body)
            with pytest.raises(ScopedReadError) as refusal:
                await active.read("target")
            assert refusal.value.reason is ReadFailure.REFUSED
            assert_reaped(active.owner.gates[-1], active.reaper)

        leaf.write_text(f"prefix {private} suffix")
        assert await active.read("target") == "prefix [redacted] suffix"
        (root / private).write_text("masked")
        before_private = len(active.owner.gates)
        with pytest.raises(ScopedReadError) as secret_path:
            await active.read(private)
        assert secret_path.value.reason is ReadFailure.REJECTED
        assert len(active.owner.gates) == before_private

        call = active.call("target")
        prepared = await active.owner.prepare(call)
        clock.advance(call.cutoff_ns - clock.monotonic_ns())
        assert clock.monotonic_ns() == call.cutoff_ns
        with pytest.raises(ScopedReadError) as expired:
            await active.owner.complete(
                prepared.handle, ReadAdmission(call, ReadProof.INDEPENDENT)
            )
        assert expired.value.reason is ReadFailure.EXPIRED
        assert await active.owner.settle(cutoff(active.clock))
        assert_reaped(active.owner.gates[-1], active.reaper)

    barrier = VerifyBarrier(2)
    async with read_fixture(root, read_diagnostics, barrier=barrier) as active:
        completing = asyncio.create_task(active.read("target"))
        try:
            await asyncio.wait_for(barrier.passed.wait(), WINDOW_NS / 1_000_000_000)
            completing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await completing
            assert not await active.owner.settle(active.clock.monotonic_ns())
            assert active.owner.occupied
            await until(lambda: active.owner.gates[-1].closed)
            assert_reaped(active.owner.gates[-1], active.reaper)
        finally:
            barrier.proceed.set()
        assert await active.owner.settle(cutoff(active.clock))

    async with read_fixture(
        root, read_diagnostics, peer=("-c", PEER, "stop-after-body")
    ) as active:
        reading = asyncio.create_task(active.read("target"))
        await until((root / "body-sent").exists)
        assert not reading.done()
        assert active.owner.occupied
        active.owner.stop()
        with pytest.raises(ScopedReadError) as stopped:
            await reading
        assert stopped.value.reason is ReadFailure.STOPPED
        assert_reaped(active.owner.gates[-1], active.reaper)

    async with read_fixture(root, read_diagnostics, refuse_release=True) as active:
        with pytest.raises(ScopedReadError) as unavailable:
            await active.read("target")
        assert unavailable.value.reason is ReadFailure.LOST
        gate = active.owner.gates[-1]
        receipt = gate.returncode
        assert receipt == 0
        assert await active.owner.settle(cutoff(active.clock))
        assert assert_reaped(gate, active.reaper) == receipt

    assert gate_descriptors() == before
    records = [
        record
        for record in read_diagnostics.finish()
        if record.get("event") == "runtime.local.scoped_file"
    ]
    assert records
    dumped = str(records)
    assert "settled" in dumped
    assert "expired" in dumped
    assert "stopped" in dumped
    assert private not in dumped
    assert str(root) not in dumped
    assert MARKER not in dumped
    assert "prefix" not in dumped


class MissingInitialIdentity(NativeIdentityReader):
    def __init__(self) -> None:
        super().__init__()
        self.unavailable_pid: int | None = None

    def read(self, pid: int) -> IdentityObservation:
        actual = super().read(pid)
        if self.unavailable_pid is None:
            assert actual.state is IdentityState.PRESENT
            assert actual.process is not None
            assert actual.process.identity.pid == pid
            self.unavailable_pid = pid
            return IdentityObservation(IdentityState.UNKNOWN)
        return actual


@pytest.mark.asyncio
async def test_scoped_read_reaps_unactivated_gate_without_initial_registration(
    tmp_path: Path, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("after initial refusal")
    identities = MissingInitialIdentity()
    async with read_fixture(root, read_diagnostics, identities=identities) as active:
        with pytest.raises(ScopedReadError) as refused:
            await active.owner.prepare(active.call("target"))

        assert refused.value.reason is ReadFailure.LOST
        (gate,) = active.owner.gates
        assert gate.registration is None
        assert getattr(gate, "_activated", None) is False
        assert gate.closed
        assert not gate.gate_close_failed
        assert gate.returncode is not None
        assert gate.returncode > 0
        pid = identities.unavailable_pid
        assert pid is not None
        assert active.reaper.receipts == [pid]
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        assert not active.owner.occupied
        assert not gate.readiness()
        assert await active.read("target") == "after initial refusal"


class RetryObservationClock(OffsetClock):
    def __init__(self) -> None:
        super().__init__()
        self.held_deadline: int | None = None
        self.waiting = asyncio.Event()
        self.cleaning = asyncio.Event()
        self.resume = asyncio.Event()

    async def sleep_until(self, deadline_ns: int) -> None:
        if deadline_ns != self.held_deadline:
            await super().sleep_until(deadline_ns)
            return
        self.waiting.set()
        try:
            await super().sleep_until(deadline_ns)
        finally:
            self.cleaning.set()
            await self.resume.wait()


@pytest.mark.asyncio
async def test_scoped_read_concurrent_observers_keep_their_original_retry_receipt(
    tmp_path: Path, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("after one confirmed release")
    barrier = VerifyBarrier(1)
    identities = ObservedIdentity()
    clock = RetryObservationClock()
    async with read_fixture(
        root, read_diagnostics, barrier=barrier, identities=identities, clock=clock
    ) as active:
        preparing = asyncio.create_task(active.owner.prepare(active.call("target")))
        observers: list[asyncio.Task[bool]] = []
        pid: int | None = None
        try:
            await asyncio.wait_for(barrier.passed.wait(), 4)
            (gate,) = active.owner.gates
            registration = gate.registration
            assert registration is not None
            pid = registration.process.pid
            os.kill(pid, signal.SIGSTOP)
            identity, status = await asyncio.to_thread(os.waitpid, pid, os.WUNTRACED)
            assert identity == pid
            assert os.WIFSTOPPED(status)
            identities.pin(registration)
            identities.mode = "unknown"
            active.owner.stop()
            barrier.proceed.set()
            with pytest.raises(ScopedReadError) as stopped:
                await preparing
            assert stopped.value.reason is ReadFailure.STOPPED
            owned = active.owner.observe_operation()
            assert owned is not None
            assert owned.retry is None
            assert gate.returncode is None

            observer_deadline = cutoff(clock)
            clock.held_deadline = observer_deadline
            first = asyncio.create_task(active.owner.settle(observer_deadline))
            observers.append(first)
            await asyncio.wait_for(clock.waiting.wait(), 4)
            original = owned.retry
            assert original is not None
            assert not original.done()

            assert not await active.owner.settle(cutoff(clock))
            await asyncio.wait_for(clock.cleaning.wait(), 4)
            assert not first.done()
            assert original.done()
            assert original.result() is False
            assert owned.retry is original

            later = asyncio.create_task(active.owner.settle(cutoff(clock)))
            observers.append(later)
            await until(lambda: owned.retry is not original)
            replacement = owned.retry
            assert replacement is not None
            assert not replacement.done()
            clock.resume.set()

            assert not await first
            assert not later.done()
            assert active.owner.occupied
            assert gate.returncode is None
            identities.mode = "native"
            os.kill(pid, signal.SIGCONT)
            pid = None
            assert await later
            assert assert_reaped(gate, active.reaper) >= 0
            assert await active.read("target") == "after one confirmed release"
        finally:
            clock.resume.set()
            barrier.proceed.set()
            identities.mode = "native"
            if pid is not None:
                os.kill(pid, signal.SIGCONT)
            await asyncio.gather(preparing, *observers, return_exceptions=True)


class NativeDeadlineClock(StepClock):
    def __init__(self) -> None:
        super().__init__()
        self.test_thread = threading.current_thread()
        self.native_cutoff: int | None = None
        self.observed_native_cutoff = threading.Event()

    def monotonic_ns(self) -> int:
        if (
            self.native_cutoff is not None
            and threading.current_thread() is not self.test_thread
        ):
            self.offset_ns += self.native_cutoff - super().monotonic_ns()
            self.observed_native_cutoff.set()
        return super().monotonic_ns()


@pytest.mark.asyncio
async def test_scoped_read_retains_native_checkout_deadline_as_first_cause(
    tmp_path: Path, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("never returned")
    clock = NativeDeadlineClock()
    async with read_fixture(root, read_diagnostics, clock=clock) as active:
        call = active.call("target")
        clock.native_cutoff = call.cutoff_ns

        with pytest.raises(ScopedReadError) as refused:
            await active.owner.prepare(call)

        assert clock.observed_native_cutoff.is_set()
        assert clock.monotonic_ns() == call.cutoff_ns
        assert any(deadline == call.cutoff_ns for deadline, _ in clock.sleepers)
        assert refused.value.reason is ReadFailure.EXPIRED
        assert_reaped(active.owner.gates[-1], active.reaper)


Parameters = ParamSpec("Parameters")
ExecutorResult = TypeVar("ExecutorResult")


class JoinBarrierExecutor(ThreadPoolExecutor):
    def __init__(self) -> None:
        super().__init__(max_workers=1)
        self.join_submitted = asyncio.Event()
        self.submissions = 0

    def submit(
        self,
        fn: Callable[Parameters, ExecutorResult],
        /,
        *args: Parameters.args,
        **kwargs: Parameters.kwargs,
    ) -> Future[ExecutorResult]:
        submitted = super().submit(fn, *args, **kwargs)
        self.submissions += 1
        if self.submissions == 2:
            self.join_submitted.set()
        return submitted


def scoped_read_outcomes(
    diagnostics: Capture,
) -> list[tuple[object, object, object, object]]:
    return [
        (row.get("level"), row.get("outcome"), row.get("issued"), row.get("released"))
        for row in diagnostics.finish()
        if row.get("event") == "runtime.local.scoped_file"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["expired", "lost", "cancelled"])
async def test_scoped_read_observes_accepted_outcome_after_native_worker_release(
    tmp_path: Path, condition: str, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("never returned")
    clock = StepClock()
    loop = asyncio.get_running_loop()
    before_native_join = threading.Event()
    may_join = threading.Event()
    authorized = True
    executor = JoinBarrierExecutor()
    loop.set_default_executor(executor)

    def occupy_native_join_worker() -> None:
        before_native_join.set()
        assert may_join.wait(WINDOW_NS / 1_000_000_000)

    def current() -> bool:
        return authorized

    worker = loop.run_in_executor(None, occupy_native_join_worker)
    try:
        await until(before_native_join.is_set)
        async with read_fixture(root, read_diagnostics, clock=clock) as active:
            call = active.call("target", current)
            prepared = await active.owner.prepare(call)
            completing = asyncio.create_task(
                active.owner.complete(
                    prepared.handle, ReadAdmission(call, ReadProof.INDEPENDENT)
                )
            )
            try:
                await asyncio.wait_for(executor.join_submitted.wait(), 4)
                assert active.owner.executed.is_set()
                assert assert_reaped(active.owner.gates[-1], active.reaper) == 0
                assert not completing.done()
                assert active.owner.occupied
                if condition == "expired":
                    clock.advance(call.cutoff_ns - clock.monotonic_ns())
                    assert clock.monotonic_ns() == call.cutoff_ns
                elif condition == "lost":
                    authorized = False
                else:
                    completing.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await completing
                    assert active.owner.occupied
            finally:
                may_join.set()

            if condition == "cancelled":
                assert await active.owner.settle(cutoff(clock))
            else:
                with pytest.raises(ScopedReadError) as refused:
                    await completing
                assert refused.value.reason is ReadFailure(condition)
            assert not active.owner.occupied
    finally:
        may_join.set()
        await worker
        executor.shutdown(wait=True)

    outcome = "stopped" if condition == "cancelled" else condition
    assert scoped_read_outcomes(read_diagnostics) == [("WARNING", outcome, True, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["prepare", "complete"])
async def test_scoped_read_checks_cutoff_after_caller_authority_returns(
    tmp_path: Path, phase: str, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("never returned")
    clock = StepClock()
    consumer = asyncio.current_task()
    armed = phase == "prepare"
    expiry_observed = False

    async with read_fixture(root, read_diagnostics, clock=clock) as active:

        def current() -> bool:
            nonlocal expiry_observed
            if armed and asyncio.current_task() is consumer:
                clock.advance(call.cutoff_ns - clock.monotonic_ns())
                assert clock.monotonic_ns() == call.cutoff_ns
                expiry_observed = True
            return True

        call = active.call("target", current)
        if phase == "prepare":
            with pytest.raises(ScopedReadError) as expired:
                await active.owner.prepare(call)
        else:
            prepared = await active.owner.prepare(call)
            armed = True
            with pytest.raises(ScopedReadError) as expired:
                await active.owner.complete(
                    prepared.handle, ReadAdmission(call, ReadProof.INDEPENDENT)
                )

        assert expiry_observed
        assert expired.value.reason is ReadFailure.EXPIRED
        assert await active.owner.settle(cutoff(clock))
        assert_reaped(active.owner.gates[-1], active.reaper)

    assert scoped_read_outcomes(read_diagnostics) == [
        ("WARNING", "expired", phase == "complete", True)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_at_handoff", [False, True])
async def test_scoped_read_records_one_terminal_outcome_at_handoff(
    tmp_path: Path, cancel_at_handoff: bool, read_diagnostics: Capture
) -> None:
    root = checkout_path(tmp_path.resolve())
    (root / "target").write_text("physically settled")
    async with read_fixture(root, read_diagnostics) as active:
        call = active.call("target")
        prepared = await active.owner.prepare(call)
        retained = active.owner.observe_operation()
        assert retained is not None
        assert retained.task is not None
        handed = asyncio.create_task(
            active.owner.complete(
                prepared.handle, ReadAdmission(call, ReadProof.INDEPENDENT)
            )
        )
        settlement: asyncio.Future[tuple[str | MutationTerminal | None, bool]] = (
            asyncio.get_running_loop().create_future()
        )

        def after_cleanup(
            finished: asyncio.Future[str | MutationTerminal | None],
        ) -> None:
            cancellation_recorded = handed.cancel() if cancel_at_handoff else False
            settlement.set_result((finished.result(), cancellation_recorded))

        retained.task.add_done_callback(after_cleanup)
        observed, cancelled = await asyncio.wait_for(settlement, 4)

        assert observed == "physically settled"
        assert cancelled is cancel_at_handoff
        assert not active.owner.occupied
        assert assert_reaped(active.owner.gates[-1], active.reaper) == 0
        if cancel_at_handoff:
            with pytest.raises(asyncio.CancelledError):
                await handed
            assert retained.failure is ReadFailure.STOPPED
        else:
            assert await handed == observed

    expected = ("WARNING", "stopped") if cancel_at_handoff else ("INFO", "settled")
    assert scoped_read_outcomes(read_diagnostics) == [(*expected, True, True)]
