import asyncio
import json
import os
import re
import signal
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from kora.plugins.runtime.local.pi_read_stage import PI_TEXT_ATTEMPTS
from kora.protocols.lifetime import ProcessRegistration, new_operation_id
from kora.runner.identity import NativeIdentityReader
from tests.plugins.runtime.local.pi_fixture_observation import FixtureObservation
from tests.plugins.runtime.local.test_pi_installed_sequence import (
    HandoffDeadline,
    SecondSession,
    eof_state,
    exit_state,
    remaining_ms,
)

CHILD = """
import os
import signal
import sys

os.write(1, b'private-standard-output')
os.write(2, b'private-standard-error')
os.write(int(sys.argv[1]), b'r')
signal.pause()
"""

Communication = asyncio.Task[tuple[bytes, bytes]]


@asynccontextmanager
async def pending_command() -> AsyncGenerator[
    tuple[asyncio.subprocess.Process, Communication]
]:
    reader, writer = socket.socketpair()
    with reader, writer:
        reader.setblocking(False)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-c",
            CHILD,
            str(writer.fileno()),
            pass_fds=(writer.fileno(),),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        finished = asyncio.create_task(process.communicate())
        try:
            writer.close()
            async with asyncio.timeout(10):
                assert await asyncio.get_running_loop().sock_recv(reader, 1) == b"r"
            yield process, finished
        finally:
            if process.returncode is None:
                process.terminate()
            await asyncio.wait_for(asyncio.shield(finished), 10)
            assert process.returncode == -signal.SIGTERM
            assert finished.done()
            assert not finished.cancelled()


@pytest.mark.asyncio
@pytest.mark.parametrize(("mark", "suffix"), [(None, ""), (b"A", " fx=AC"), (b"?", "")])
async def test_handoff_timeout_preserves_first_readings_before_termination(
    mark: bytes | None, suffix: str
) -> None:
    cancellations: list[asyncio.CancelledError] = []
    timeouts: list[TimeoutError] = []
    async with pending_command() as (process, finished):

        async def run() -> None:
            with (
                TemporaryDirectory(dir="/tmp") as directory,
                FixtureObservation(Path(directory) / "feedback", "success") as fixture,
                HandoffDeadline(
                    "success", fixture=fixture if mark else None
                ) as observation,
            ):
                try:
                    async with asyncio.timeout(0) as timer:
                        fixture.cutoff = timer.when()
                        if mark is not None:
                            assert fixture.cutoff is not None
                            fixture.record(mark, fixture.cutoff - 2)
                            fixture.record(b"C", fixture.cutoff - 1)
                        observation.waiting(timer)
                        observation.waiting(timer)
                        observation.complete(timer)
                        try:
                            with observation.join(timer, process, finished):
                                await asyncio.shield(finished)
                        except asyncio.CancelledError as cancelled:
                            cancellations.append(cancelled)
                            raise
                        finally:
                            if mark is not None:
                                assert fixture.receiver is None
                            process.terminate()
                            await asyncio.wait_for(asyncio.shield(finished), 10)
                except TimeoutError as error:
                    timeouts.append(error)
                    raise

        with pytest.raises(TimeoutError) as escaped:
            await run()

    assert eof_state(process.stdout) == "1"
    assert eof_state(process.stderr) == "1"
    assert timeouts == [escaped.value]
    assert cancellations == [escaped.value.__cause__]
    (note,) = escaped.value.__notes__
    assert len(note.encode("ascii")) <= 96
    assert re.fullmatch(
        r"pi55ms wait=-?\d{1,6} done=-?\d{1,6} join=-?\d{1,6} "
        r"exit=unseen task=pending out=0 err=0" + re.escape(suffix),
        note,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("model_first", [False, True])
async def test_handoff_progress_keeps_independent_first_observations(
    model_first: bool,
) -> None:
    async with pending_command() as (process, finished):
        observation = HandoffDeadline("success")

        async def run() -> None:
            with observation:
                async with asyncio.timeout(55) as timer:
                    if model_first:
                        observation.model_request(timer, 0)
                    observation.first_fixture(timer)
                    if not model_first:
                        observation.model_request(timer, 0)
                    first = observation.first_model_ms
                    assert first is not None
                    observation.model_request(asyncio.Timeout(None), 1)
                    assert observation.first_model_ms == first
                    observation.waiting(timer)
                    observation.complete(timer)
                    timer.reschedule(asyncio.get_running_loop().time())
                    with observation.join(timer, process, finished):
                        await asyncio.shield(finished)

        with pytest.raises(TimeoutError) as escaped:
            await run()

        (note,) = escaped.value.__notes__
        assert observation.first_fixture_ms is not None
        assert observation.first_model_ms is not None
        assert note.endswith(
            f" f={observation.first_fixture_ms // 100}"
            f" m={observation.first_model_ms // 100}"
        )
        assert len(note.encode("ascii")) <= 96


def test_handoff_progress_preserves_existing_note_and_marks() -> None:
    original = (
        "pi55ms wait=15733 done=1524 join=1509 "
        "exit=unseen task=pending out=0 err=0 fx=AC"
    )
    for fixture, model in ((31_299, 19_699), (19_699, 31_299)):
        observation = HandoffDeadline(
            "success", first_fixture_ms=fixture, first_model_ms=model
        )
        suffix = f" f={fixture // 100} m={model // 100}"
        assert observation.with_progress(original) == original + suffix
        exact = original.rjust(96 - len(suffix))
        assert observation.with_progress(exact) == exact + suffix
        full = " " + exact
        assert observation.with_progress(full) == full
    for invalid in (None, -1, 55_001, 10**5000):
        assert (
            HandoffDeadline(
                "success", first_fixture_ms=invalid, first_model_ms=0
            ).with_progress(original)
            == original
        )
        assert (
            HandoffDeadline(
                "success", first_fixture_ms=0, first_model_ms=invalid
            ).with_progress(original)
            == original
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "other_mode",
        "earlier",
        "nested",
        "cleanup",
        "missing",
        "oversize",
        "format_error",
    ],
)
async def test_handoff_does_not_label_another_timeout(case: str) -> None:
    mode = "stop" if case == "other_mode" else "success"
    other = TimeoutError("different timeout")
    wait_ms = {"oversize": 10**96, "format_error": 10**5000}.get(case)
    async with pending_command() as (process, finished):

        async def run() -> None:
            with HandoffDeadline(
                mode, wait_ms=wait_ms, saw_wait=wait_ms is not None
            ) as observation:
                async with asyncio.timeout(0) as timer:
                    if case == "missing":
                        observation.waiting(asyncio.Timeout(None))
                    observation.waiting(timer)
                    observation.complete(timer)
                    if case == "earlier":
                        await asyncio.shield(finished)
                    try:
                        with observation.join(timer, process, finished):
                            if case == "nested":
                                raise other
                            await asyncio.shield(finished)
                    finally:
                        if case == "cleanup":
                            raise other

        with pytest.raises(TimeoutError) as escaped:
            await run()

    if case in ("nested", "cleanup"):
        assert escaped.value is other
    else:
        assert isinstance(escaped.value.__cause__, asyncio.CancelledError)
    assert not hasattr(escaped.value, "__notes__")


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [False, True])
async def test_handoff_external_cancellation_is_never_a_timeout(repeat: bool) -> None:
    async with pending_command() as (process, finished):
        joining = asyncio.Event()

        async def run() -> None:
            with HandoffDeadline("success") as observation:
                async with asyncio.timeout(0 if repeat else 10) as timer:
                    observation.waiting(timer)
                    observation.complete(timer)
                    with observation.join(timer, process, finished):
                        joining.set()
                        await asyncio.shield(finished)

        task = asyncio.create_task(run())
        try:
            async with asyncio.timeout(10):
                await joining.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError) as escaped:
                    await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert not hasattr(escaped.value, "__notes__")
        assert not finished.done()


@pytest.mark.asyncio
async def test_handoff_success_uses_no_note_and_bounded_observations() -> None:
    async with pending_command() as (process, finished):
        with HandoffDeadline("success") as observation:
            async with asyncio.timeout(10) as timer:
                observation.waiting(asyncio.Timeout(-1e20))
                observation.waiting(timer)
                observation.complete(asyncio.Timeout(1e20))
                process.terminate()
                with observation.join(timer, process, finished):
                    await asyncio.shield(finished)

    assert observation.pending is None
    assert observation.wait_ms == -999999
    assert observation.done_ms == 999999
    assert remaining_ms(asyncio.Timeout(float("inf"))) is None
    assert eof_state(None) == "?"
    assert [exit_state(code) for code in (None, 0, 7, process.returncode)] == [
        "unseen",
        "zero",
        "nonzero",
        "signal",
    ]


def registration(pid: int) -> ProcessRegistration:
    current = NativeIdentityReader().read(pid).process
    assert current is not None
    return ProcessRegistration(
        process=current.identity,
        acquisition_operation_id=new_operation_id(),
        process_group_id=current.process_group_id,
        session_id=current.session_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order", ["fixture-first", "confirmation-first", "completion-first", "mismatch"]
)
async def test_second_fixture_waits_for_both_independent_signals(
    tmp_path: Path, order: str
) -> None:
    async with pending_command() as (process, _):
        previous = registration(process.pid)
    current = registration(os.getpid())
    session = SecondSession(os.getpid(), tmp_path, previous.process, previous)
    fixture, peer = socket.socketpair()
    runner, reply = socket.socketpair()
    controller, receiver = socket.socketpair()
    with (
        fixture,
        peer,
        runner,
        reply,
        controller,
        receiver,
        HandoffDeadline("success") as deadline,
    ):
        for channel in (fixture, peer, runner, reply, controller, receiver):
            channel.setblocking(False)
        start = json.dumps(
            {
                "fixture": os.getpid(),
                "root": str(tmp_path),
                "runner": os.getpid(),
                "attempt": PI_TEXT_ATTEMPTS[1],
            }
        ).encode()
        confirmed = json.dumps(
            {
                "confirmed": PI_TEXT_ATTEMPTS[0 if order == "mismatch" else 1],
                "sdk": current.model_dump(mode="json"),
            }
        ).encode()
        events = [(fixture, start), (runner, b"complete\n"), (controller, confirmed)]
        if order == "confirmation-first":
            events[1], events[2] = events[2], events[1]
        elif order == "completion-first":
            events = events[1:] + events[:1]
        async with asyncio.timeout(5) as timer:
            for endpoint, payload in events:
                with pytest.raises(BlockingIOError):
                    peer.recv(1)
                if order == "mismatch" and endpoint is controller:
                    with pytest.raises(AssertionError):
                        await session.receive(endpoint, payload, timer, deadline)
                    with pytest.raises(BlockingIOError):
                        peer.recv(1)
                    return
                await session.receive(endpoint, payload, timer, deadline)
                if endpoint is runner:
                    assert reply.recv(1) == b"a"
            assert peer.recv(1) == b"a"
            assert session.sdk == current
            assert deadline.done_ms is not None
