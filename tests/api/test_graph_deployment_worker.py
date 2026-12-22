import asyncio
import threading

import pytest

from kora.api.graph_deployment import DeploymentRefusal, PreparedDeployment
from kora.api.graph_deployment_worker import (
    MAX_READ_WAITERS,
    THREAD_NAME,
    DeploymentPreparer,
)
from kora.cel_eval.errors import EvaluatorUnavailable
from kora.cel_eval.thread import Evaluator, Settings
from kora.ir.json import JsonObject
from tests.api.deployment_cases import (
    DEFAULT_POLICY,
    SELECTION,
    SELECTORS,
    evaluation_clock,
    evaluator,
    owned_evaluator,
    prepared,
    preparer,
    skeleton_ir,
)
from tests.cel_eval.isolated import CelOwnerFactory, make_cel_owner
from tests.cel_eval.pattern_validation_scenarios import assert_settled
from tests.db.closing import until
from tests.plugins.authentication.support import AuthorityClock
from tests.support.output_bindings import publication_binding
from tests.support.parameter_bindings import parameter_binding

__all__ = ["evaluator", "make_cel_owner", "preparer"]


def preparation_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == THREAD_NAME]


def heavy_ir() -> JsonObject:
    ir = skeleton_ir()
    graph = ir["graph"]
    assert isinstance(graph, dict)
    nodes = graph["nodes"]
    assert isinstance(nodes, dict)
    agent = nodes["agent"]
    assert isinstance(agent, dict)
    config = agent["config"]
    assert isinstance(config, dict)
    config["prompt"] = "x" * 100_000
    return ir


@pytest.mark.asyncio
async def test_deployment_fixture_releases_its_own_evaluation_thread() -> None:
    async with owned_evaluator() as peer:
        retained = peer.owner.worker

        async with owned_evaluator() as isolated:
            released = isolated.owner.worker
        still_running = retained.is_alive()

    assert retained is not released
    assert still_running
    assert not released.is_alive()
    assert not retained.is_alive()


@pytest.mark.asyncio
async def test_deployment_fixture_releases_its_thread_on_cancellation() -> None:
    started: asyncio.Future[threading.Thread] = (
        asyncio.get_running_loop().create_future()
    )

    async def hold() -> None:
        async with owned_evaluator() as isolated:
            started.set_result(isolated.owner.worker)
            await asyncio.Event().wait()

    async with asyncio.TaskGroup() as group:
        task = group.create_task(hold())
        released = await started
        task.cancel()

    assert task.cancelled()
    assert not released.is_alive()


@pytest.mark.asyncio
async def test_preparer_prepares_off_the_caller_loop_and_releases_its_thread(
    evaluator: Evaluator, make_cel_owner: CelOwnerFactory
) -> None:
    owner = make_cel_owner(Settings())
    expected = await prepared(evaluator)

    async with DeploymentPreparer(
        AuthorityClock(),
        owner,
        parameter_binding=parameter_binding(),
        binding=publication_binding(),
    ) as preparer:
        running = preparation_threads()
        outcome = await preparer.prepare(
            skeleton_ir(), SELECTORS, SELECTION, DEFAULT_POLICY
        )
    with pytest.raises(RuntimeError):
        await preparer.prepare(skeleton_ir(), SELECTORS, SELECTION, DEFAULT_POLICY)

    assert len(running) == 1
    assert running[0] is not threading.current_thread()
    assert isinstance(outcome, PreparedDeployment)
    assert outcome.inputs.logical.digests == expected.inputs.logical.digests
    assert preparation_threads() == []
    assert_settled(owner)


@pytest.mark.asyncio
async def test_preparer_keeps_its_slot_until_cancelled_work_ends(
    make_cel_owner: CelOwnerFactory,
) -> None:
    owner = make_cel_owner(Settings())

    async with DeploymentPreparer(
        AuthorityClock(),
        owner,
        parameter_binding=parameter_binding(),
        binding=publication_binding(),
    ) as preparer:
        cancelled = asyncio.create_task(
            preparer.prepare(heavy_ir(), SELECTORS, SELECTION, DEFAULT_POLICY)
        )
        await until(lambda: preparer.busy)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        held_after_cancel = preparer.busy
        refused = await preparer.prepare(
            skeleton_ir(), SELECTORS, SELECTION, DEFAULT_POLICY
        )
        async with preparer.hold():
            pass
        admitted = await preparer.prepare(
            skeleton_ir(), SELECTORS, SELECTION, DEFAULT_POLICY
        )

    assert held_after_cancel
    assert refused is DeploymentRefusal.BUSY
    assert isinstance(admitted, PreparedDeployment)
    assert preparation_threads() == []
    assert_settled(owner)


@pytest.mark.asyncio
async def test_preparer_stops_its_thread_when_opening_fails(
    make_cel_owner: CelOwnerFactory,
) -> None:
    owner = make_cel_owner(Settings(handles=1))
    occupying = Evaluator(evaluation_clock, owner)

    with pytest.raises(EvaluatorUnavailable):
        async with DeploymentPreparer(
            AuthorityClock(),
            owner,
            parameter_binding=parameter_binding(),
            binding=publication_binding(),
        ):
            pass

    await occupying.close()
    assert preparation_threads() == []
    assert_settled(owner)


async def retry_with_one_waiting_reader(
    preparer: DeploymentPreparer, *, write_first: bool
) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10
    release = asyncio.Event()
    handoff = asyncio.Event()

    async def read() -> None:
        async with preparer.reserve(read_deadline=deadline) as reservation:
            assert reservation is not None
            await release.wait()

    async def enqueue() -> None:
        group.create_task(read())
        await until(lambda: preparer.waiting_reads == 1)

    async with asyncio.TaskGroup() as group:
        async with preparer.reserve(read_deadline=deadline) as active:
            assert active is not None
            if not write_first:
                await enqueue()
            async with preparer.reserve() as first:
                assert first is None
            if write_first:
                await enqueue()
        loop.call_soon(handoff.set)
        await handoff.wait()
        async with preparer.reserve() as retry:
            claimed = retry is not None
        release.set()
    return claimed


@pytest.mark.asyncio
async def test_retrying_write_gets_a_turn_under_continuous_read_pressure(
    preparer: DeploymentPreparer,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10
    next_turn = asyncio.Event()
    write_after: int | None = None
    handoffs = asyncio.Queue[None]()
    admitted = 0

    async def reader() -> None:
        nonlocal admitted
        async with preparer.reserve(read_deadline=deadline) as reservation:
            assert reservation is not None
            admitted += 1
            if write_after is None and admitted <= MAX_READ_WAITERS + 1:
                group.create_task(reader())
                await until(lambda: preparer.waiting_reads == MAX_READ_WAITERS)
        handoffs.put_nowait(None)

    queued_first = await retry_with_one_waiting_reader(preparer, write_first=False)
    refused_first = await retry_with_one_waiting_reader(preparer, write_first=True)
    async with preparer.reserve(read_deadline=deadline) as lone:
        assert lone is not None
        async with preparer.reserve() as blocked:
            assert blocked is None
    loop.call_soon(next_turn.set)
    async with preparer.reserve(read_deadline=deadline) as fresh:
        read_after_idle = fresh is not None and not next_turn.is_set()
    async with asyncio.TaskGroup() as group:
        async with preparer.reserve(read_deadline=deadline) as active:
            assert active is not None
            for _ in range(MAX_READ_WAITERS):
                group.create_task(reader())
            await until(lambda: preparer.waiting_reads == MAX_READ_WAITERS)
            async with preparer.reserve() as first:
                refused = first is None
        async with preparer.reserve() as immediate:
            claimed = immediate is not None
        for _ in range(MAX_READ_WAITERS):
            async with asyncio.timeout(5):
                await handoffs.get()
            async with preparer.reserve() as write:
                if write is not None:
                    write_after = admitted
                    break

    assert queued_first
    assert refused_first
    assert read_after_idle
    assert refused
    assert claimed
    assert admitted > MAX_READ_WAITERS
    assert write_after is not None
    assert write_after <= MAX_READ_WAITERS
    assert preparer.waiting_reads == 0
    assert not preparer.busy


@pytest.mark.asyncio
async def test_shutdown_refuses_waiting_reads_before_the_slot_is_released(
    make_cel_owner: CelOwnerFactory,
) -> None:
    owner = make_cel_owner(Settings())
    preparer = DeploymentPreparer(
        AuthorityClock(),
        owner,
        parameter_binding=parameter_binding(),
        binding=publication_binding(),
    )
    opened = asyncio.Event()
    shutdown = asyncio.Event()

    async def serve() -> None:
        async with preparer:
            opened.set()
            await shutdown.wait()

    async def read() -> bool:
        deadline = asyncio.get_running_loop().time() + 60
        async with preparer.reserve(read_deadline=deadline) as reservation:
            return reservation is not None

    async with asyncio.TaskGroup() as group:
        group.create_task(serve())
        await opened.wait()
        async with preparer.hold():
            pending = group.create_task(read())
            await until(lambda: preparer.waiting_reads == 1)
            shutdown.set()
            admitted = await asyncio.wait_for(pending, 5)
            during_shutdown = await read()
    after_shutdown = await read()

    assert not admitted
    assert not during_shutdown
    assert not after_shutdown
    assert preparer.waiting_reads == 0
    assert not preparer.busy
    assert preparation_threads() == []
    assert_settled(owner)


@pytest.mark.asyncio
async def test_reservation_keeps_its_slot_until_cancelled_work_ends(
    make_cel_owner: CelOwnerFactory,
) -> None:
    owner = make_cel_owner(Settings())
    gate = threading.Event()

    async def blocked(_: Evaluator) -> str:
        await asyncio.to_thread(gate.wait)
        return "settled"

    async with DeploymentPreparer(
        AuthorityClock(),
        owner,
        parameter_binding=parameter_binding(),
        binding=publication_binding(),
    ) as preparer:

        async def caller() -> str:
            async with preparer.reserve() as reservation:
                assert reservation is not None
                return await reservation.run(blocked)

        task = asyncio.create_task(caller())
        await until(lambda: preparer.busy)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        held_after_cancel = preparer.busy
        async with preparer.reserve() as second:
            refused = second is None
        gate.set()
        async with preparer.hold():
            pass
        released = not preparer.busy

    assert held_after_cancel
    assert refused
    assert released
    assert preparation_threads() == []
    assert_settled(owner)
