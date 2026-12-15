import pytest
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database, Dialect
from kora.db.graph_physical_queries import RunningRun
from kora.db.graph_physical_work import PhysicalWorkLimit, PhysicalWorkRejected
from kora.db.known_run_observation import (
    KnownRunObservation,
    KnownRunUsage,
    read_known_run_observation,
    read_known_run_usage,
)
from kora.db.reads import execution_run_usage, namespace_outstanding_usage
from kora.db.run_scope_usage import read_checked_scope_usage
from kora.db.tables import attempt, node_instance, run, wait
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture
from tests.db.seed import START, Seeder
from tests.db.test_graph_physical_work import Allowance, select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.db.test_graph_run_observation import follow_admission

__all__ = ["api_capture", "preparer"]


async def observe(
    reader: AsyncConnection, namespace: str, selected: RunningRun, budget: Allowance
) -> KnownRunUsage:
    usage = await read_known_run_usage(reader, namespace, selected.run_id, budget)
    assert usage is not None
    assert usage.namespace_outstanding_used == await namespace_outstanding_usage(
        reader, namespace
    )
    assert usage.graph_execution_runs_used == await execution_run_usage(
        reader, selected.graph_id
    )
    assert usage.observation.waits.recheck_at == await reader.scalar(
        select(wait.c.wake_at)
        .join(node_instance)
        .where(
            node_instance.c.run_id == selected.run_id,
            node_instance.c.status == "waiting",
            wait.c.kind == "admission",
            wait.c.status == "open",
            wait.c.wake_at.is_not(None),
        )
        .order_by(wait.c.wake_at)
        .limit(1)
    )
    return usage


@pytest.mark.asyncio
async def test_waiting_run_shares_execution_usage_across_versions(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    history = await follow_admission(database, preparer, api_capture, observe)
    waiting = history.waiting
    assert waiting == history.before == history.held
    assert waiting.observation.version_number == history.number
    assert not waiting.observation.execution_reserved
    assert waiting.graph_execution_runs_used == 1
    assert waiting.namespace_outstanding_used == 2
    assert waiting.observation.waits.counts["admission"] == 1
    assert waiting.observation.waits.recheck_at is not None
    for clear in (history.promoted, history.queued):
        assert not any(clear.observation.waits.counts.values())
        assert clear.observation.waits.recheck_at is None
    assert history.queued.observation.execution_reserved
    assert history.queued.observation.version_id == history.run.version_id


@pytest.mark.asyncio
async def test_usage_counts_distinct_runs_and_graphs(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        first, second = await select_runs(seed, namespace, 2)
        (third,) = await select_runs(seed, namespace, 1, "other")
        (outside,) = await select_runs(seed, namespace, 1, "outside")
        (foreign,) = await select_runs(seed, await seed.namespace("foreign"), 1)
        await seed.attempt(await seed.node(foreign.run_id, "job"))
        version = await seed.graph_version(first.graph_id, 2)
        nested = await seed.run(namespace, first.graph_id, version, "succeeded")
        body = await seed.node(nested, "body@1.step", "cancelled", False)
        await seed.attempt(body, "finishing")
        await seed.attempt(body, "succeeded", 2)
        await seed.attempt(await seed.node(nested, "other"), "created")
        await seed.attempt(await seed.node(first.run_id, "job"))
        await writer.execute(
            update(run).where(run.c.id == second.run_id).values(status="pending")
        )
        uncertain = await seed.run(
            namespace, third.graph_id, third.version_id, "failed"
        )
        await seed.attempt(await seed.node(uncertain, "failed"), "failed")
        stopped = await seed.run(
            namespace, third.graph_id, third.version_id, "cancelled"
        )
        retained = await seed.attempt(await seed.node(stopped, "held"), "cancelled")
        await writer.execute(
            update(attempt)
            .where(attempt.c.id == retained)
            .values(execution_state="stopped", recovery_required=True)
        )
        holder = await seed.run(
            namespace,
            third.graph_id,
            third.version_id,
            "failed",
            target_key="held",
            target_held_since=START,
        )
        await seed.run(
            namespace, third.graph_id, third.version_id, "failed", target_key="released"
        )
        done = await seed.run(
            namespace, outside.graph_id, outside.version_id, "succeeded"
        )
        await seed.attempt(await seed.node(done, "unresolved"), "submitted")
        await seed.attempt(await seed.node(outside.run_id, "unused"))

    async with snapshot(database) as (reader, budget):
        selected: list[KnownRunObservation] = []
        for item in (first, second, third):
            saved = await read_known_run_observation(
                reader, namespace, item.run_id, budget
            )
            assert saved is not None
            selected.append(saved)
        before = budget.remaining
        with executed_queries(reader) as queries:
            usage = await read_checked_scope_usage(reader, selected, budget)
        assert (
            usage.namespace_outstanding_used
            == await namespace_outstanding_usage(reader, namespace)
            == 7
        )
        assert usage.graph_execution_runs_used == {first.graph_id: 2, third.graph_id: 0}
        for graph_id, used in usage.graph_execution_runs_used.items():
            assert used == await execution_run_usage(reader, graph_id)
        assert sum("r.id NOT IN" in sql for sql, _ in queries) == 1
        assert before - budget.remaining == 7 * 3 + 5 + 6
        held = await read_known_run_usage(reader, namespace, holder, budget)
        assert held
        assert held.observation.outstanding
        assert not held.observation.execution_reserved
        for key in (stopped, uncertain):
            value = await read_known_run_usage(reader, namespace, key, budget)
            assert value
            assert not value.observation.outstanding
        for invalid in ([], [selected[0]] * 2):
            with pytest.raises(PhysicalWorkRejected):
                await read_checked_scope_usage(reader, invalid, budget)
        with pytest.raises(PhysicalWorkLimit):
            await read_checked_scope_usage(reader, [selected[0]] * 101, budget)


@pytest.mark.asyncio
async def test_usage_keeps_pre_commit_sibling_and_owner(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        selected, sibling = await select_runs(seed, namespace, 2)
        await seed.attempt(await seed.node(sibling.run_id, "child"))
    async with snapshot(database) as (reader, budget):
        before = await observe(reader, namespace, selected, budget)
        async with database.transaction() as writer:
            await writer.execute(update(attempt).values(status="failed"))
            await writer.execute(update(run).values(status="failed"))
        assert before == await observe(reader, namespace, selected, budget)
    async with snapshot(database) as (reader, budget):
        after = await observe(reader, namespace, selected, budget)
    assert (before.namespace_outstanding_used, before.graph_execution_runs_used) == (
        2,
        1,
    )
    assert (after.namespace_outstanding_used, after.graph_execution_runs_used) == (0, 0)


@pytest.mark.asyncio
async def test_usage_scope_and_required_sources(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        selected, sibling = await select_runs(seed, namespace, 2)
        other = await seed.namespace("other")
        (foreign,) = await select_runs(seed, other, 1)
        missing = seed.new_id()
        await seed.attempt(await seed.node(sibling.run_id, "node"))
    async with snapshot(database) as (reader, budget):
        for key in (foreign.run_id, missing):
            with executed_queries(reader) as queries:
                assert (
                    await read_known_run_usage(reader, namespace, key, budget) is None
                )
            assert len(queries) == 1
        left = await read_known_run_observation(
            reader, namespace, selected.run_id, budget
        )
        right = await read_known_run_observation(reader, other, foreign.run_id, budget)
        assert left
        assert right
        with pytest.raises(PhysicalWorkRejected):
            await read_checked_scope_usage(reader, [left, right], budget)
    by_id = update(run).where(run.c.id == sibling.run_id)
    by_selected = update(run).where(run.c.id == selected.run_id)
    for change, restore in (
        (
            by_id.values(
                graph_id=foreign.graph_id, graph_version_id=foreign.version_id
            ),
            by_id.values(
                graph_id=sibling.graph_id, graph_version_id=sibling.version_id
            ),
        ),
        (
            by_id.values(graph_version_id=foreign.version_id),
            by_id.values(graph_version_id=sibling.version_id),
        ),
        (by_id.values(status="invalid"), by_id.values(status="running")),
        (by_selected.values(status="invalid"), by_selected.values(status="running")),
        (
            update(attempt).values(status="invalid"),
            update(attempt).values(status="running"),
        ),
        (update(attempt).values(number=0), update(attempt).values(number=1)),
    ):
        async with database.transaction() as writer:
            await writer.execute(change)
        await assert_usage_rejected(database, namespace, selected.run_id)
        async with database.transaction() as writer:
            await writer.execute(restore)
    async with database.transaction() as writer:
        if database.dialect is Dialect.POSTGRESQL:
            await writer.exec_driver_sql(
                "UPDATE run SET target_held_since='infinity' WHERE id=$1",
                (sibling.run_id,),
            )
        else:
            await writer.exec_driver_sql(
                "UPDATE run SET target_held_since=zeroblob(262144) WHERE id=?",
                (sibling.run_id,),
            )
    await assert_usage_rejected(database, namespace, selected.run_id)


async def assert_usage_rejected(database: Database, namespace: str, key: str) -> None:
    async with snapshot(database) as (reader, budget):
        with pytest.raises(
            PhysicalWorkRejected, match="^invalid physical work source$"
        ) as refusal:
            await read_known_run_usage(reader, namespace, key, budget)
        assert refusal.value.__cause__ is refusal.value.__context__ is None


@pytest.mark.asyncio
async def test_usage_freezes_selection(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        (checked,) = await select_runs(seed, namespace, 1)
        other = await seed.namespace("other")
        (foreign,) = await select_runs(seed, other, 1)
        await writer.execute(
            update(run).where(run.c.id == checked.run_id).values(status="failed")
        )
    async with snapshot(database) as (reader, budget):
        left = await read_known_run_observation(
            reader, namespace, checked.run_id, budget
        )
        right = await read_known_run_observation(reader, other, foreign.run_id, budget)
        assert left is not None
        assert right is not None
        selection = [left]

        def reuse(conn: object, cursor: object, sql: str, *args: object) -> None:
            if "r.id NOT IN" in sql:
                selection[0] = right

        event.listen(reader.sync_connection, "after_cursor_execute", reuse)
        try:
            actual = await read_checked_scope_usage(reader, selection, budget)
        finally:
            event.remove(reader.sync_connection, "after_cursor_execute", reuse)
    assert selection == [right]
    assert actual.graph_execution_runs_used == {checked.graph_id: 0}
    assert actual.namespace_outstanding_used == 0
