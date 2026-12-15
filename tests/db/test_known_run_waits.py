from datetime import timedelta

import pytest
from sqlalchemy import insert, update

from kora.db.connection import Database, Dialect
from kora.db.graph_run_observation import read_graph_run_observations
from kora.db.known_run_observation import read_known_run_usage
from kora.db.tables import node_instance, wait
from kora.engine.admission_wait import AdmissionWaitState
from tests.db.seed import START, Seeder
from tests.db.test_graph_physical_work import select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.db.test_graph_run_observation import wait_values
from tests.db.test_known_run_observation import inspect_run
from tests.db.test_known_run_usage import assert_usage_rejected
from tests.engine.admission_wait_support import INTERVAL, admission_case

EMPTY = {
    "admission": 0,
    "approval": 0,
    "event": 0,
    "poll": 0,
    "retry_backoff": 0,
    "timer": 0,
}


@pytest.mark.asyncio
async def test_known_run_waits_follow_scheduler(database: Database) -> None:
    case = await admission_case(database)
    namespace = case.promotion.scope.namespace_id
    key = case.promotion.run_id
    assert (await inspect_run(database, namespace, key)).waits.counts == EMPTY
    async with database.transaction() as writer:
        assert (
            await case.apply(await case.context(writer)) is AdmissionWaitState.CREATED
        )
    [initial] = await case.saved_waits(database)
    async with snapshot(database) as (reader, budget):
        before = await read_known_run_usage(reader, namespace, key, budget)
        assert before is not None
        assert (
            before.observation.waits.recheck_at
            == initial["wake_at"]
            == START + INTERVAL
        )
        case.promotion.clock.advance(1)
        async with database.transaction() as writer:
            state = await case.apply(await case.context(writer), str(initial["id"]))
            assert state is AdmissionWaitState.REFRESHED
        assert await read_known_run_usage(reader, namespace, key, budget) == before
    [refreshed] = await case.saved_waits(database)
    assert initial["id"] == refreshed["id"]
    current = await inspect_run(database, namespace, key)
    assert current.version_id == before.observation.version_id
    assert (
        current.waits.counts
        == before.observation.waits.counts
        == EMPTY | {"admission": 1}
    )
    assert current.waits.recheck_at == refreshed["wake_at"] == START + 2 * INTERVAL
    case.promotion.clock.advance(9)
    async with database.transaction() as writer:
        state = await case.apply(await case.context(writer), str(initial["id"]))
        assert state is AdmissionWaitState.EXPIRED
    [cancelled] = await case.saved_waits(database)
    assert cancelled["status"] == "cancelled"
    assert cancelled["wake_at"] == refreshed["wake_at"]
    expired = await inspect_run(database, namespace, key)
    assert expired.waits.counts == EMPTY
    assert expired.waits.recheck_at is None


@pytest.mark.asyncio
async def test_known_run_waits_current_activation(database: Database) -> None:
    due = START - timedelta(microseconds=1)
    earlier = due - timedelta(days=1)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        selected, sibling = await select_runs(seed, namespace, 2)
        other = await seed.namespace("other")
        (foreign,) = await select_runs(seed, other, 1)
        key = selected.run_id
        top = await seed.node(key, "root", "waiting")
        previous = await seed.node(key, "loop@1.step", "cancelled", False)
        current = await seed.node(key, "loop@2.step", "waiting", False)
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == current)
            .values(subgraph_attempt=2)
        )
        preserved = await seed.node(key, "items[1]@1.work", "waiting", False)
        rearmed = await seed.node(key, "items[2]@1.work", "waiting", False)
        expired = await seed.node(key, "waiting_for_clear", "waiting")
        for node, state in (
            (previous, "cancelled"),
            (expired, "expired"),
            (rearmed, "satisfied"),
        ):
            await writer.execute(
                insert(wait).values(
                    **wait_values(seed, node, status=state), wake_at=earlier
                )
            )
        for run in (sibling, foreign):
            outside = await seed.node(run.run_id, "root", "waiting")
            await writer.execute(
                insert(wait).values(**wait_values(seed, outside), wake_at=earlier)
            )
        for kind in ("approval", "event", "poll", "retry_backoff", "timer"):
            child = await seed.node(key, f"other@1.{kind}", "waiting", False)
            await writer.execute(
                insert(wait).values(**wait_values(seed, child, kind), wake_at=earlier)
            )
        for node, wake in (
            (top, None),
            (current, due),
            (preserved, due),
            (rearmed, START),
        ):
            await writer.execute(
                insert(wait).values(**wait_values(seed, node), wake_at=wake)
            )
    async with snapshot(database) as (reader, budget):
        with executed_queries(reader) as queries:
            assert await read_known_run_usage(reader, other, key, budget) is None
        assert not any("wait" in sql for sql, _ in queries)
        saved = await read_known_run_usage(reader, namespace, key, budget)
        assert saved is not None
        facts = saved.observation.waits
        assert facts.counts == {kind: 1 for kind in EMPTY} | {"admission": 4}
        assert facts.recheck_at == due
        assert saved.observation.activity.admission_waits == 1
        with executed_queries(reader) as catalogue:
            views = await read_graph_run_observations(
                reader, namespace, [selected], budget
            )
        assert views[key].admission_waits == 1
        assert all("wake_at" not in sql for sql, _ in catalogue)
    async with database.transaction() as writer:
        await writer.execute(
            update(wait)
            .where(wait.c.node_instance_id.in_([current, preserved, rearmed]))
            .values(status="cancelled")
        )
    unscheduled = await inspect_run(database, namespace, key)
    assert unscheduled.waits.counts["admission"] == 1
    assert unscheduled.waits.recheck_at is None
    async with database.transaction() as writer:
        await writer.execute(update(wait).values(status="cancelled"))
    closed = await inspect_run(database, namespace, key)
    assert closed.waits.counts == EMPTY
    assert closed.waits.recheck_at is None


@pytest.mark.asyncio
async def test_known_run_waits_refuse_invalid_facts(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        (selected,) = await select_runs(seed, namespace, 1)
        key = selected.run_id
        node = await seed.node(key, "loop@1.step", "waiting", False)
        attempt = await seed.attempt(node, "failed")
        await writer.execute(
            insert(wait).values(**wait_values(seed, node), wake_at=START)
        )
        await writer.execute(insert(wait).values(**wait_values(seed, node, "event")))
    await assert_usage_rejected(database, namespace, key)
    async with database.transaction() as writer:
        await writer.execute(
            update(wait).where(wait.c.kind == "event").values(status="cancelled")
        )
        await writer.execute(
            update(wait).where(wait.c.kind == "admission").values(attempt_id=attempt)
        )
    await assert_usage_rejected(database, namespace, key)
    change = update(wait).where(wait.c.status == "open")
    async with database.transaction() as writer:
        await writer.execute(change.values(kind="unknown", attempt_id=None))
    await assert_usage_rejected(database, namespace, key)
    async with database.transaction() as writer:
        await writer.execute(change.values(kind="admission"))
        await writer.execute(update(node_instance).values(status="unknown"))
    await assert_usage_rejected(database, namespace, key)
    async with database.transaction() as writer:
        await writer.execute(update(node_instance).values(status="waiting"))
        if database.dialect is Dialect.SQLITE:
            await writer.exec_driver_sql("UPDATE wait SET wake_at=zeroblob(262144)")
        else:
            await writer.exec_driver_sql(
                "UPDATE wait SET wake_at='10000-01-01 00:00:00+00'"
            )
    await assert_usage_rejected(database, namespace, key)
    async with snapshot(database) as (reader, budget):
        summary = await read_graph_run_observations(
            reader, namespace, [selected], budget
        )
        assert summary[key].admission_waits == 0
