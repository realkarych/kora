import pytest
from sqlalchemy import select

from kora.db.connection import Database
from kora.db.tables import (
    attempt,
)
from kora.engine.agent_completion import (
    AgentCompletionRefused,
    record_attempt_completion,
)
from tests.engine.graph_output_cases import child
from tests.engine.join_support import prepared_graph_case
from tests.engine.subgraph_support import Loop, loop_case, loop_ir
from tests.engine.test_agent_completion import REQUEST, closed_grant
from tests.engine.test_join_readiness import EMPTY, ONE


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False])
async def test_cancel_only_releases_proven_undispatched_capacity(
    database: Database, granted: bool
) -> None:
    loop = await loop_case(database)
    assert await loop.step()
    assert await loop.step()
    if granted:
        await loop.start("loop@1.seed")

    cancelled = await loop.step(cancel=True)
    repeated = await loop.step(cancel=True)
    saved, rows, events = await loop.graph.promotion.snapshot(database)
    capacity = await loop.graph.capacity(database)
    async with database.read_transaction() as reader:
        physical = (
            await reader.execute(
                select(
                    attempt.c.desired_state,
                    attempt.c.cancel_cause,
                    attempt.c.recovery_required,
                )
            )
        ).one()

    assert cancelled
    assert not repeated
    assert saved["status"] == "cancelled"
    assert all(row["status"] == "cancelled" for row in rows)
    assert tuple(physical) == ("cancel", "cancel", granted)
    assert capacity == (ONE if granted else EMPTY)
    assert sum(row["kind"] == "run.cancelled" for row in events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["no_shutdown", "fake_runtime"])
async def test_cancel_releases_only_after_verified_cleanup(
    database: Database, fault: str
) -> None:
    loop = await loop_case(database)
    assert await loop.step()
    assert await loop.step()
    case, delivery = await loop.start("loop@1.seed")
    snapshot = (await case.prepare(database)).snapshot
    assert await loop.step(cancel=True)

    with pytest.raises(AgentCompletionRefused):
        async with closed_grant(
            database, case, delivery.system, ordinary=True, fault=fault
        ) as (
            authority,
            current,
        ):
            await record_attempt_completion(
                authority,
                current,
                REQUEST,
                None,
                None,
                "agent",
                False,
                subgraph_claim=snapshot,
            )
    before = await loop.graph.capacity(database)
    async with closed_grant(
        database, case, delivery.system, ordinary=True, fault="not_started", seal=False
    ) as (
        authority,
        current,
    ):
        await record_attempt_completion(
            authority,
            current,
            None,
            None,
            None,
            "agent",
            False,
            subgraph_claim=snapshot,
        )
    after = await loop.graph.capacity(database)
    saved, _, events = await loop.graph.promotion.snapshot(database)

    assert before == ONE
    assert after == EMPTY
    assert saved["status"] == "cancelled"
    assert sum(row["kind"] == "attempt.cancelled" for row in events) == 1


@pytest.mark.asyncio
async def test_cancel_releases_top_level_grant_in_a_subgraph_run(
    database: Database,
) -> None:
    raw = loop_ir(2, "10m")
    del child(raw, "graph", "nodes", "after")["depends_on"]
    graph = await prepared_graph_case(database, raw, "loop", 2, subgraph_retries=True)
    loop = Loop(graph, database, {})
    assert await loop.step()
    assert await loop.step()
    case, delivery = await loop.start("after")
    snapshot = (await case.prepare(database)).snapshot

    cancelled = await loop.step(cancel=True)
    before = await graph.capacity(database)
    async with closed_grant(
        database, case, delivery.system, ordinary=True, fault="not_started", seal=False
    ) as (context, current):
        await record_attempt_completion(
            context, current, None, None, None, "agent", False, subgraph_claim=snapshot
        )
    after = await graph.capacity(database)

    assert cancelled
    assert before == ONE
    assert after == EMPTY
