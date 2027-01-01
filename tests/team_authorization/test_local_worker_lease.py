import asyncio
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import Context
from datetime import timedelta

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from kora.api.errors import lock_timeout_error
from kora.client import KoraClient
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.worker_heartbeats import HeartbeatResponse, WorkerHeartbeat
from kora.standalone.worker_cancellation import watch_attempt
from tests.db.seed import START
from tests.plugins.authentication.support import AuthorityClock
from tests.support.event_loop import turn

LEASE = timedelta(seconds=120)
HEARTBEAT = WorkerHeartbeat(lease_epoch=1, dispatcher_id="dispatcher")
HISTORY = GrantHistorySnapshot(
    version=1,
    namespace_id="namespace",
    attempt_id="attempt",
    execution_domain_id="domain",
    upper_epoch=1,
    count=1,
    digest="a" * 64,
)


async def until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        await turn()


class LeaseLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self.clock = AuthorityClock()
        self.shutdown = asyncio.Event()
        self.elapsed = 0.0
        self.timers: list[tuple[Callable[..., object], asyncio.TimerHandle]] = []

    def time(self) -> float:
        return self.elapsed

    def advance_to(self, elapsed: float) -> None:
        self.elapsed = elapsed
        self.clock.moment = START + timedelta(seconds=elapsed)

    @asynccontextmanager
    async def watch(self, client: KoraClient) -> AsyncGenerator[asyncio.Event]:
        async with (
            client,
            watch_attempt(
                self.shutdown,
                self.clock,
                client,
                "attempt",
                HEARTBEAT,
                lease_until=START + LEASE,
                history=HISTORY,
            ) as stop,
        ):
            yield stop

    def call_at(
        self,
        when: float,
        callback: Callable[..., object],
        *args: object,
        context: Context | None = None,
    ) -> asyncio.TimerHandle:
        timer = super().call_at(when, callback, *args, context=context)
        self.timers.append((callback, timer))
        return timer

    async def wait_for_poll(self, stop: asyncio.Event) -> None:
        await until(
            lambda: stop.is_set() or self.timers[-1][1].when() == self.time() + 1
        )
        assert not stop.is_set()

    def stop_times(self, stop: asyncio.Event) -> list[float]:
        return [timer.when() for callback, timer in self.timers if callback == stop.set]

    def pending(self) -> list[float]:
        return [
            timer.when()
            for _, timer in self.timers
            if not timer.cancelled() and timer.when() > self.time()
        ]


def renewed(clock: AuthorityClock) -> HeartbeatResponse:
    return HeartbeatResponse(
        desired_state="run",
        mode="execute",
        lease_until=clock.now() + LEASE,
        permitted_actions=("observe",),
        grant_history=HISTORY,
        grant_history_verified=None,
    )


def worker_client(reply: Callable[[Request], Awaitable[JSONResponse]]) -> KoraClient:
    route = Route("/api/v1/attempts/attempt/heartbeat", reply, methods=["POST"])
    app = Starlette(routes=[route])
    return KoraClient("http://127.0.0.1", "worker", asgi_app=app, max_connections=1)


@pytest.mark.parametrize("renew_first", [False, True])
def test_lock_timeouts_keep_the_last_confirmed_lease(renew_first: bool) -> None:
    loop = LeaseLoop()
    calls: list[tuple[float, WorkerHeartbeat]] = []
    cutoff = 106 if renew_first else 105

    async def reply(request: Request) -> JSONResponse:
        heartbeat = WorkerHeartbeat.model_validate(await request.json())
        calls.append((loop.time(), heartbeat))
        if renew_first and len(calls) == 1:
            return JSONResponse(renewed(loop.clock).model_dump(mode="json"))
        error = lock_timeout_error(request_id=f"busy_{len(calls)}")
        return JSONResponse(error.model_dump(mode="json"), status_code=409)

    async def exercise() -> None:
        baseline = asyncio.all_tasks()

        async with loop.watch(worker_client(reply)) as stop:
            for second in range(1, cutoff):
                await loop.wait_for_poll(stop)
                loop.advance_to(second)
            await loop.wait_for_poll(stop)
            loop.advance_to(cutoff - 0.000001)
            await turn()
            before = stop.is_set()
            loop.advance_to(cutoff)
            await turn()
            at_cutoff = stop.is_set()

        assert not before
        assert at_cutoff
        assert calls == [(second, HEARTBEAT) for second in range(1, cutoff)]
        assert loop.stop_times(stop) == ([105, 106] if renew_first else [105])
        assert loop.pending() == []
        assert asyncio.all_tasks() == baseline

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(exercise())


@pytest.mark.parametrize(
    ("elapsed", "wall", "accepted"),
    [
        (104.999999, 104.999999, True),
        (105, 105, False),
        (105.000001, 105.000001, False),
        (104, 105, False),
        (105, 104, False),
    ],
)
def test_renewal_must_arrive_before_either_clock_reaches_the_cutoff(
    elapsed: float, wall: float, accepted: bool
) -> None:
    loop = LeaseLoop()
    loop.advance_to(103)
    returned = asyncio.Event()

    class DelayedClient(KoraClient):
        async def heartbeat_attempt(
            self, attempt_id: str, heartbeat: WorkerHeartbeat
        ) -> HeartbeatResponse:
            response = renewed(loop.clock)
            loop.elapsed = elapsed
            loop.clock.moment = START + timedelta(seconds=wall)
            returned.set()
            return response

    async def exercise() -> None:
        client = DelayedClient("http://127.0.0.1", "worker")

        async with loop.watch(client) as stop:
            await loop.wait_for_poll(stop)
            loop.advance_to(104)
            await until(returned.is_set)
            stopped = stop.is_set()

        assert stopped is not accepted
        assert loop.stop_times(stop) == ([105, 209] if accepted else [105])
        assert loop.pending() == []

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(exercise())


@pytest.mark.parametrize("cause", ["expiry", "shutdown", "cancel", "finish"])
def test_stalled_heartbeat_drains_without_rearming_the_lease(cause: str) -> None:
    loop = LeaseLoop()
    loop.advance_to(103)
    started = asyncio.Event()
    release = asyncio.Event()
    drained = asyncio.Event()
    finish = asyncio.Event()

    async def reply(request: Request) -> JSONResponse:
        response = renewed(loop.clock)
        started.set()
        await release.wait()
        drained.set()
        return JSONResponse(response.model_dump(mode="json"))

    async def exercise() -> None:
        baseline = asyncio.all_tasks()
        entered: asyncio.Future[asyncio.Event] = loop.create_future()

        async def run() -> None:
            async with loop.watch(worker_client(reply)) as stop:
                entered.set_result(stop)
                await finish.wait()

        task = asyncio.create_task(run())
        try:
            await until(entered.done)
            stop = entered.result()
            await loop.wait_for_poll(stop)
            loop.advance_to(104)
            await until(started.is_set)
            loop.advance_to(104.999999)
            await turn()
            before = stop.is_set()
            if cause == "expiry":
                loop.advance_to(105)
            elif cause == "shutdown":
                loop.shutdown.set()
            elif cause == "cancel":
                task.cancel()
            else:
                finish.set()
            await until(stop.is_set)
            waiting = not task.done() and not drained.is_set()
            release.set()
            await until(drained.is_set)
        finally:
            finish.set()
            release.set()
            if cause == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await task

        assert not before
        assert waiting
        assert stop.is_set()
        assert drained.is_set()
        assert loop.stop_times(stop) == [105]
        assert loop.pending() == []
        assert asyncio.all_tasks() == baseline

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(exercise())
