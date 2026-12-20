import pytest

from kora.db.connection import Database
from kora.engine.agent_completion import (
    record_attempt_completion,
)
from kora.engine.attempt_claims import ClaimOutcome
from kora.ir import ErrorClass
from tests.engine.graph_output_cases import child
from tests.engine.join_support import join_ir, prepared_graph_case
from tests.engine.subgraph_support import Loop, first_iteration, loop_case, loop_ir
from tests.engine.test_agent_completion import REQUEST, closed_grant
from tests.engine.test_join_readiness import EMPTY


@pytest.mark.asyncio
async def test_attempt_limit_fails_wrapper_and_stops_downstream(
    database: Database,
) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)
    for _ in range(3):
        assert await loop.step()
    await loop.finish("loop@2.find", b'{"left":false,"stop":false}')
    for _ in range(3):
        assert await loop.step()
    await loop.finish("loop@2.right")

    changes = [await loop.step() for _ in range(5)]
    saved, rows, events = await loop.graph.promotion.snapshot(database)
    capacity = await loop.graph.capacity(database)

    nodes = {row["node_path"]: row for row in rows}
    assert changes == [True, True, True, True, False]
    assert saved["status"] == nodes["loop"]["status"] == "failed"
    assert nodes["after"]["status"] == "upstream_failed"
    assert not any(str(path).startswith("loop@3.") for path in nodes)
    assert nodes["loop"]["subgraph_attempt"] == 2
    assert nodes["loop@2.exit"]["branch_selection"] == []
    assert capacity == EMPTY
    assert sum(row["kind"] == "run.failed" for row in events) == 1


@pytest.mark.asyncio
async def test_failed_route_immediately_fences_a_queued_sibling(
    database: Database,
) -> None:
    raw = loop_ir(2, "10m")
    sibling = child(
        join_ir("all_success", optional=False, slots=2, routed=False),
        "graph",
        "nodes",
        "right",
    )
    child(raw, "graph", "subgraphs", "trial", "nodes")["sibling"] = sibling
    graph = await prepared_graph_case(database, raw, "loop", 2, subgraph_retries=True)
    loop = Loop(graph, database, {})
    await first_iteration(loop)
    queued = await loop.queued("loop@1.sibling")
    prepared = await queued.prepare(database)

    selected = await loop.step()
    async with database.transaction() as writer:
        stale = await queued.apply(writer, prepared)
    capacity = await graph.capacity(database)
    _, rows, _ = await graph.promotion.snapshot(database)

    assert selected
    assert stale.outcome is ClaimOutcome.INELIGIBLE
    assert capacity == EMPTY
    assert {row["node_path"]: row["status"] for row in rows}[
        "loop@1.sibling"
    ] == "cancelled"


@pytest.mark.asyncio
async def test_body_worker_failure_cannot_start_a_new_iteration(
    database: Database,
) -> None:
    loop = await loop_case(database)
    assert await loop.step()
    assert await loop.step()
    case, delivery = await loop.start("loop@1.seed")
    snapshot = (await case.prepare(database)).snapshot

    async with closed_grant(
        database, case, delivery.system, ordinary=True, fault="not_started"
    ) as (context, current):
        await record_attempt_completion(
            context,
            current,
            REQUEST,
            None,
            ErrorClass.HARNESS_ERROR,
            "agent",
            False,
            subgraph_claim=snapshot,
        )
    for _ in range(10):
        if not await loop.step():
            break
    saved, rows, _ = await loop.graph.promotion.snapshot(database)
    capacity = await loop.graph.capacity(database)

    nodes = {row["node_path"]: row for row in rows}
    assert saved["status"] == nodes["loop"]["status"] == "failed"
    assert nodes["loop"]["subgraph_attempt"] == 1
    assert nodes["after"]["status"] == "upstream_failed"
    assert capacity == EMPTY
