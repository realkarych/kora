import asyncio
import errno
import math
import os
import signal
import subprocess
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from traceback import walk_tb
from types import CoroutineType
from typing import cast
from weakref import ref

import pytest
from anyio import CancelScope

from kora.executor.first_request_renderer import (
    FirstRequestRenderer,
    RendererChild,
    RenderInvocation,
)
from kora.executor.standalone_renderer import (
    RendererSelection,
    RenderRecipient,
    StandaloneRenderer,
)
from kora.ir.json import JsonObject, canonical_string
from tests.executor.test_first_request_renderer import (
    PIN,
    TEMPLATE,
    NativeExchange,
    Unavailable,
    cutoff,
    full_context,
    saved,
)
from tests.support.call_observation import ObservedCalls, observing_calls

ONE = 6_291_456
BOTH = 10_485_760
OUTPUT = "private output ❄"


class ApiRefused(Unavailable):
    pass


def selection(peer: NativeExchange) -> RendererSelection:
    return RendererSelection(b"exchange fixture", PIN, peer.admit, Unavailable)


def shared(
    worker: NativeExchange, api: NativeExchange, capacity: int
) -> StandaloneRenderer:
    return StandaloneRenderer(
        worker=selection(worker),
        api=replace(selection(api), refused=ApiRefused),
        reserved_copy_bytes=capacity,
    )


async def render(recipient: RenderRecipient) -> str:
    with recipient.receive():
        return await recipient.render(TEMPLATE, saved(), deadline=cutoff())


async def refused_before_frame(recipient: RenderRecipient) -> None:
    calls = ObservedCalls()

    with (
        observing_calls(calls, FirstRequestRenderer.render.__code__),
        pytest.raises(Unavailable) as error,
    ):
        await render(recipient)

    assert error.value.args == ()
    assert error.value.__context__ is None
    assert not calls.functions


def check_reap(peer: NativeExchange) -> None:
    child = peer.children[-1]
    assert peer.closed.is_set()
    assert child.stdin is not None
    assert child.stdin.closed
    assert child.stdout is not None
    assert child.stdout.closed
    assert child.returncode is not None
    with pytest.raises(ChildProcessError):
        os.waitpid(child.pid, os.WNOHANG)


def adapter_operation() -> asyncio.Task[str | None]:
    (operation,) = (
        cast("asyncio.Task[str | None]", task)
        for task in asyncio.all_tasks()
        if isinstance(coroutine := task.get_coro(), CoroutineType)
        and coroutine.cr_code.co_name == "_operation"
        and coroutine.cr_code.co_filename.endswith("/first_request_renderer.py")
    )
    return operation


@pytest.mark.asyncio
async def test_independent_selection_and_one_shot_task_scope() -> None:
    peer = NativeExchange()
    selected = selection(peer)
    mismatches = (
        replace(selected, descriptor=b"other"),
        replace(selected, behavior=b"b" * 32),
    )
    owner = shared(peer, NativeExchange(), ONE)
    recipient = owner.worker()
    deadline = cutoff()

    for other in mismatches:
        with pytest.raises(ValueError, match="selections disagree"):
            StandaloneRenderer(worker=selected, api=other, reserved_copy_bytes=ONE)
    assert recipient.behavior_sha256 == owner.api().behavior_sha256 == PIN.hex()
    with pytest.raises(Unavailable):
        await recipient.render(TEMPLATE, saved(), deadline=deadline)
    with recipient.receive():
        with pytest.raises(Unavailable):
            await asyncio.create_task(
                recipient.render(TEMPLATE, saved(), deadline=deadline)
            )
        assert not peer.jobs
        prompt = await recipient.render(TEMPLATE, saved(), deadline=deadline)
        with pytest.raises(Unavailable):
            await recipient.render(TEMPLATE, saved(), deadline=deadline)
    await refused_before_frame(recipient)

    assert len(peer.jobs) == 1
    assert peer.jobs[0].deadline == deadline
    assert prompt == OUTPUT
    check_reap(peer)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_role", ["worker", "api"])
async def test_no_frame_until_original_reap_and_owner_exit(first_role: str) -> None:
    worker = NativeExchange(hold=first_role == "worker")
    api = NativeExchange(hold=first_role == "api")
    owner = shared(worker, api, BOTH)
    first, second = (
        (owner.worker, owner.api)
        if first_role == "worker"
        else (owner.api, owner.worker)
    )
    pending, other = (worker, api) if first_role == "worker" else (api, worker)

    async with asyncio.timeout_at(cutoff()):
        task = asyncio.create_task(render(first()))
        try:
            await pending.retired.wait()
            assert pending.children[0].returncode == 0
            assert not task.done()
            await refused_before_frame(second())
            assert not other.jobs
        finally:
            pending.release.set()
        result = await task
        compared = await render(second())

    assert result == compared == OUTPUT
    assert worker.jobs[0].nonce != api.jobs[0].nonce
    for peer in (worker, api):
        assert peer.observed == [peer.children[0].pid] * 2
        check_reap(peer)


@pytest.mark.asyncio
async def test_retained_source_and_exact_simultaneous_copy_limit() -> None:
    worker, api = NativeExchange(), NativeExchange()
    owner = shared(worker, api, BOTH)
    proposal, verification = owner.worker(), owner.api()

    async def upload() -> None:
        with proposal.receive():
            source: JsonObject = {
                "prompt": await proposal.render(
                    TEMPLATE, saved(worker=True), deadline=cutoff()
                )
            }
            check_reap(worker)
            with verification.receive():
                expected = await verification.render(
                    TEMPLATE, saved(), deadline=cutoff()
                )
                assert source["prompt"] == expected
                assert canonical_string(expected) == f'"{OUTPUT}"'.encode()
                await refused_before_frame(owner.worker())
            source.clear()

    await asyncio.create_task(upload())
    await owner.shutdown()

    assert worker.jobs[0].nonce != api.jobs[0].nonce
    check_reap(api)


@pytest.mark.asyncio
async def test_short_reserve_and_normal_release_without_collection() -> None:
    worker, api = NativeExchange(), NativeExchange()
    short = shared(worker, api, ONE - 1)
    owner = shared(worker, api, BOTH - 1)
    calls = ObservedCalls()

    await refused_before_frame(short.worker())
    assert not worker.jobs
    with owner.worker().receive() as recipient:
        prompt = await recipient.render(TEMPLATE, saved(worker=True), deadline=cutoff())
        source = canonical_string(prompt)
        del prompt
        await refused_before_frame(owner.api())
        assert not api.jobs
        assert source == f'"{OUTPUT}"'.encode()
        del source
    with observing_calls(calls, FirstRequestRenderer.render.__code__):
        result = await render(owner.api())

    assert sum(code.co_qualname == "_Request.__init__" for code in calls.functions) == 1
    assert result == OUTPUT
    assert len(worker.jobs) == len(api.jobs) == 1


@pytest.mark.asyncio
async def test_escaped_maximum_text_holds_charge_until_last_reference() -> None:
    worker, api = NativeExchange("maximum"), NativeExchange()
    owner = shared(worker, api, ONE)

    with owner.worker().receive() as recipient:
        text = await recipient.render("😀" * 16384, full_context(0), deadline=cutoff())
    retained = ref(text)
    assert text == "a" * 262144
    await refused_before_frame(owner.api())
    del text
    assert retained() is None
    result = await render(owner.api())

    assert result == OUTPUT
    check_reap(worker)
    check_reap(api)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_original_operation_holds_its_own_result_after_exit(
    cancel: bool,
) -> None:
    worker, api = NativeExchange(hold=True), NativeExchange()
    owner = shared(worker, api, ONE)
    caller = asyncio.create_task(render(owner.worker()))

    async with asyncio.timeout_at(cutoff()):
        try:
            await worker.retired.wait()
            operation = adapter_operation()
            if cancel:
                operation.add_done_callback(lambda _, task=caller: task.cancel())
        finally:
            worker.release.set()
        await asyncio.wait((caller,))
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await caller
        else:
            assert await caller == OUTPUT
        del caller
        assert operation.result() == OUTPUT
        await refused_before_frame(owner.api())
        del operation
        verified = await render(owner.api())

    assert verified == OUTPUT
    check_reap(worker)
    check_reap(api)


@pytest.mark.asyncio
async def test_invalid_claim_never_launches_or_loses_next_admission() -> None:
    peer = NativeExchange()
    owner = shared(peer, NativeExchange(), ONE)

    for deadline in (math.inf, math.nan, asyncio.get_running_loop().time(), cutoff()):
        with owner.worker().receive() as renderer, pytest.raises(Unavailable):
            await renderer.render("invalid", full_context(1), deadline=deadline)
    assert not peer.jobs
    result = await render(owner.worker())

    assert result == OUTPUT
    assert len(peer.jobs) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["missing", "failed-release"])
async def test_unknown_entry_or_exit_blocks_both_roles(mode: str) -> None:
    worker, api = NativeExchange(mode), NativeExchange()
    owner = shared(worker, api, BOTH)

    with pytest.raises(Unavailable) as failure:
        await render(owner.worker())
    await refused_before_frame(owner.worker())
    await refused_before_frame(owner.api())
    with pytest.raises(ValueError, match="release unconfirmed"):
        await owner.shutdown()

    assert failure.value.args == ()
    assert failure.value.__context__ is None
    assert not api.jobs
    assert len(worker.jobs) == 1
    if mode == "missing":
        assert not worker.jobs[0].held
        assert not worker.children
    else:
        assert worker.jobs[0].held
        assert worker.children[0].returncode == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("overrun", [False, True])
async def test_late_child_uses_original_stop_clock_and_reap(overrun: bool) -> None:
    worker, api = NativeExchange(), NativeExchange()
    started, release = asyncio.Event(), asyncio.Event()
    launches: list[RenderInvocation] = []

    @asynccontextmanager
    async def delayed(job: RenderInvocation) -> AsyncGenerator[RendererChild]:
        launches.append(job)
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            stopped.set()
            await release.wait()
        async with worker.admit(job) as child:
            yield child

    owner = StandaloneRenderer(
        worker=replace(selection(worker), admit=delayed),
        api=selection(api),
        reserved_copy_bytes=ONE,
    )
    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()

    async with asyncio.timeout_at(cutoff()):
        caller = asyncio.create_task(render(owner.worker()))
        try:
            await started.wait()
            caller.cancel()
            await stopped.wait()
            end = launches[0].settlement_deadline
            assert end is not None
            caller.cancel()
            assert not launches[0].held
            await refused_before_frame(owner.api())
            if overrun:
                expired = asyncio.Event()
                loop.call_at(end, expired.set)
                await expired.wait()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        if overrun:
            await refused_before_frame(owner.api())
            await refused_before_frame(owner.worker())
        else:
            assert await render(owner.api()) == OUTPUT

    assert not worker.observed
    assert worker.jobs == launches
    assert worker.jobs[0].settlement_deadline == end
    check_reap(worker)
    if overrun:
        assert worker.children[0].returncode == -signal.SIGKILL


@pytest.mark.asyncio
async def test_shutdown_waits_for_reap_and_owner_after_repeated_cancel() -> None:
    worker = NativeExchange("blocked-output", hold=True)
    owner = shared(worker, NativeExchange(), BOTH)

    async with asyncio.timeout_at(cutoff()):
        task = asyncio.create_task(render(owner.worker()))
        try:
            await worker.stalled.wait()
            closing = asyncio.create_task(owner.shutdown())
            await worker.retired.wait()
            closing.cancel()
            task.cancel()
            await refused_before_frame(owner.api())
            assert not closing.done()
            assert not task.done()
        finally:
            worker.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(asyncio.CancelledError):
            await closing
        await owner.shutdown()
        await refused_before_frame(owner.api())

    assert worker.children[0].returncode == -signal.SIGKILL
    check_reap(worker)


@pytest.mark.asyncio
@pytest.mark.parametrize("overrun", [False, True])
async def test_no_child_refusal_requires_provider_scope_exit(overrun: bool) -> None:
    worker, api = NativeExchange(), NativeExchange()
    acquired, release = asyncio.Event(), asyncio.Event()
    read, write = os.pipe()
    attempts: list[RenderInvocation] = []

    @asynccontextmanager
    async def unavailable(job: RenderInvocation) -> AsyncGenerator[None]:
        with os.fdopen(read, "rb"), os.fdopen(write, "wb"):
            job.require_live()
            attempts.append(job)
            yield None
            acquired.set()
            await release.wait()

    owner = StandaloneRenderer(
        worker=selection(worker),
        api=replace(selection(api), admit=unavailable, refused=ApiRefused),
        reserved_copy_bytes=BOTH,
    )

    async with asyncio.timeout_at(cutoff()):
        caller = asyncio.create_task(render(owner.api()))
        try:
            await acquired.wait()
            assert not caller.done()
            end = attempts[0].settlement_deadline
            assert end is not None
            await refused_before_frame(owner.worker())
            if overrun:
                expired = asyncio.Event()
                asyncio.get_running_loop().call_at(end, expired.set)
                await expired.wait()
        finally:
            release.set()
        with pytest.raises(ApiRefused):
            await caller
        for descriptor in (read, write):
            with pytest.raises(OSError, match=os.strerror(errno.EBADF)):
                os.fstat(descriptor)
        if overrun:
            await refused_before_frame(owner.worker())
            await refused_before_frame(owner.api())
        else:
            assert await render(owner.worker()) == OUTPUT
            check_reap(worker)

    assert attempts[0].settlement_deadline == end
    assert not api.children


@pytest.mark.asyncio
async def test_live_deadline_preserves_clock_and_allows_settled_reuse() -> None:
    worker, api = NativeExchange("blocked-eof"), NativeExchange()
    owner = shared(worker, api, ONE)
    deadline = asyncio.get_running_loop().time() + 2

    async with asyncio.timeout_at(cutoff()):
        with owner.worker().receive() as recipient, pytest.raises(Unavailable):
            await recipient.render(TEMPLATE, saved(), deadline=deadline)
        check_reap(worker)
        result = await render(owner.api())

    assert worker.stalled.is_set()
    assert worker.jobs[0].deadline == deadline
    assert worker.jobs[0].settlement_deadline == deadline + 2
    assert worker.children[0].returncode == -signal.SIGKILL
    assert result == OUTPUT


@pytest.mark.asyncio
async def test_shutdown_refuses_to_report_release_with_a_live_result() -> None:
    worker, api = NativeExchange(), NativeExchange()
    owner = shared(worker, api, BOTH)

    result = await render(owner.worker())
    with pytest.raises(ValueError, match="release unconfirmed"):
        await owner.shutdown()
    del result
    await owner.shutdown()
    await refused_before_frame(owner.api())

    check_reap(worker)
    assert not api.jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_interrupt_acquisition_once_and_join_unknown_exit(shutdown: bool) -> None:
    worker, api = NativeExchange("acquiring", hold=True), NativeExchange()
    owner = shared(worker, api, BOTH)
    closing: asyncio.Task[None] | None = None

    async with asyncio.timeout_at(cutoff()):
        caller = asyncio.create_task(render(owner.worker()))
        try:
            await worker.stalled.wait()
            if shutdown:
                closing = asyncio.create_task(owner.shutdown())
            else:
                caller.cancel()
            await worker.retired.wait()
            end = worker.jobs[0].settlement_deadline
            assert end is not None
            caller.cancel()
            await refused_before_frame(owner.api())
            assert not caller.done()
            assert not worker.closed.is_set()
        finally:
            worker.release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        if closing is not None:
            with pytest.raises(ValueError, match="release unconfirmed"):
                await closing
        await refused_before_frame(owner.worker())
        await refused_before_frame(owner.api())

    assert not worker.children
    assert worker.closed.is_set()
    assert worker.jobs[0].settlement_deadline == end
    assert not worker.jobs[0].held


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_exit_error_loses_admission_without_disclosing_result(
    cancel: bool,
) -> None:
    worker, api = NativeExchange(hold=True), NativeExchange()

    @asynccontextmanager
    async def failing(job: RenderInvocation) -> AsyncGenerator[RendererChild]:
        async with worker.admit(job) as child:
            yield child
        if cancel:
            raise subprocess.SubprocessError("private exit details")
        raise RuntimeError("private release details")

    owner = StandaloneRenderer(
        worker=replace(selection(worker), admit=failing),
        api=selection(api),
        reserved_copy_bytes=BOTH,
    )

    async with asyncio.timeout_at(cutoff()):
        caller = asyncio.create_task(render(owner.worker()))
        try:
            await worker.retired.wait()
            if cancel:
                caller.cancel("interrupted")
        finally:
            worker.release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError, match="interrupted") as aborted:
                await caller
            failure: BaseException = aborted.value
        else:
            with pytest.raises(Unavailable) as refused:
                await caller
            failure = refused.value
        await refused_before_frame(owner.api())
        await refused_before_frame(owner.worker())

    assert failure.__context__ is None
    assert failure.__cause__ is None
    for frame, _ in walk_tb(failure.__traceback__):
        assert frame.f_globals.get("__name__") != FirstRequestRenderer.__module__
    check_reap(worker)
    assert worker.jobs[0].held


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient", ["worker", "api"])
@pytest.mark.parametrize("level", [False, True])
async def test_stopped_render_suspends_until_actual_close(
    recipient: str, level: bool
) -> None:
    held, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    invocations: list[RenderInvocation] = []
    descriptors: list[int] = []

    @asynccontextmanager
    async def unavailable(job: RenderInvocation) -> AsyncGenerator[None]:
        job.require_live()
        assert not invocations
        invocations.append(job)
        read, write = os.pipe()
        descriptors.extend((read, write))
        with os.fdopen(read, "rb"), os.fdopen(write, "wb"):
            yield None
            held.set()
            await release.wait()

    selected = replace(selection(NativeExchange()), admit=unavailable)
    owner = StandaloneRenderer(
        worker=selected,
        api=replace(selected, refused=ApiRefused),
        reserved_copy_bytes=BOTH,
    )
    first, other = owner.worker(), owner.api()
    if recipient == "api":
        first, other = other, first
    scope = CancelScope()

    async def request() -> None:
        with scope:
            try:
                await render(first)
            except asyncio.CancelledError:
                assert release.is_set()
                cancelled.set()
                raise

    async with asyncio.timeout_at(cutoff()):
        caller = asyncio.create_task(request())
        try:
            await held.wait()
            [job] = invocations
            original = job.settlement_deadline
            assert original is not None
            calls = ObservedCalls()
            with observing_calls(calls, RenderRecipient.render.__code__):
                if level:
                    scope.cancel()
                else:
                    caller.cancel("original")
                for _ in range(8):
                    tick = asyncio.Event()
                    asyncio.get_running_loop().call_soon(tick.set)
                    await tick.wait()
            stop = calls.functions.index(RenderInvocation.stop.__code__)
            assert calls.functions[stop + 1 :].count(asyncio.wait.__code__) == 1
            if not level:
                assert caller.cancel("later")
                turn = asyncio.Event()
                asyncio.get_running_loop().call_soon(turn.set)
                await turn.wait()
            await refused_before_frame(other)
            assert job.settlement_deadline == original
            assert not caller.done()
            assert not cancelled.is_set()
            for descriptor in descriptors:
                os.fstat(descriptor)
        finally:
            release.set()
            if level:
                await caller
            else:
                with pytest.raises(asyncio.CancelledError, match="^original$"):
                    await caller
            await owner.shutdown()
        assert cancelled.is_set()
        assert scope.cancelled_caught is level
        assert job.settlement_deadline == original
        for descriptor in descriptors:
            with pytest.raises(OSError, match=os.strerror(errno.EBADF)):
                os.fstat(descriptor)
