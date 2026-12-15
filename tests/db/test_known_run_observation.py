from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database, Dialect
from kora.db.graph_physical_queries import RunningRun
from kora.db.graph_physical_work import PhysicalWorkRejected
from kora.db.graph_run_observation import RunActivity, read_graph_run_observations
from kora.db.known_run_observation import (
    KnownRunObservation,
    read_known_run_observation,
)
from kora.db.known_run_queries import known_run_row
from kora.db.migrations import upgrade_database
from kora.db.tables import attempt, graph, graph_version, node_instance, run, wait
from tests.api.deployment_cases import GRAPH, preparer
from tests.api.support import api_capture
from tests.db.native_read_support import owned_reader
from tests.db.seed import Seeder
from tests.db.test_graph_physical_work import Allowance, select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.db.test_graph_run_observation import counts, follow_admission, wait_values
from tests.support.databases import encoded_sqlite_settings

__all__ = ["api_capture", "preparer"]


async def inspect_run(
    database: Database, namespace: str, run_id: str
) -> KnownRunObservation:
    async with snapshot(database) as (reader, budget):
        observed = await read_known_run_observation(reader, namespace, run_id, budget)
    assert observed is not None
    return observed


@pytest.mark.asyncio
async def test_known_run_survives_redeploy_and_restart(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async def observe(
        reader: AsyncConnection, namespace: str, selected: RunningRun, budget: Allowance
    ) -> KnownRunObservation:
        saved = await read_known_run_observation(
            reader, namespace, selected.run_id, budget
        )
        assert saved is not None
        return saved

    history = await follow_admission(database, preparer, api_capture, observe)
    settings = database.settings
    await database.close()
    async with owned_reader(settings) as reopened:
        recovered = await inspect_run(reopened, history.namespace, history.run.run_id)

    assert recovered == history.queued
    assert history.waiting == history.before == history.held
    for saved in (history.promoted, history.waiting, recovered):
        assert saved.run_id == history.run.run_id
        assert saved.graph_name == GRAPH
        assert saved.graph_id == history.run.graph_id
        assert saved.version_id == history.run.version_id
        assert saved.version_number == history.number
        assert saved.created_at == history.promoted.created_at
        assert saved.started_at == history.promoted.started_at
        assert saved.status == "running"
        assert saved.finished_at is None
    assert history.promoted.activity == RunActivity(counts(pending=3), 0, False)
    assert history.waiting.activity == RunActivity(
        counts(waiting=1, pending=2), 1, False
    )
    assert recovered.activity == RunActivity(counts(queued=1, pending=2), 0, True)


@pytest.mark.asyncio
async def test_known_run_lifecycle_and_physical_work(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        statuses = ("pending", "running", "succeeded", "failed", "cancelled")
        selected = await select_runs(seed, namespace, len(statuses))
        created = datetime(1, 1, 1, tzinfo=UTC)
        start = created + timedelta(microseconds=1)
        finish = datetime.max.replace(tzinfo=UTC)
        await writer.execute(update(graph_version).values(status="retired"))
        for item, status in zip(selected, statuses, strict=True):
            await writer.execute(
                update(run)
                .where(run.c.id == item.run_id)
                .values(
                    status=status,
                    created_at=created,
                    started_at=None if status == "pending" else start,
                    finished_at=None if status in ("running", "pending") else finish,
                )
            )
        cancelled = selected[-1]
        for state in counts():
            await seed.node(cancelled.run_id, state, state)
        body = await seed.node(cancelled.run_id, "body@1.child", "cancelled", False)
        historical = await seed.attempt(body, "cancelled")
        current = await seed.attempt(body, "cancelled", 2)
        await writer.execute(
            update(attempt)
            .where(attempt.c.id == current)
            .values(execution_state="stopped")
        )
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == body)
            .values(current_attempt_id=current)
        )

    observed = [
        await inspect_run(database, namespace, item.run_id) for item in selected
    ]
    async with snapshot(database) as (reader, budget):
        for item in (selected[0], *selected[2:]):
            with pytest.raises(PhysicalWorkRejected):
                await read_graph_run_observations(reader, namespace, [item], budget)
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt)
            .where(attempt.c.id == historical)
            .values(execution_state="stopped")
        )
    settled = await inspect_run(database, namespace, cancelled.run_id)

    assert tuple(item.status for item in observed) == statuses
    assert all(item.created_at == created for item in observed)
    assert [item.started_at for item in observed] == [None, start, start, start, start]
    assert [item.finished_at for item in observed] == [
        None,
        None,
        finish,
        finish,
        finish,
    ]
    assert observed[0].activity == RunActivity(counts(), 0, False)
    assert observed[-1].activity == RunActivity(dict.fromkeys(counts(), 1), 0, True)
    assert not settled.activity.physical_work


async def assert_rejected(database: Database, namespace: str, run_id: str) -> None:
    async with snapshot(database) as (reader, budget):
        with (
            executed_queries(reader) as queries,
            pytest.raises(
                PhysicalWorkRejected, match="^invalid physical work source$"
            ) as refusal,
        ):
            await read_known_run_observation(reader, namespace, run_id, budget)
        assert refusal.value.__cause__ is refusal.value.__context__ is None
        assert all("node_instance" not in sql for sql, _ in queries)


@pytest.mark.asyncio
async def test_known_run_scope_and_corrupt_sources(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        (selected,) = await select_runs(seed, namespace, 1)
        other = await seed.namespace("foreign")
        (foreign,) = await select_runs(seed, other, 1)
        unknown = seed.new_id()
        node = await seed.node(selected.run_id, "waiting", "waiting")
        await writer.execute(insert(wait).values(**wait_values(seed, node)))
    run_id = selected.run_id
    by_id = update(run).where(run.c.id == run_id)
    by_graph = update(graph).where(graph.c.id == selected.graph_id)
    by_version = update(graph_version).where(graph_version.c.id == selected.version_id)

    for missing in (unknown, foreign.run_id):
        async with snapshot(database) as (reader, budget):
            with executed_queries(reader) as queries:
                result = await read_known_run_observation(
                    reader, namespace, missing, budget
                )
            assert result is None
            assert len(queries) == 1
            assert budget.remaining == 99_997
    for change, restore in (
        (
            by_id.values(
                graph_id=foreign.graph_id, graph_version_id=foreign.version_id
            ),
            by_id.values(
                graph_id=selected.graph_id, graph_version_id=selected.version_id
            ),
        ),
        (
            by_id.values(graph_version_id=foreign.version_id),
            by_id.values(graph_version_id=selected.version_id),
        ),
        (by_graph.values(name="private input"), by_graph.values(name="selected")),
        (by_id.values(status="invalid"), by_id.values(status="running")),
        (by_version.values(number=0), by_version.values(number=1)),
    ):
        async with database.transaction() as writer:
            await writer.execute(change)
        await assert_rejected(database, namespace, run_id)
        async with database.transaction() as writer:
            await writer.execute(restore)
    if database.dialect is Dialect.POSTGRESQL:
        for value in ("infinity", "-infinity", "10000-01-01", "0001-01-01 BC"):
            async with database.transaction() as writer:
                await writer.exec_driver_sql(
                    "UPDATE run SET started_at = CAST($1::text AS timestamptz) "
                    "WHERE id = $2",
                    (value, run_id),
                )
            await assert_rejected(database, namespace, run_id)
        async with database.transaction() as writer:
            await writer.execute(by_id.values(started_at=None))
    async with database.transaction() as writer:
        await writer.execute(
            insert(wait).values(**wait_values(Seeder(writer), node, "timer"))
        )

    with pytest.raises(PhysicalWorkRejected, match="^invalid physical work source$"):
        await inspect_run(database, namespace, run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
async def test_known_run_sqlite_scalar_bounds(tmp_path: Path, encoding: str) -> None:
    settings = encoded_sqlite_settings(tmp_path / "known.db", encoding)
    await upgrade_database(settings)
    async with owned_reader(settings) as database:
        async with database.transaction() as writer:
            seed = Seeder(writer)
            namespace = await seed.namespace()
            (item,) = await select_runs(seed, namespace, 1)
        original = await inspect_run(database, namespace, item.run_id)
        async with database.transaction() as writer:
            await writer.exec_driver_sql(
                "UPDATE run SET started_at=CAST(zeroblob(262144) AS TEXT), "
                "finished_at=zeroblob(262144)"
            )
        async with snapshot(database) as (reader, _):
            row = await known_run_row(reader, namespace, item.run_id)
        assert row is not None
        assert row[4:8] == (None, False, None, False)
        await assert_rejected(database, namespace, item.run_id)
        async with database.transaction() as writer:
            await writer.execute(update(run).values(finished_at=None))
        for change in (
            "UPDATE run SET started_at='2026-01-01T10:00:00+00:00'",
            "UPDATE run SET started_at=CAST(X'FF' AS TEXT)",
            "UPDATE run SET started_at='2026-01-01T10:00:00.000000+01:00'",
        ):
            async with database.transaction() as writer:
                await writer.exec_driver_sql(change)
            await assert_rejected(database, namespace, item.run_id)
        async with database.transaction() as writer:
            await writer.execute(update(run).values(started_at=None))

        assert await inspect_run(database, namespace, item.run_id) == original
