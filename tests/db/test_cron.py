import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import insert, select

from kora.db.connection import Database
from kora.db.cron import DueCron, DueCronSweep
from kora.db.tables import trigger_binding
from tests.db.seed import START, Seeder


async def due_rows(database: Database) -> tuple[DueCron, DueCron]:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        other = await seed.namespace("other")
        first = DueCron(ns, await seed.graph(ns), seed.new_id(), 1, START)
        second = DueCron(other, await seed.graph(other), seed.new_id(), 2, START)
        for row in (first, second):
            await writer.execute(
                insert(trigger_binding).values(
                    id=row.binding_id,
                    graph_id=row.graph_id,
                    kind="cron",
                    spec={},
                    binding_revision=row.revision,
                    next_fire_at=row.fire_at,
                    **seed.stamps(),
                )
            )
        return first, second


@pytest.mark.asyncio
async def test_cron_discovery_does_not_starve_a_due_peer(database: Database) -> None:
    first, second = await due_rows(database)
    all_rows = DueCronSweep()
    scoped = DueCronSweep(second.namespace_id)

    async with database.read_transaction() as reader:
        early = await all_rows.next_due(reader, START - timedelta(microseconds=1))
        visits = [await all_rows.next_due(reader, START) for _ in range(4)]
        own = [await scoped.next_due(reader, START) for _ in range(2)]

    assert early is None
    assert visits == [first, second, None, first]
    assert own == [second, None]


@pytest.mark.asyncio
async def test_cron_cursor_requires_current_binding_and_rolls_back(
    database: Database,
) -> None:
    due, other = await due_rows(database)
    next_fire = START + timedelta(weeks=1)
    stale = (
        replace(due, revision=2),
        replace(due, namespace_id=other.namespace_id),
        replace(due, graph_id=other.graph_id),
        replace(due, fire_at=START - timedelta(weeks=1)),
    )

    async def abort() -> None:
        async with database.transaction() as writer:
            assert await due.advance(
                writer,
                event_id=due.binding_id,
                version_id=other.graph_id,
                next_fire=next_fire,
                now=START,
            )
            raise RuntimeError("abort")

    with pytest.raises(RuntimeError, match="abort"):
        await abort()
    async with database.transaction() as writer:
        applied = [
            await item.advance(
                writer,
                event_id=due.binding_id,
                version_id=due.graph_id,
                next_fire=next_fire,
                now=START,
            )
            for item in (*stale, due, due)
        ]
    async with database.read_transaction() as reader:
        current = await DueCronSweep(due.namespace_id).next_due(reader, next_fire)
        key = await reader.scalar(
            select(trigger_binding.c.last_fired_key).where(
                trigger_binding.c.id == due.binding_id
            )
        )

    assert applied == [False] * 4 + [True, False]
    assert current == replace(due, fire_at=next_fire)
    assert key == due.key(due.graph_id)


@pytest.mark.asyncio
async def test_restart_and_concurrent_ticks_consume_one_occurrence(
    database: Database,
) -> None:
    due, _ = await due_rows(database)
    next_fire = START + timedelta(weeks=1)
    async with database.transaction() as writer:
        version_id = await Seeder(writer).graph_version(due.graph_id)

    async def claim() -> bool:
        async with database.transaction() as writer:
            return await due.advance(
                writer,
                event_id=due.binding_id,
                version_id=version_id,
                next_fire=next_fire,
                now=START,
            )

    wins = await asyncio.gather(claim(), claim())
    restarted = Database(database.settings)
    try:
        async with restarted.read_transaction() as reader:
            sweep = DueCronSweep(due.namespace_id)
            current = await sweep.next_due(reader, START)
            future = await sweep.next_due(reader, next_fire)
    finally:
        await restarted.close()

    assert sum(wins) == 1
    assert current is None
    assert future == replace(due, fire_at=next_fire)
    assert due.key(version_id) == f"cron:{version_id}:2026-10-20 12:00:00+00:00"
    assert database.units_in_flight() == 0
