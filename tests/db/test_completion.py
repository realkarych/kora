import asyncio

import pytest
from anyio import CancelScope

from kora.db.completion import finish_releasing
from tests.db.closing import CONDITION_DEADLINE_SECONDS
from tests.support.event_loop import turn


async def deliver_cancellation(owner: asyncio.Task[object], message: str) -> None:
    delivered = asyncio.Event()
    assert owner.cancel(message)
    asyncio.get_running_loop().call_soon(delivered.set)
    await delivered.wait()
    assert not owner.done()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "release_failure", [None, RuntimeError, asyncio.CancelledError]
)
async def test_repeated_cancellation_keeps_only_the_original_work_and_release(
    release_failure: type[RuntimeError | asyncio.CancelledError] | None,
) -> None:
    baseline = asyncio.all_tasks()
    lock = asyncio.Lock()
    acquired = asyncio.Event()
    return_lock = asyncio.Event()
    releasing = asyncio.Event()
    finish_release = asyncio.Event()
    releases: list[asyncio.Lock] = []

    async def acquire() -> asyncio.Lock:
        await lock.acquire()
        acquired.set()
        await return_lock.wait()
        return lock

    async def release(resource: asyncio.Lock) -> None:
        releases.append(resource)
        releasing.set()
        await finish_release.wait()
        resource.release()
        if release_failure is not None:
            raise release_failure("release")

    async def extra_waiters(phase: str) -> int:
        existing = asyncio.all_tasks()
        peak = 0
        for index in range(32):
            await deliver_cancellation(owner, f"{phase}-{index}")
            assert lock.locked()
            peak = max(peak, len(asyncio.all_tasks() - existing))
        return peak

    async with asyncio.timeout(CONDITION_DEADLINE_SECONDS):
        owner = asyncio.create_task(finish_releasing(acquire(), release))
        try:
            await acquired.wait()
            operation_waiters = await extra_waiters("acquire")
            assert not releases
            return_lock.set()
            await releasing.wait()
            release_waiters = await extra_waiters("release")
        finally:
            return_lock.set()
            finish_release.set()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await owner

    assert (operation_waiters, release_waiters) == (0, 0)
    assert cancelled.value.args == ("acquire-0",)
    assert cancelled.value.__context__ is None
    assert releases == [lock]
    assert not lock.locked()
    assert asyncio.all_tasks() == baseline


@pytest.mark.asyncio
async def test_scope_cancellation_joins_late_acquisition_and_failed_release() -> None:
    scope = CancelScope()
    lock = asyncio.Lock()
    await lock.acquire()
    pending: asyncio.Future[asyncio.Lock] = asyncio.get_running_loop().create_future()
    started = asyncio.Event()
    releasing = asyncio.Event()
    finish_release = asyncio.Event()
    releases: list[asyncio.Lock] = []

    async def release(resource: asyncio.Lock) -> None:
        releases.append(resource)
        releasing.set()
        await finish_release.wait()
        resource.release()
        raise RuntimeError("release")

    async def acquire() -> None:
        with scope:
            started.set()
            await finish_releasing(pending, release)

    async with asyncio.timeout(CONDITION_DEADLINE_SECONDS):
        owner = asyncio.create_task(acquire())
        try:
            await started.wait()
            scope.cancel()
            await turn()
            acquisition_count = owner.cancelling()
            pending.set_result(lock)
            await releasing.wait()
            await turn()
            release_count = owner.cancelling()
            await deliver_cancellation(owner, "direct")
            direct_count = owner.cancelling()
            assert lock.locked()
        finally:
            finish_release.set()
        await owner

    assert (acquisition_count, release_count, direct_count) == (1, 1, 2)
    assert scope.cancelled_caught
    assert owner.cancelling() == 1
    assert releases == [lock]
    assert not lock.locked()


@pytest.mark.asyncio
async def test_completion_hands_the_original_result_to_the_caller() -> None:
    resource = object()
    loop = asyncio.get_running_loop()
    pending: asyncio.Future[object] = loop.create_future()
    releases: list[object] = []

    async def release(value: object) -> None:
        releases.append(value)

    loop.call_soon(pending.set_result, resource)
    result = await finish_releasing(pending, release)

    assert result is resource
    assert not releases


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_owner", [False, True])
@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_unsuccessful_acquisition_never_releases(
    cancel_owner: bool, failure: type[RuntimeError | asyncio.CancelledError]
) -> None:
    started = asyncio.Event()
    finish = asyncio.Event()
    releases: list[object] = []
    error = failure("acquisition")

    async def acquire() -> object:
        started.set()
        await finish.wait()
        raise error

    async def release(value: object) -> None:
        releases.append(value)

    async with asyncio.timeout(CONDITION_DEADLINE_SECONDS):
        owner = asyncio.create_task(finish_releasing(acquire(), release))
        try:
            await started.wait()
            if cancel_owner:
                await deliver_cancellation(owner, "caller")
        finally:
            finish.set()
        with pytest.raises(
            asyncio.CancelledError if cancel_owner else failure
        ) as caught:
            await owner

    assert not releases
    if cancel_owner:
        assert caught.value.args == ("caller",)
        assert caught.value.__context__ is None
    elif failure is RuntimeError:
        assert caught.value is error
