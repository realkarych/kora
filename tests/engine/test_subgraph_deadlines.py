import pytest
from sqlalchemy import select

from kora.db.connection import Database
from kora.db.tables import (
    attempt,
)
from kora.engine.agent_completion import (
    record_attempt_completion,
)
from kora.engine.attempt_claims import ClaimOutcome
from kora.engine.expiry import observe_attempt_expiry
from kora.engine.expiry_context import ExpiryState
from kora.scheduler.loop import subgraph_tick
from tests.engine.graph_output_cases import child
from tests.engine.join_support import prepared_graph_case
from tests.engine.subgraph_support import Loop, loop_case, loop_ir
from tests.engine.test_agent_completion import closed_grant
from tests.engine.test_join_readiness import EMPTY, ONE


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False])
async def test_deadline_latched_at_equality_before_or_after_grant(
    database: Database, granted: bool
) -> None:
    loop = await loop_case(database, timeout="2s")
    assert await loop.step()
    assert await loop.step()
    case = await loop.queued("loop@1.seed")
    if granted:
        await loop.start("loop@1.seed")
    loop.graph.promotion.clock.advance(2)

    if granted:
        async with database.transaction() as writer:
            expired = (
                await observe_attempt_expiry(
                    await case.context(writer), case.binding.attempt_id
                )
                is ExpiryState.EXPIRED
            )
    else:
        expired = (await case.claim(database)).outcome is ClaimOutcome.EXPIRE
    loop.graph.promotion.clock.advance(-1)
    changed = await loop.step()
    _, rows, _ = await loop.graph.promotion.snapshot(database)
    capacity = await loop.graph.capacity(database)

    nodes = {row["node_path"]: row for row in rows}
    assert expired
    assert changed
    assert nodes["loop"]["status"] == "failed"
    assert nodes["loop"]["deadline_expired_at"] is not None
    assert nodes["loop@1.seed"]["status"] == "cancelled"
    assert capacity == (ONE if granted else EMPTY)


@pytest.mark.asyncio
async def test_tick_reconciles_earlier_body_attempt_timeout(database: Database) -> None:
    raw = loop_ir(2, "10m")
    child(raw, "graph", "subgraphs", "trial", "nodes", "seed")["limits"] = {
        "timeout": "1s"
    }
    graph = await prepared_graph_case(database, raw, "loop", 2, subgraph_retries=True)
    loop = Loop(graph, database, {})
    tick = subgraph_tick(loop.scheduler.admission, loop.read)
    assert await tick(lambda: False)
    assert await tick(lambda: False)
    case, delivery = await loop.start("loop@1.seed")
    snapshot = (await case.prepare(database)).snapshot
    case.clock.advance(1)

    expired = await tick(lambda: False)
    before = await graph.capacity(database)
    async with closed_grant(
        database, case, delivery.system, ordinary=True, fault="not_started", seal=False
    ) as (context, current):
        await record_attempt_completion(
            context, current, None, None, None, "agent", False, subgraph_claim=snapshot
        )
    after = await graph.capacity(database)
    _, rows, _ = await graph.promotion.snapshot(database)
    async with database.read_transaction() as reader:
        result = (
            await reader.execute(select(attempt.c.status, attempt.c.error_class))
        ).one()

    nodes = {row["node_path"]: row for row in rows}
    assert expired
    assert nodes["loop@1.seed"]["status"] == "failed"
    assert nodes["loop"]["deadline_expired_at"] is None
    assert before == ONE
    assert after == EMPTY
    assert tuple(result) == ("failed", "timeout")


@pytest.mark.asyncio
async def test_run_expiry_closes_ungranted_body_before_mark_retirement(
    database: Database,
) -> None:
    raw = loop_ir(2, "10m")
    child(raw, "runtime")["limits"] = {"timeout": "1s"}
    graph = await prepared_graph_case(database, raw, "loop", 2, subgraph_retries=True)
    loop = Loop(graph, database, {})
    assert await loop.step()
    assert await loop.step()
    graph.promotion.clock.advance(1)

    expired = await loop.step()
    tick = subgraph_tick(loop.scheduler.admission, loop.read)
    await tick(lambda: False)
    saved, rows, _ = await graph.promotion.snapshot(database)
    capacity = await graph.capacity(database)

    assert expired
    assert saved["status"] == "failed"
    assert not saved["needs_scheduling"]
    assert all(row["status"] == "cancelled" for row in rows)
    assert capacity == EMPTY
