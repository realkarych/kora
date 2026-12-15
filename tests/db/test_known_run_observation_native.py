import asyncio

import pytest
from sqlalchemy import Result, event, insert, select, update

from kora.db.attempt_capacity import RunRecovery
from kora.db.connection import Database, Dialect
from kora.db.graph_physical_work import PhysicalWorkLimit, PhysicalWorkRejected
from kora.db.graph_run_observation import RunActivity
from kora.db.known_run_observation import read_known_run_observation
from kora.db.tables import attempt, node_instance, run, wait
from tests.db.closing import ConnectionLedger
from tests.db.native_read_support import owned_reader
from tests.db.seed import START, Seeder
from tests.db.test_graph_physical_lifetime import exercise_release
from tests.db.test_graph_physical_native import (
    grow_unrelated,
    populate,
    postgres_work,
    sqlite_work,
)
from tests.db.test_graph_physical_work import select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.db.test_graph_run_observation import counts, wait_values
from tests.db.test_known_run_observation import inspect_run


@pytest.mark.asyncio
async def test_known_run_snapshot_and_plans(database: Database) -> None:
    namespace, selected, node = await populate(database)
    run_id = selected[0].run_id
    await grow_unrelated(database, namespace)
    selected_run = update(run).where(run.c.id == run_id)
    selected_node = update(node_instance).where(node_instance.c.id == node)
    selected_attempt = update(attempt).where(attempt.c.node_instance_id == node)
    async with database.transaction() as writer:
        wide = {"private": "x" * 262144}
        await writer.execute(
            selected_run.values(
                params=wide,
                limits=wide,
                retention=wide,
                trigger=wide,
                target_key="held",
                target_held_since=START,
            )
        )
        await writer.execute(selected_node.values(status="queued"))
        with await writer.execute(
            selected_attempt.values(recovery_required=True, recovery=wide).returning(
                attempt.c.id
            )
        ) as result:
            identity = str(result.scalar_one())

    async with snapshot(database) as (reader, budget):
        with executed_queries(reader) as captured:
            original = await read_known_run_observation(
                reader, namespace, run_id, budget
            )
        async with database.transaction() as writer:
            await writer.execute(
                selected_run.values(status="failed", target_held_since=None)
            )
            await writer.execute(selected_node.values(status="failed"))
            await writer.execute(
                selected_attempt.values(
                    status="failed",
                    execution_state="stopped",
                    recovery_required=False,
                    recovery=None,
                )
            )
        held = await read_known_run_observation(reader, namespace, run_id, budget)
    fresh = await inspect_run(database, namespace, run_id)

    assert original is not None
    assert held == original
    assert original.status == "running"
    assert original.activity == RunActivity(counts(queued=1), 0, True)
    assert original.target_held_since == START
    assert original.execution_reserved
    assert original.outstanding
    assert original.recovery == RunRecovery(1, (identity,))
    assert fresh.status == "failed"
    assert fresh.activity == RunActivity(counts(failed=1), 0, False)
    assert fresh.target_held_since is None
    assert not fresh.execution_reserved
    assert not fresh.outstanding
    assert fresh.recovery == RunRecovery(0, ())
    assert budget.remaining == 99_990
    queries = [(sql, args) for sql, args in captured if sql != "PRAGMA encoding"]
    assert len(queries) == 3
    assert all(
        column not in sql
        for sql, _ in queries
        for column in (
            "params",
            "projection",
            "trigger",
            "limits",
            "retention",
            "v.ir",
            "execution_contract",
            "consumed_versions",
            "handle",
            "execution_request",
        )
    )
    async with database.read_transaction() as reader:
        if database.dialect is Dialect.SQLITE:
            await sqlite_work(reader, queries)
        else:
            for generic in (False, True):
                await postgres_work(reader, queries, generic, grown=True)


@pytest.mark.asyncio
async def test_known_run_budget_and_release(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        (item,) = await select_runs(seed, namespace, 1)
        node = await seed.node(item.run_id, "root", "waiting")
        await writer.execute(insert(wait).values(**wait_values(seed, node)))
        identity = await seed.attempt(node, "created")
        await writer.execute(update(attempt).values(recovery_required=True))
        missing = seed.new_id()
    results: list[Result[object]] = []

    def capture_result(
        conn: object,
        clauseelement: object,
        multiparams: object,
        params: object,
        execution_options: object,
        result: Result[object],
    ) -> None:
        results.append(result)

    async with owned_reader(database.settings) as owner:
        ledger = ConnectionLedger(owner)
        async with snapshot(owner, 10) as (reader, budget):
            event.listen(reader.sync_connection, "after_execute", capture_result)
            try:
                assert (
                    await read_known_run_observation(reader, namespace, missing, budget)
                    is None
                )
                assert budget.remaining == 7
                saved = await read_known_run_observation(
                    reader, namespace, item.run_id, budget
                )
                assert saved is not None
                assert saved.activity == RunActivity(counts(waiting=1), 1, True)
                assert saved.recovery == RunRecovery(1, (identity,))
                assert budget.remaining == 1
                with pytest.raises(PhysicalWorkLimit):
                    await read_known_run_observation(
                        reader, namespace, item.run_id, budget
                    )
            finally:
                event.remove(reader.sync_connection, "after_execute", capture_result)
            encoding_reads = 1 if database.dialect is Dialect.SQLITE else 0
            assert len(results) == 5 + encoding_reads
            assert all(result.closed for result in results)
            assert ledger.outstanding == owner.units_in_flight() == 1
        assert ledger.outstanding == owner.units_in_flight() == 0
        for allowance in (2, 3, 4, 5, 6):
            async with snapshot(owner, allowance) as (reader, budget):
                with (
                    executed_queries(reader) as captured,
                    pytest.raises(PhysicalWorkLimit),
                ):
                    await read_known_run_observation(
                        reader, namespace, item.run_id, budget
                    )
                assert budget.remaining == (2 if allowance == 2 else 0)
                assert sum(sql != "PRAGMA encoding" for sql, _ in captured) == max(
                    0, allowance - 2
                )
            assert ledger.outstanding == owner.units_in_flight() == 0
        async with snapshot(owner) as (reader, budget):
            with executed_queries(reader) as captured:
                with pytest.raises(PhysicalWorkRejected):
                    await read_known_run_observation(
                        reader, namespace, "invalid", budget
                    )
                budget.deadline = asyncio.get_running_loop().time()
                with pytest.raises(PhysicalWorkLimit):
                    await read_known_run_observation(
                        reader, namespace, item.run_id, budget
                    )
            assert captured == []
        async with owner.read_transaction() as reused:
            assert await reused.scalar(select(1)) == 1
        assert ledger.outstanding == owner.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancel", "deadline", "shutdown"])
async def test_known_run_interrupts_native_owner_query(
    database: Database, ending: str
) -> None:
    await exercise_release(database, ending, "run")
