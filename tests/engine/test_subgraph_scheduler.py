import asyncio
from dataclasses import replace

import pytest

from kora.db.connection import Database
from kora.scheduler.loop import subgraph_tick
from tests.engine.graph_output_cases import child
from tests.engine.join_support import prepared_graph_case
from tests.engine.subgraph_support import Loop, first_iteration, loop_case, loop_ir
from tests.engine.test_join_readiness import EMPTY, ONE


@pytest.mark.asyncio
async def test_racing_schedulers_do_not_duplicate_iteration_or_admission(
    database: Database,
) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)
    assert await loop.step()
    scheduler = loop.scheduler
    run_id = loop.graph.promotion.run_id
    deadline = asyncio.get_running_loop().time() + 10
    plan = await scheduler.prepare(run_id, deadline)
    assert plan is not None

    await asyncio.gather(
        *(scheduler.apply(run_id, plan, deadline, lambda: False) for _ in range(2))
    )
    await asyncio.gather(loop.step(), loop.step())
    _, rows, events = await loop.graph.promotion.snapshot(database)
    capacity = await loop.graph.capacity(database)

    paths = [row["node_path"] for row in rows]
    assert len(paths) == len(set(paths))
    assert paths.count("loop@2.find") == 1
    assert "loop@2.seed" not in paths
    assert (
        sum(
            row["kind"] == "node.running"
            and row["node_instance_id"] == loop.graph.ids["loop"]
            for row in events
        )
        == 2
    )
    assert capacity == ONE


@pytest.mark.asyncio
async def test_scheduler_tick_handles_body_and_terminal_sweeps(
    database: Database,
) -> None:
    loop = await loop_case(database)
    tick = subgraph_tick(loop.scheduler.admission, loop.read, page_size=2)

    expanded = await tick(lambda: False)
    admitted = await tick(lambda: False)
    before = await loop.graph.capacity(database)
    cancelled = await loop.step(cancel=True)
    await tick(lambda: False)
    saved, rows, _ = await loop.graph.promotion.snapshot(database)
    after = await loop.graph.capacity(database)

    assert expanded
    assert admitted
    assert before == ONE
    assert cancelled
    assert saved["status"] == "cancelled"
    assert not saved["needs_scheduling"]
    assert after == EMPTY
    assert all(row["status"] == "cancelled" for row in rows)


@pytest.mark.asyncio
async def test_foreign_run_plan_cannot_use_another_runs_parameters(
    database: Database,
) -> None:
    loop = await loop_case(database)
    scheduler = loop.scheduler
    run_id = loop.graph.promotion.run_id
    deadline = asyncio.get_running_loop().time() + 10
    plan = await scheduler.prepare(run_id, deadline)
    assert plan is not None
    foreign = replace(plan, run_id=loop.graph.promotion.identifiers.new())

    changed = await scheduler.apply(run_id, foreign, deadline, lambda: False)
    _, rows, _ = await loop.graph.promotion.snapshot(database)

    assert not changed.changed
    assert {row["node_path"] for row in rows} == {"loop", "after"}


@pytest.mark.asyncio
async def test_generic_sweep_cannot_bypass_an_unsupported_wrapper(
    database: Database,
) -> None:
    raw = loop_ir(2, "10m")
    del child(raw, "graph", "nodes", "after")["depends_on"]
    child(raw, "graph", "nodes", "loop")["limits"] = {"timeout": "1s"}
    graph = await prepared_graph_case(database, raw, "loop", 2, subgraph_retries=True)
    loop = Loop(graph, database, {})
    tick = subgraph_tick(loop.scheduler.admission, loop.read)

    await tick(lambda: False)
    _, rows, _ = await graph.promotion.snapshot(database)
    capacity = await graph.capacity(database)

    assert len(rows) == 2
    assert all(row["status"] == "pending" for row in rows)
    assert capacity == EMPTY
