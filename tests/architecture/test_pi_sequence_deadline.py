import asyncio
import re
import signal
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from tests.plugins.runtime.local.pi_fixture_observation import FixtureObservation
from tests.plugins.runtime.local.test_pi_installed_sequence import (
    HandoffDeadline,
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
