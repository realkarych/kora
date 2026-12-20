from dataclasses import replace

import pytest
from sqlalchemy import select

from kora.db.connection import Database
from kora.db.tables import (
    attempt,
    attempt_dispatcher,
)
from kora.scheduler.loop import subgraph_tick
from tests.engine.subgraph_support import first_iteration, loop_case
from tests.engine.test_join_readiness import ONE


@pytest.mark.asyncio
async def test_replay_and_crash_recovery_in_second_iteration(
    database: Database,
) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)
    for _ in range(3):
        assert await loop.step()
    case, delivery = await loop.start("loop@2.find")
    await database.close()
    reopened = Database(database.settings)
    try:
        loop = replace(loop, database=reopened)
        promotion = loop.graph.promotion
        owner = loop.scheduler.admission
        tick = subgraph_tick(owner, loop.read, page_size=2)

        replay = await case.replay(reopened)
        async with reopened.read_transaction() as reader:
            lease = await reader.scalar(
                select(attempt.c.lease_until).where(
                    attempt.c.id == case.binding.attempt_id
                )
            )
        assert lease is not None
        promotion.clock.moment = lease
        await tick.recover(lambda: False)
        await tick.recover(lambda: False)
        changed = await tick(lambda: False)
        _, rows, events = await promotion.snapshot(reopened)
        capacity = await loop.graph.capacity(reopened)
        async with reopened.read_transaction() as reader:
            grants = (
                await reader.execute(
                    select(attempt_dispatcher.c.id).where(
                        attempt_dispatcher.c.attempt_id == case.binding.attempt_id
                    )
                )
            ).all()
            physical = (
                await reader.execute(
                    select(
                        attempt.c.lease_owner,
                        attempt.c.recovery_required,
                        attempt.c.execution_state,
                    ).where(attempt.c.id == case.binding.attempt_id)
                )
            ).one()
    finally:
        await reopened.close()

    assert replay.delivery is not None
    assert replay.delivery.encode() == delivery.encode()
    assert not changed
    assert tuple(physical) == (None, True, "unknown")
    assert len(grants) == 1
    assert capacity == ONE
    assert sum(row["kind"] == "attempt.recovery_required" for row in events) == 1
    assert sum(row["node_path"] == "loop@2.find" for row in rows) == 1
    assert not any(str(row["node_path"]).startswith("loop@3.") for row in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_poll_after_worker_crash_only_grants_recovery(
    database: Database, cancel: bool
) -> None:
    loop = await loop_case(database)
    assert await loop.step()
    assert await loop.step()
    case = await loop.queued("loop@1.seed")
    first = await case.poller(database).poll(case.query, case.principal)
    assert first is not None
    if cancel:
        assert await loop.step(cancel=True)
    case.clock.advance(120)
    fresh = case.query.model_copy(update={"claim_id": "recovery"})

    poller = case.poller(database)
    for _ in range(3):
        recovered = await poller.poll(fresh, case.principal)
        if recovered is not None:
            break
    else:
        pytest.fail("No recovery grant after cursor wrap and grant history maintenance")
    replay = await poller.replay(fresh, case.principal)
    capacity = await loop.graph.capacity(database)

    assert first.system.mode == "execute"
    assert recovered is not None
    assert recovered.system.attempt_id == first.system.attempt_id
    assert recovered.system.lease_epoch == first.system.lease_epoch + 1
    assert recovered.system.mode == "recover"
    assert recovered.encode() == replay.encode()
    assert capacity == ONE
