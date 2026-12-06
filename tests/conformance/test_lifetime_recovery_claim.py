import asyncio
import fcntl
import os
import signal
import socket
import subprocess
import sys
from contextlib import AsyncExitStack, ExitStack
from hashlib import sha256
from pathlib import Path

import pytest

from kora.conformance.io_helper import (
    ChildReaper,
    InstalledIOHelperLauncher,
    IOHelper,
    StagedRecoveryRefused,
)
from kora.conformance.journal import STAGED_MAGIC, JournalSnapshot, StagedRecoveryHeader
from kora.conformance.lifetime import LifetimeError, ParentLifetime
from kora.protocols.identity import ProcessIdentity
from kora.protocols.lifetime import (
    CleanupOutcome,
    CleanupReference,
    ProcessRegistration,
)
from kora.protocols.time import Clock, SystemClock
from kora.runner.channels import BoundedChannel
from kora.runner.filesystem import DirectoryAnchor
from kora.runner.processes import ExitAnchor, RecoveredProcess
from tests.conformance.lifetime_helpers import (
    CleanupDeadline,
    RetainedHelperGroup,
    signal_recovered,
    stop_child,
    unwind_owned,
)
from tests.conformance.lifetime_support import (
    ControlledLifetimeClock,
    close_recovered_test_owner,
    dispose_test_owner,
    entered_fifo,
    journal_file,
    limits,
    retained_invocation,
    retained_live_invocation,
    stall_barrier,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["publisher", "claim"])
async def test_recovery_claim_excludes_unpublished_and_crashed_parent_writers(
    tmp_path: Path, scenario: str
) -> None:
    clock = SystemClock()
    invocation_id = "fresh"
    cleanup = CleanupDeadline(clock, 5_000_000_000)
    owned = AsyncExitStack()
    independent: RecoveredProcess | None = None

    try:
        if scenario == "claim":
            acquired = await owned.enter_async_context(
                retained_live_invocation(tmp_path, "live", clock=clock, cleanup=cleanup)
            )
            invocation_id = acquired.reference.invocation_id
            saved = JournalSnapshot.model_validate_json(
                (next(tmp_path.rglob(invocation_id)) / "journal").read_bytes()
            )
            registration = saved.entries[-1].registration
            assert isinstance(registration, ProcessRegistration)
            independent = acquired.processes[0]
        barrier = DirectoryAnchor.open_path(tmp_path)
        owned.callback(barrier.close)
        os.mkfifo("stall", 0o600, dir_fd=barrier.descriptor)
        reading, writing = os.pipe()
        owned.callback(os.close, reading)
        inherited = owned.enter_context(ExitStack())
        inherited.callback(os.close, writing)
        first, second = socket.socketpair()
        channel = BoundedChannel(first, clock)
        owned.callback(channel.close)
        inherited.callback(second.close)
        group = RetainedHelperGroup(clock)
        owned.push_async_callback(group.close, cleanup)
        parent = subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(Path(__file__).with_name("lifetime_helpers.py")),
                str(tmp_path),
                invocation_id,
                str(second.fileno()),
                str(writing),
                str(barrier.descriptor),
                "discard",
                scenario,
                str(group.process_group_id),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            pass_fds=(second.fileno(), writing, barrier.descriptor),
        )
        anchor = ExitAnchor(parent.pid)
        owned.push_async_callback(stop_child, parent, anchor, cleanup, clock)
        if independent is not None:
            owned.callback(signal_recovered, independent, cleanup)
        inherited.close()
        deadline = clock.monotonic_ns() + 15_000_000_000
        assert await channel.read_frame(deadline) == b"discard"
        reference = CleanupReference(
            invocation_id=(await channel.read_frame(deadline)).decode("ascii")
        )
        identity = ProcessIdentity.model_validate_json(
            await channel.read_frame(deadline)
        )
        helper_anchor = ExitAnchor(identity.pid, direct_child=False)
        owned.callback(helper_anchor.close)
        writer = await entered_fifo(barrier.descriptor, reading, deadline, clock)
        owned.callback(writer.close)
        path = next(tmp_path.rglob(reference.invocation_id)) / "journal"
        retained = path.read_bytes()
        snapshot = JournalSnapshot.model_validate_json(retained)
        assert snapshot.owner.pid == parent.pid
        if scenario == "publisher":
            assert identity not in snapshot.helpers
            assert snapshot.pending_effects
        recovery_clock = ControlledLifetimeClock()

        for stage in ("live_parent", "dead_parent"):
            if stage == "dead_parent":
                parent.send_signal(signal.SIGKILL)
                await anchor.wait(deadline, clock)
                parent.wait(timeout=0)
                assert not helper_anchor.exited
            competing = ParentLifetime(
                limits=limits(),
                recovery=reference,
                launcher=InstalledIOHelperLauncher(
                    home=tmp_path, state_home=tmp_path / "state"
                ),
            )
            with pytest.raises(LifetimeError):
                await competing.ready()
            refused = await competing.close(None)
            assert refused.state is CleanupOutcome.UNKNOWN
            assert path.read_bytes() == retained
        writer.close()
        await helper_anchor.wait(deadline, clock)
        published = JournalSnapshot.model_validate_json(path.read_bytes())
        recovered = ParentLifetime(
            clock=recovery_clock,
            limits=limits(),
            recovery=reference,
            launcher=InstalledIOHelperLauncher(
                home=tmp_path, state_home=tmp_path / "state"
            ),
        )
        owned.push_async_callback(
            dispose_test_owner, recovered, recovery_clock, cleanup
        )
        await recovered.ready()
        report = await close_recovered_test_owner(
            recovered, recovery_clock, () if independent is None else (independent,)
        )

        assert published.generation == snapshot.generation
        assert published.owner == snapshot.owner
        if scenario == "publisher":
            assert published.revision > snapshot.revision
            assert published.helpers == (identity,)
            assert not published.pending_effects
        else:
            assert published == snapshot
        assert report.state is CleanupOutcome.CLOSED
        assert recovered.generation == (2 if scenario == "publisher" else 3)
        assert recovered.inventory().helpers.claim_descriptors == 0
        assert not path.parent.exists()
    finally:
        await unwind_owned(owned)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "staged", [False, True], ids=["late-refusal", "staged-timeout"]
)
async def test_refused_recovery_holds_claim_until_its_helper_exits(
    tmp_path: Path, staged: bool
) -> None:
    reference = retained_invocation(tmp_path, "tree")
    path = journal_file(tmp_path, reference.invocation_id)
    if staged:
        header = StagedRecoveryHeader(
            invocation=bytes.fromhex(reference.invocation_id),
            generation=1,
            revision=1,
            directory=b"d" * 32,
            claim=b"c" * 32,
            scope=b"s" * 32,
            pending=True,
            owners=tuple((pid, b"x" * 32) for pid in range(1, 7)),
        ).encode()
        saved = (
            STAGED_MAGIC
            + len(header).to_bytes(2, "big")
            + sha256(header).digest()
            + header
        )
    else:
        snapshot = JournalSnapshot.model_validate_json(path.read_bytes())
        saved = (
            JournalSnapshot.model_validate(
                {**snapshot.model_dump(), "revision": 2**64 - 1}
            )
            .model_dump_json()
            .encode()
        )
    path.write_bytes(saved)

    actual = SystemClock()
    clock = ControlledLifetimeClock()
    owner_limits = limits()
    deadline = actual.monotonic_ns() + 10_000_000_000
    with ExitStack() as owned:
        barrier = stall_barrier(owned, tmp_path)
        launcher = barrier.launcher(phase="after")
        owner = ParentLifetime(
            limits=owner_limits, recovery=reference, launcher=launcher, clock=clock
        )
        ready = asyncio.create_task(owner.ready())
        try:
            writer = owned.enter_context(await barrier.entered(deadline, actual))
            (helper,) = owner.mutations.helpers
            claim = os.open(path.parent / "claim", os.O_RDWR | os.O_NOFOLLOW)
            owned.callback(os.close, claim)
            with pytest.raises(BlockingIOError):
                fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert not helper.anchor.exited

            error: type[Exception] = LifetimeError
            if staged:
                error = StagedRecoveryRefused
                clock.advance(int(owner_limits.acquisition_seconds * 1_000_000_000) + 1)
                await asyncio.wait_for(owner.closure_started.wait(), 5)
                clock.advance(int(owner_limits.cooperative_seconds * 1_000_000_000) + 1)
            else:
                writer.close()
            with pytest.raises(error):
                await asyncio.wait_for(asyncio.shield(ready), 5)

            assert helper.closed
            fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert path.read_bytes() == saved
        finally:
            await dispose_test_owner(owner, clock)
            await asyncio.gather(ready, return_exceptions=True)


class StreamedRecoveryProbe(IOHelper):
    def __init__(
        self,
        process: subprocess.Popen[bytes],
        endpoint: socket.socket,
        clock: Clock,
        reaper: ChildReaper | None,
    ) -> None:
        super().__init__(process, endpoint, clock, reaper, recovery_path=(b"/", b""))


@pytest.mark.asyncio
async def test_lost_recovery_result_after_ack_remains_unknown(tmp_path: Path) -> None:
    reference = retained_invocation(tmp_path, "tree")
    with ExitStack() as owned:
        launcher = stall_barrier(owned, tmp_path).launcher(
            phase="lose_recovery_result", helper_type=StreamedRecoveryProbe
        )
        owner = ParentLifetime(limits=limits(), recovery=reference, launcher=launcher)

        with pytest.raises(LifetimeError):
            await owner.ready()
        report = await owner.close(None)

        assert report.state is CleanupOutcome.UNKNOWN
        assert report.cleanup_reference == reference
