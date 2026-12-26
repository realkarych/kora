import asyncio
import time
from collections.abc import AsyncGenerator, Generator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.graph_physical_queries import RunningRun
from kora.db.graph_physical_work import (
    PhysicalWorkLimit,
    PhysicalWorkRejected,
    read_graph_physical_work,
)
from kora.db.tables import attempt, graph_version, node_instance, run, wait
from kora.scheduler.loop import first_claim_scheduler
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import preparer
from tests.api.first_claim_deadline_support import refuse_claim
from tests.api.scheduler_claim_support import (
    scheduler_claim_case,
    scheduler_claim_ir,
    scheduler_claim_setup,
)
from tests.api.support import api_capture
from tests.api.test_scheduler_claim_lease_recovery import recover_lease
from tests.client.support import running_app
from tests.db.closing import ConnectionLedger
from tests.db.seed import Seeder
from tests.db.test_graph_read_admission import executed_queries
from tests.engine.graph_output_cases import child
from tests.scheduler.test_first_claim_scheduler import BOUND, stop_on_sql
from tests.scheduler.test_scheduler_admission_sources import deploy_and_trigger

__all__ = ["api_capture", "preparer"]


@dataclass(slots=True)
class Allowance:
    remaining: int
    deadline: float


@asynccontextmanager
async def snapshot(
    database: Database, rows: int = 100_000
) -> AsyncGenerator[tuple[AsyncConnection, Allowance]]:
    deadline = asyncio.get_running_loop().time() + 5.0
    async with database.read_snapshot(deadline=deadline) as connection:
        yield connection, Allowance(rows, deadline)


async def select_runs(
    seed: Seeder, namespace: str, count: int, name: str = "selected"
) -> list[RunningRun]:
    graph = await seed.graph(namespace, name)
    version = await seed.graph_version(graph)
    return [
        RunningRun(graph, key, version)
        for key in await seed.runs(namespace, graph, version, count)
    ]


async def observe(
    database: Database, namespace: str, selected: Sequence[RunningRun]
) -> dict[str, bool]:
    async with snapshot(database) as (connection, budget):
        return await read_graph_physical_work(connection, namespace, selected, budget)


@pytest.mark.asyncio
async def test_graph_physical_work_includes_retained_attempts(
    database: Database,
) -> None:
    facts = [
        (state, "stopped", False, True)
        for state in ("created", "claimed", "submitted", "running", "finishing")
    ] + [
        ("cancelled", "not_started", False, False),
        ("succeeded", "stopped", False, False),
        ("failed", "live", False, True),
        ("lost", "unknown", False, True),
        ("cancelled", "stopped", True, True),
    ]
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        empty, *runs = await select_runs(seed, namespace, len(facts) + 1)
        expected = {empty.run_id: False}
        for item, (status, execution, recovery, blocks) in zip(
            runs, facts, strict=True
        ):
            old = await seed.node(item.run_id, "body[1].old", "cancelled", False)
            previous = await seed.attempt(old, status)
            latest = await seed.attempt(old, "succeeded", 2)
            await writer.execute(
                update(attempt)
                .where(attempt.c.id == previous)
                .values(
                    execution_state=execution,
                    recovery_required=recovery,
                    desired_state="cancel",
                    cancel_cause="supersede",
                )
            )
            await writer.execute(
                update(attempt)
                .where(attempt.c.id == latest)
                .values(execution_state="stopped")
            )
            await writer.execute(
                update(node_instance)
                .where(node_instance.c.id == old)
                .values(current_attempt_id=latest, attempt_count=2)
            )
            expected[item.run_id] = blocks
        (other,) = await select_runs(seed, await seed.namespace("foreign"), 1)
        await seed.attempt(await seed.node(other.run_id, "another"))

    async with snapshot(database) as (connection, budget):
        selected = [empty, *runs]
        first = await read_graph_physical_work(connection, namespace, selected, budget)
        async with database.transaction() as writer:
            seed = Seeder(writer)
            await seed.attempt(await seed.node(empty.run_id, "new"), "created")
        held = await read_graph_physical_work(connection, namespace, selected, budget)
    fresh = await observe(database, namespace, selected)

    assert first == held == expected
    assert fresh == expected | {empty.run_id: True}
    assert budget.remaining == 100_000 - 2 * (3 * len(selected) + 3 * len(facts))


@pytest.mark.asyncio
async def test_graph_physical_work_refuses_inconsistent_sources(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        foreign = await seed.namespace("foreign")
        (current,) = await select_runs(seed, namespace, 1)
        (other,) = await select_runs(seed, foreign, 1)
        second = await seed.graph_version(current.graph_id, 2)
        node = await seed.node(current.run_id, "node")
        await seed.attempt(node, "created")
        later = await seed.attempt(node, "failed", 2)
        absent = seed.new_id()

    async with snapshot(database) as (reader, budget):
        assert await read_graph_physical_work(reader, namespace, [], budget) == {}
        with pytest.raises(PhysicalWorkLimit):
            await read_graph_physical_work(reader, namespace, [current] * 101, budget)
        with executed_queries(reader) as statements:
            for selections in (
                [current, current],
                [other],
                [current, other],
                [current._replace(graph_id=other.graph_id)],
                [current._replace(version_id=second)],
                [current._replace(run_id=absent)],
            ):
                with pytest.raises(PhysicalWorkRejected) as error:
                    await read_graph_physical_work(
                        reader, namespace, selections, budget
                    )
                assert str(error.value) == "invalid physical work source"
        assert not any("node_instance" in sql for sql, _ in statements)
    change = update(attempt).where(attempt.c.id == later)
    path = update(node_instance).where(node_instance.c.id == node)
    lifecycle = update(run).where(run.c.id == current.run_id)
    version = update(graph_version).where(graph_version.c.id == current.version_id)
    for statement, restore in (
        (change.values(status="private_bad"), change.values(status="failed")),
        (
            change.values(execution_state="private_bad"),
            change.values(execution_state="unknown"),
        ),
        (change.values(number=0), change.values(number=2)),
        (path.values(node_path=""), path.values(node_path="node")),
        (lifecycle.values(status="failed"), lifecycle.values(status="running")),
        (
            lifecycle.values(namespace_id=foreign),
            lifecycle.values(namespace_id=namespace),
        ),
        (
            version.values(graph_id=other.graph_id, number=3),
            version.values(graph_id=current.graph_id, number=1),
        ),
    ):
        async with database.transaction() as writer:
            await writer.execute(statement)
        with pytest.raises(PhysicalWorkRejected) as error:
            await observe(database, namespace, [current])
        assert str(error.value) == "invalid physical work source"
        assert error.value.__context__ is None
        async with database.transaction() as writer:
            await writer.execute(restore)
    assert await observe(database, namespace, [current]) == {current.run_id: True}


async def observed_run(database: Database, run_id: str) -> bool:
    async with snapshot(database) as (reader, budget):
        with await reader.execute(
            select(run.c.namespace_id, run.c.graph_id, run.c.graph_version_id).where(
                run.c.id == run_id
            )
        ) as result:
            namespace, graph, version = result.one()
        selected = RunningRun(graph, run_id, version)
        return (await read_graph_physical_work(reader, namespace, [selected], budget))[
            run_id
        ]


@contextmanager
def observe_deployment(
    database: Database, preparer: DeploymentPreparer, ledger: ConnectionLedger
) -> Generator[None]:
    loop = asyncio.get_running_loop()
    started = last = loop.time()
    cpu = time.process_time()
    longest = 0.0

    def sample() -> None:
        nonlocal last, longest, timer
        now = loop.time()
        longest = max(longest, now - last)
        last = now
        timer = loop.call_later(0.25, sample)

    timer = loop.call_later(0.25, sample)
    try:
        yield
    except httpx.ReadTimeout as error:
        now = loop.time()
        error.add_note(
            f"deployment elapsed_ms={round((now - started) * 1000)} "
            f"cpu_ms={round((time.process_time() - cpu) * 1000)} "
            f"loop_gap_ms={round(max(longest, now - last) * 1000)} "
            f"preparer_busy={preparer.busy} units={database.units_in_flight()} "
            f"checked_out={ledger.outstanding}"
        )
        raise
    finally:
        timer.cancel()


@pytest.mark.asyncio
async def test_graph_physical_work_follows_admission_and_claim_refusal(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    setup = await scheduler_claim_setup(database, preparer, api_capture)
    admission = replace(setup.processor, initial_root_only=True)
    ledger = ConnectionLedger(database)
    headers = {"Authorization": str(setup.user.request.authorization)}
    ir = scheduler_claim_ir()
    cutoff = datetime.max.replace(tzinfo=UTC)
    millis = (cutoff - setup.clock.now()) // timedelta(milliseconds=1) - 1000
    child(ir, "graph", "nodes", "agent")["limits"] = {"timeout": f"{millis}ms"}
    del child(ir, "runtime")["limits"]

    async with (
        running_app(setup.app) as origin,
        httpx.AsyncClient(
            base_url=origin, headers=headers, trust_env=False, timeout=BOUND
        ) as api,
        KoraClient(origin, BEARER) as worker,
    ):
        registration = await worker.register_worker(setup.registration)
        _, original = await deploy_and_trigger(api, ir, "physical-first")
        first = first_claim_scheduler(admission, page_size=1)
        await first.recover()
        await stop_on_sql(
            first,
            database.writer_engine,
            lambda sql, _: sql.startswith("INSERT INTO attempt "),
        )
        assert ledger.outstanding == database.units_in_flight() == 0
        assert not preparer.busy
        with observe_deployment(database, preparer, ledger):
            _, later = await deploy_and_trigger(
                api, scheduler_claim_ir(), "physical-next"
            )
        run_id = later.run_id.removeprefix("run_")
        await stop_on_sql(
            first_claim_scheduler(admission, page_size=1),
            database.writer_engine,
            lambda sql, _: sql.startswith("INSERT INTO wait "),
        )
        waiting = await observed_run(database, run_id)
        async with database.read_transaction() as reader:
            assert await reader.scalar(select(wait.c.kind)) == "admission"
        setup.clock.advance(2)
        await refuse_claim(worker, registration.worker_id, setup.request)
        cancelled = await observed_run(database, original.run_id.removeprefix("run_"))
        restarted = first_claim_scheduler(admission, page_size=1)
        await restarted.recover()
        await stop_on_sql(
            restarted,
            database.writer_engine,
            lambda sql, _: sql.startswith("INSERT INTO attempt "),
        )
        queued = await observed_run(database, run_id)

    assert not waiting
    assert not cancelled
    assert queued
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_graph_physical_work_observes_claim_recovery(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    case = await scheduler_claim_case(
        database, preparer, api_capture, with_heartbeat=True
    )
    async with running_app(case.app) as origin, KoraClient(origin, BEARER) as client:
        await client.register_worker(case.registration)
        grant = (await client.claim_worker(case.registration.name, case.request)).claim
        assert grant is not None
        case.clock.advance(120)

        assert await recover_lease(case, grant.attempt_id)
        blocked = await observed_run(database, case.promotion.run_id)
        async with database.read_transaction() as reader:
            with await reader.execute(
                select(
                    attempt.c.lease_owner,
                    attempt.c.execution_state,
                    attempt.c.recovery_required,
                )
            ) as result:
                stored = result.one()

    assert stored == (None, "unknown", True)
    assert blocked
