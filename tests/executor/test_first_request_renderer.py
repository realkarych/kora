import asyncio
import math
import os
import signal
import subprocess
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from traceback import walk_tb

import pytest

from kora.executor.first_request_renderer import (
    FirstRequestRenderer,
    RendererChild,
    RenderInvocation,
)
from kora.ir.json import JsonObject, JsonValue
from kora.models.graphs import OpaqueObject

TEMPLATE = "☃ {{ params.z }}"
PIN = b"p" * 32


class Unavailable(ValueError):
    pass


def assert_discarded(error: BaseException) -> None:
    frames = [
        frame.f_locals
        for frame, _ in walk_tb(error.__traceback__)
        if frame.f_globals.get("__name__") == FirstRequestRenderer.__module__
    ]
    assert frames
    for values in frames:
        assert not {"template", "context", "operation"}.intersection(values)
        assert values.get("result") is None


def saved(*, worker: bool = False) -> JsonObject:
    params: JsonObject = {
        "z": "привет",
        "a": [None, False, True, 0, -0.0, 1.0, {"b": '\0\n"\\', "a": ""}],
    }
    return {"inputs": {}, "params": OpaqueObject(params) if worker else params}


def cutoff() -> float:
    return asyncio.get_running_loop().time() + 10


class NativeExchange:
    def __init__(self, mode: str = "ordinary", *, hold: bool = False) -> None:
        self.mode = mode
        self.renderer = FirstRequestRenderer(PIN, admit=self.admit, refused=Unavailable)
        self.jobs: list[RenderInvocation] = []
        self.children: list[subprocess.Popen[bytes]] = []
        self.observed: list[int] = []
        self.retired = asyncio.Event()
        self.stalled = asyncio.Event()
        self.observing = asyncio.Event()
        self.finish_observation = asyncio.Event()
        self.exited = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = asyncio.Event()
        self.cancel_on_exit: asyncio.Task[str] | None = None
        if not hold:
            self.release.set()

    async def observe(self, pid: int) -> bytes:
        assert pid == self.children[-1].pid
        self.observed.append(pid)
        if self.mode == f"observing-{len(self.observed)}":
            self.stalled.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.observing.set()
                await self.finish_observation.wait()
        if self.mode == f"drift-{len(self.observed)}":
            return b"d" * 32
        return PIN

    @asynccontextmanager
    async def admit(self, job: RenderInvocation) -> AsyncGenerator[RendererChild]:
        self.jobs.append(job)
        if self.mode == "missing":
            raise ValueError("private source")
        if self.mode == "acquiring":
            self.stalled.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.retired.set()
                await self.release.wait()
                self.closed.set()
        read, write = os.pipe()
        loop = asyncio.get_running_loop()

        def stalled() -> None:
            loop.remove_reader(read)
            if os.read(read, 1) == b"!":
                self.stalled.set()
            else:
                self.exited.set()

        try:
            loop.add_reader(read, stalled)
            with subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    "-B",
                    str(Path(__file__).with_name("first_renderer_peer.py")),
                    self.mode,
                    job.nonce.hex(),
                    str(write),
                ],
                pass_fds=(write,),
                bufsize=0,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as child:
                os.close(write)
                write = -1
                self.children.append(child)
                try:
                    yield RendererChild(child, self.observe)
                    assert child.stdin is not None
                    assert child.stdin.closed
                    assert child.stdout is not None
                    assert child.stdout.closed
                    assert child.returncode is not None
                    with pytest.raises(ChildProcessError):
                        os.waitpid(child.pid, os.WNOHANG)
                    self.retired.set()
                    await self.release.wait()
                    if self.mode == "failed-release":
                        raise ValueError("private final check")
                finally:
                    if child.poll() is None:
                        child.kill()
        finally:
            loop.remove_reader(read)
            if write != -1:
                os.close(write)
            os.close(read)
        self.closed.set()
        if self.cancel_on_exit is not None:
            loop.call_soon(self.cancel_on_exit.cancel)


@pytest.mark.asyncio
async def test_independent_worker_and_api_exchanges_wait_for_closure() -> None:
    worker, api = NativeExchange(hold=True), NativeExchange()
    deadline = cutoff()

    async with asyncio.timeout_at(deadline):
        proposal = asyncio.create_task(
            worker.renderer.render(TEMPLATE, saved(worker=True), deadline=deadline)
        )
        await worker.retired.wait()
        pending = not proposal.done()
        worker.release.set()
        actual = await proposal
        expected = await api.renderer.render(TEMPLATE, saved(), deadline=deadline)

    assert pending
    assert actual == expected == "private output ❄"
    assert worker.jobs[0].nonce != api.jobs[0].nonce
    for owner in (worker, api):
        assert owner.renderer.behavior_sha256 == PIN.hex()
        assert owner.jobs[0].deadline == deadline
        assert owner.observed == [owner.children[0].pid] * 2
        assert owner.children[0].returncode == 0
        assert owner.closed.is_set()


def nested(depth: int, count: int) -> JsonObject:
    value: JsonValue = [0 for _ in range(count)]
    for _ in range(depth - 3):
        value = [value]
    return {"inputs": {}, "params": {"a": value}}


def full_context(extra: int) -> JsonObject:
    length = 262144 - len(b'{"inputs":{},"params":{"a":""}}') + extra
    return {"inputs": {}, "params": {"a": "a" * length}}


@pytest.mark.asyncio
async def test_renderer_accepts_exact_byte_and_structure_limits() -> None:
    maximum, structure = NativeExchange("maximum"), NativeExchange("structure")

    full = await maximum.renderer.render(
        "😀" * 16384, full_context(0), deadline=cutoff()
    )
    empty = await structure.renderer.render("", nested(32, 8160), deadline=cutoff())

    assert full == "a" * 262144
    assert empty == ""
    assert maximum.closed.is_set()
    assert structure.closed.is_set()


@pytest.mark.asyncio
async def test_renderer_refuses_invalid_input_before_admission() -> None:
    owner = NativeExchange()
    inputs: tuple[tuple[str, JsonObject], ...] = (
        ("😀" * 16384 + "a", saved()),
        ("\ud800", saved()),
        ("", full_context(1)),
        ("", nested(33, 1)),
        ("", nested(32, 8161)),
        ("", {"inputs": {}, "params": {"bad": math.inf}}),
        ("", {"inputs": {}, "params": {"bad": "\udc00"}}),
        ("", {"inputs": {}, "params": {}, "extra": False}),
        ("", {"inputs": {"a": 1}, "params": {}}),
        ("", {"inputs": {}, "params": []}),
    )

    for template, context in inputs:
        with pytest.raises(Unavailable) as failure:
            await owner.renderer.render(template, context, deadline=cutoff())
        assert failure.value.__context__ is None
    for deadline in (math.inf, math.nan, asyncio.get_running_loop().time()):
        with pytest.raises(Unavailable) as refusal:
            await owner.renderer.render(TEMPLATE, saved(), deadline=deadline)
        assert_discarded(refusal.value)
    with pytest.raises(Unavailable):
        FirstRequestRenderer(b"x", admit=owner.admit, refused=Unavailable)

    assert not owner.jobs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "missing",
        "no-start",
        "early",
        "drift-1",
        "no-result",
        "premature",
        "drift-2",
        "short",
        "oversize",
        "change-0",
        "change-1",
        "change-2",
        "change-3",
        "change-35",
        "change-67",
        "change-71",
        "change-103",
        "change-119",
        "unicode",
        "truncated",
        "trailing",
        "nonzero",
        "failed-release",
    ],
)
async def test_renderer_rejects_unconfirmed_result_without_content(mode: str) -> None:
    owner = NativeExchange(mode)
    deadline = cutoff()

    with pytest.raises(Unavailable) as failure:
        await owner.renderer.render(TEMPLATE, saved(), deadline=deadline)

    assert failure.value.args == ()
    assert failure.value.__context__ is None
    assert failure.value.__cause__ is None
    assert asyncio.get_running_loop().time() < deadline
    if mode == "missing":
        assert not owner.children
        return
    assert owner.retired.is_set()
    child = owner.children[0]
    if mode == "failed-release":
        assert child.returncode == 0
        with pytest.raises(Unavailable):
            await owner.renderer.render(TEMPLATE, saved(), deadline=cutoff())
        assert len(owner.children) == 1
    elif mode == "nonzero":
        assert child.returncode == 70
    elif mode == "drift-1":
        assert owner.observed == [child.pid]
    elif mode == "drift-2":
        assert owner.observed == [child.pid, child.pid]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["input", "output", "eof", "exit", "acquiring"])
async def test_stop_keeps_slot_until_reap_and_release(stage: str) -> None:
    owner = NativeExchange(
        "acquiring" if stage == "acquiring" else f"blocked-{stage}", hold=True
    )
    deadline = cutoff()
    template = "a" * 65536 if stage == "input" else TEMPLATE
    context = full_context(0) if stage == "input" else saved()

    async with asyncio.timeout_at(deadline):
        task = asyncio.create_task(
            owner.renderer.render(template, context, deadline=deadline)
        )
        await owner.stalled.wait()
        with pytest.raises(Unavailable) as busy:
            await owner.renderer.render(TEMPLATE, saved(), deadline=deadline)
        assert_discarded(busy.value)
        task.cancel()
        await owner.retired.wait()
        task.cancel()
        with pytest.raises(Unavailable):
            await owner.renderer.render(TEMPLATE, saved(), deadline=deadline)
        pending = not task.done()
        owner.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert pending
    assert owner.closed.is_set()
    assert len(owner.jobs) == 1
    if stage == "acquiring":
        assert not owner.children
    else:
        assert owner.children[0].returncode == -signal.SIGKILL
    assert owner.jobs[0].settlement_deadline is not None


@pytest.mark.asyncio
async def test_expired_operation_discards_late_result_and_retains_owner() -> None:
    owner = NativeExchange(hold=True)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2
    expired = asyncio.Event()

    async with asyncio.timeout_at(cutoff()):
        task = asyncio.create_task(
            owner.renderer.render(TEMPLATE, saved(), deadline=deadline)
        )
        await owner.retired.wait()
        loop.call_at(deadline, expired.set)
        await expired.wait()
        pending = not task.done()
        with pytest.raises(Unavailable):
            await owner.renderer.render(TEMPLATE, saved(), deadline=cutoff())
        owner.release.set()
        with pytest.raises(Unavailable):
            await task

    assert pending
    assert owner.closed.is_set()
    assert owner.children[0].returncode == 0
    assert len(owner.jobs) == 1


@pytest.mark.asyncio
async def test_live_deadline_stops_the_original_child_before_releasing_capacity() -> (
    None
):
    owner = NativeExchange("blocked-eof")
    deadline = asyncio.get_running_loop().time() + 2

    async with asyncio.timeout_at(cutoff()):
        with pytest.raises(Unavailable):
            await owner.renderer.render(TEMPLATE, saved(), deadline=deadline)

    assert owner.stalled.is_set()
    assert owner.children[0].returncode == -signal.SIGKILL
    assert owner.retired.is_set()
    assert owner.closed.is_set()
    assert owner.jobs[0].settlement_deadline == deadline + 2


@pytest.mark.asyncio
async def test_cancellation_at_owner_exit_discards_completed_result() -> None:
    owner = NativeExchange()
    task = asyncio.create_task(
        owner.renderer.render(TEMPLATE, saved(), deadline=cutoff())
    )
    owner.cancel_on_exit = task

    with pytest.raises(asyncio.CancelledError) as failure:
        await task

    assert owner.closed.is_set()
    assert owner.children[0].returncode == 0
    assert_discarded(failure.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", [1, 2])
async def test_live_observation_cannot_delay_kill_or_allow_pid_reuse(
    stage: int,
) -> None:
    owner = NativeExchange(f"observing-{stage}")
    deadline = cutoff()
    task = asyncio.create_task(
        owner.renderer.render(TEMPLATE, saved(), deadline=deadline)
    )

    try:
        async with asyncio.timeout_at(deadline):
            await owner.stalled.wait()
            task.cancel()
            await owner.observing.wait()
            limit = owner.jobs[0].settlement_deadline
            assert limit is not None
            async with asyncio.timeout_at(limit):
                await owner.exited.wait()
            pending = not task.done()
            retained = owner.children[0].returncode is None
            with pytest.raises(Unavailable):
                await owner.renderer.render(TEMPLATE, saved(), deadline=deadline)
    finally:
        owner.finish_observation.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert pending
    assert retained
    assert owner.children[0].returncode == -signal.SIGKILL
    assert owner.retired.is_set()
    assert owner.closed.is_set()
