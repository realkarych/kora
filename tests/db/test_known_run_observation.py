from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.attempt_capacity import RunRecovery, read_run_recovery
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
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import GRAPH, preparer
from tests.api.scheduler_claim_support import scheduler_claim_case
from tests.api.support import api_capture
from tests.api.test_scheduler_claim_lease_recovery import recover_lease
from tests.client.support import running_app
from tests.db.native_read_support import owned_reader
from tests.db.seed import START, Seeder
from tests.db.test_graph_physical_work import Allowance, select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.db.test_graph_run_observation import counts, follow_admission, wait_values
from tests.db.test_known_run_usage import assert_usage_rejected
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
        assert saved.outstanding
        assert saved.recovery == RunRecovery(0, ())
    assert not history.waiting.execution_reserved
    assert recovered.execution_reserved
    assert history.promoted.activity == RunActivity(counts(pending=3), 0, False)
    assert history.waiting.activity == RunActivity(
        counts(waiting=1, pending=2), 1, False
    )
    assert recovered.activity == RunActivity(counts(queued=1, pending=2), 0, True)


@pytest.mark.asyncio
async def test_known_run_recovery_after_claim_expiry(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    case = await scheduler_claim_case(
        database, preparer, api_capture, with_heartbeat=True
    )
    run_id = case.promotion.run_id
    namespace = case.promotion.scope.namespace_id
    async with running_app(case.app) as origin, KoraClient(origin, BEARER) as client:
        await client.register_worker(case.registration)
        grant = (await client.claim_worker(case.registration.name, case.request)).claim
        assert grant is not None
        claimed = await inspect_run(database, namespace, run_id)
        case.clock.advance(120)
        assert await recover_lease(case, grant.attempt_id)
        expired = await inspect_run(database, namespace, run_id)

    settings = database.settings
    await database.close()
    async with owned_reader(settings) as reopened:
        assert await inspect_run(reopened, namespace, run_id) == expired
    assert claimed.run_id == expired.run_id == run_id
    assert claimed.recovery == RunRecovery(0, ())
    assert expired.recovery == RunRecovery(1, (grant.attempt_id,))
    for saved in (claimed, expired):
        assert saved.execution_reserved
        assert saved.outstanding
        assert saved.activity.physical_work
        assert not saved.recovery_truncated


@pytest.mark.asyncio
async def test_known_run_distinguishes_occupancy_and_recovery(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        (selected,) = await select_runs(seed, namespace, 1)
        run_id = selected.run_id
        change = update(run).where(run.c.id == run_id)
        await writer.execute(change.values(status="pending"))
    pending = await inspect_run(database, namespace, run_id)
    assert pending.outstanding
    assert not pending.execution_reserved
    assert not pending.activity.physical_work
    async with database.transaction() as writer:
        await writer.execute(
            change.values(
                status="cancelled", target_key="held", target_held_since=START
            )
        )
    held = await inspect_run(database, namespace, run_id)
    assert held.outstanding
    assert not held.execution_reserved
    assert held.target_held_since == START
    assert not held.activity.physical_work
    async with database.transaction() as writer:
        await writer.execute(change.values(target_held_since=None))
        seed = Seeder(writer)
        body = await seed.node(run_id, "body@1.step", "cancelled", False)
        previous = await seed.attempt(body, "cancelled")
        latest = await seed.attempt(body, "succeeded", 2)
        await writer.execute(update(attempt).values(execution_state="stopped"))
        old = update(attempt).where(attempt.c.id == previous)
        await writer.execute(
            old.values(
                recovery_required=True, desired_state="cancel", cancel_cause="supersede"
            )
        )
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == body)
            .values(current_attempt_id=latest)
        )
    flagged = await inspect_run(database, namespace, run_id)
    assert flagged.recovery == RunRecovery(1, (previous,))
    assert not flagged.execution_reserved
    assert not flagged.outstanding
    assert flagged.target_held_since is None
    assert flagged.activity == RunActivity(counts(), 0, True)
    async with database.transaction() as writer:
        await writer.execute(old.values(status="finishing", recovery_required=False))
    reserved = await inspect_run(database, namespace, run_id)
    assert reserved.execution_reserved
    assert reserved.outstanding
    assert reserved.recovery == RunRecovery(0, ())


@pytest.mark.asyncio
async def test_known_run_samples_recovery_across_nodes(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        selected, sibling = await select_runs(seed, namespace, 2)
        (foreign,) = await select_runs(seed, await seed.namespace("foreign"), 1)
        for item in (sibling, foreign):
            await seed.attempt(await seed.node(item.run_id, "other"), "failed")
        await writer.execute(update(attempt).values(recovery_required=True))
        with await writer.execute(select(attempt).limit(1)) as result:
            template = dict(result.mappings().one())
        nodes = await seed.nodes(
            selected.run_id,
            [f"body@1.step{i:03}" for i in reversed(range(101))],
            "cancelled",
            False,
        )
        ids = [seed.new_id() for _ in range(206)]
        await writer.execute(
            insert(attempt),
            [
                template
                | {
                    "id": key,
                    "node_instance_id": nodes[index % 2],
                    "number": 103 - index // 2,
                    "execution_state": "stopped",
                }
                for index, key in enumerate(ids)
            ],
        )

    for size in (0, 1, 20, 21, len(ids)):
        async with database.transaction() as writer:
            await writer.execute(
                update(attempt)
                .where(attempt.c.node_instance_id.in_(nodes[:2]))
                .values(recovery_required=attempt.c.id.in_(ids[:size]))
            )
        async with snapshot(database) as (reader, budget):
            with executed_queries(reader) as queries:
                saved = await read_known_run_observation(
                    reader, namespace, selected.run_id, budget
                )
            reference = await read_run_recovery(reader, selected.run_id)
        assert saved is not None
        assert (
            saved.recovery
            == reference
            == RunRecovery(size, tuple(sorted(ids[:size])[:20]))
        )
        assert saved.recovery_truncated is (size > 20)
        assert saved.activity.physical_work is (size > 0)
        assert budget.remaining == 100_000 - 3 - len(nodes) - len(ids)
        assert sum("recovery_id" in sql for sql, _ in queries) == 5

    async with database.transaction() as writer:
        await writer.execute(
            update(attempt).where(attempt.c.id == ids[0]).values(id="invalid")
        )
    with pytest.raises(
        PhysicalWorkRejected, match="^invalid physical work source$"
    ) as refusal:
        await inspect_run(database, namespace, selected.run_id)
    assert refusal.value.__cause__ is refusal.value.__context__ is None
    async with snapshot(database) as (reader, budget):
        with executed_queries(reader) as queries:
            graph_runs = await read_graph_run_observations(
                reader, namespace, [selected], budget
            )
    assert graph_runs[selected.run_id].physical_work
    assert all("recovery_id" not in sql for sql, _ in queries)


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
    assert not observed[-1].execution_reserved
    assert not observed[-1].outstanding
    assert observed[-1].recovery == RunRecovery(0, ())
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
            await writer.exec_driver_sql(
                "UPDATE run SET target_held_since='infinity' WHERE id=$1", (run_id,)
            )
        await assert_rejected(database, namespace, run_id)
        async with database.transaction() as writer:
            await writer.execute(by_id.values(target_held_since=None))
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
            waiting = await seed.node(item.run_id, "child@1.root", "waiting", False)
            await writer.execute(
                insert(wait).values(**wait_values(seed, waiting), wake_at=START)
            )
            identity = await seed.attempt(
                await seed.node(item.run_id, "body"), "failed"
            )
            await writer.execute(update(attempt).values(recovery_required=True))
            await writer.execute(
                update(run).values(target_key="held", target_held_since=START)
            )
        original = await inspect_run(database, namespace, item.run_id)
        assert original.recovery == RunRecovery(1, (identity,))
        assert original.target_held_since == START
        assert original.waits.recheck_at == START
        for change in (
            "UPDATE wait SET wake_at=CAST(zeroblob(262144) AS TEXT)",
            "UPDATE wait SET wake_at=zeroblob(262144)",
            "UPDATE wait SET wake_at=CAST(X'FF' AS TEXT)",
            "UPDATE wait SET wake_at='2026-01-01T10:00:00.000000+01:00'",
            "UPDATE wait SET wake_at='2026-01-01T10:00:00+00:00'",
        ):
            async with database.transaction() as writer:
                await writer.exec_driver_sql(change)
            await assert_usage_rejected(database, namespace, item.run_id)
        async with database.transaction() as writer:
            await writer.execute(update(wait).values(wake_at=START))
        async with database.transaction() as writer:
            await writer.exec_driver_sql(
                "UPDATE run SET started_at=CAST(zeroblob(262144) AS TEXT), "
                "finished_at=zeroblob(262144), target_held_since=zeroblob(262144)"
            )
        async with snapshot(database) as (reader, _):
            row = await known_run_row(reader, namespace, item.run_id)
        assert row is not None
        assert row[4:8] == (None, False, None, False)
        assert row[-2:] == (None, False)
        await assert_rejected(database, namespace, item.run_id)
        async with database.transaction() as writer:
            await writer.execute(update(run).values(finished_at=None, started_at=None))
        await assert_rejected(database, namespace, item.run_id)
        async with database.transaction() as writer:
            await writer.execute(update(run).values(target_held_since=START))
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
        for change in (
            "UPDATE attempt SET recovery_required=2",
            "UPDATE attempt SET recovery_required=1, id=zeroblob(262144)",
        ):
            async with database.transaction() as writer:
                await writer.exec_driver_sql("PRAGMA ignore_check_constraints=ON")
                try:
                    await writer.exec_driver_sql(change)
                finally:
                    await writer.exec_driver_sql("PRAGMA ignore_check_constraints=OFF")
            with pytest.raises(
                PhysicalWorkRejected, match="^invalid physical work source$"
            ) as refusal:
                await inspect_run(database, namespace, item.run_id)
            assert refusal.value.__cause__ is refusal.value.__context__ is None
