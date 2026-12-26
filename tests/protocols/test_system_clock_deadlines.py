import asyncio
import sys
from collections.abc import Callable
from contextvars import Context

import pytest

from kora.protocols.time import SystemClock


class SleepLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self.sleeper: asyncio.Task[None] | None = None
        self.timers: list[asyncio.TimerHandle] = []
        self.waits: list[asyncio.Future[object]] = []

    def in_sleeper(self) -> bool:
        return self.sleeper is not None and asyncio.current_task(self) is self.sleeper

    def create_future(self) -> asyncio.Future[object]:
        future = super().create_future()
        if self.in_sleeper():
            self.waits.append(future)
        return future

    def call_at(
        self,
        when: float,
        callback: Callable[..., object],
        *args: object,
        context: Context | None = None,
    ) -> asyncio.TimerHandle:
        timer = super().call_at(when, callback, *args, context=context)
        if self.in_sleeper():
            self.timers.append(timer)
        return timer


def test_large_finite_phase_sum_wait_releases_its_actual_timer() -> None:
    clock = SystemClock()
    duration = int(sys.float_info.max) * 1_000_000_000
    target = clock.monotonic_ns() + duration * 4
    loop = SleepLoop()

    async def exercise() -> None:
        entered: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(clock.sleep_until(target))
        loop.sleeper = task
        loop.call_soon(entered.set_result, None)
        await asyncio.wait_for(entered, 5)
        (timer,) = loop.timers
        (wait,) = loop.waits
        assert not timer.cancelled()
        assert not wait.done()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert timer.cancelled()
        assert wait.cancelled()
        assert clock.monotonic_ns() < target

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(exercise())


@pytest.mark.asyncio
async def test_expired_system_clock_target_completes_without_suspending() -> None:
    clock = SystemClock()
    target = clock.monotonic_ns()
    sleeper = clock.sleep_until(target)

    with pytest.raises(StopIteration):
        sleeper.send(None)


@pytest.mark.asyncio
async def test_positive_system_clock_wait_reaches_its_original_target() -> None:
    clock = SystemClock()
    target = clock.monotonic_ns() + 1_000_000

    await asyncio.wait_for(clock.sleep_until(target), 5)

    assert clock.monotonic_ns() >= target
