from pathlib import Path

import pytest
from sqlalchemy import Result, event, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    Dialect,
)
from kora.db.graph_physical_work import PhysicalWorkLimit
from kora.db.known_run_observation import read_known_run_usage
from kora.db.migrations import upgrade_database
from kora.db.run_scope_usage import usage_rows
from kora.db.tables import attempt, run
from tests.db.closing import ConnectionLedger
from tests.db.native_read_support import owned_reader
from tests.db.seed import START, Seeder
from tests.db.test_graph_physical_lifetime import BlockedTable, exercise_release
from tests.db.test_graph_physical_native import (
    Query,
    fill_attempts,
    grow_unrelated,
    parameters,
)
from tests.db.test_graph_physical_work import select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.db.test_known_run_usage import assert_usage_rejected
from tests.support.databases import encoded_sqlite_settings


@pytest.mark.asyncio
@pytest.mark.parametrize("table", ["run", "attempt"])
@pytest.mark.parametrize("ending", ["cancel", "deadline", "shutdown"])
async def test_usage_releases_nested_reads(
    database: Database, table: BlockedTable, ending: str
) -> None:
    await exercise_release(database, ending, table, usage=True)


@pytest.mark.asyncio
async def test_usage_crosses_native_batches(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        runs = await select_runs(seed, namespace, 202)
        for index in (0, 1, 101, 201):
            node = await seed.node(runs[index].run_id, "body@1.step", "queued", False)
            await seed.attempt(node, "created")

    results: list[Result[object]] = []
    overlaps: list[Result[object]] = []

    def capture_result(
        conn: object,
        clauseelement: object,
        multiparams: object,
        params: object,
        execution_options: object,
        result: Result[object],
    ) -> None:
        overlaps.extend(saved for saved in results if not saved.closed)
        results.append(result)

    async with owned_reader(database.settings) as owner:
        ledger = ConnectionLedger(owner)
        async with snapshot(owner) as (reader, budget):
            driver = (await reader.get_raw_connection()).driver_connection
            event.listen(reader.sync_connection, "after_execute", capture_result)
            try:
                with executed_queries(reader) as queries:
                    saved = await read_known_run_usage(
                        reader, namespace, runs[0].run_id, budget
                    )
            finally:
                event.remove(reader.sync_connection, "after_execute", capture_result)
            assert len(overlaps) >= 3
            assert all(active is overlaps[0] for active in overlaps)
            assert all(result.closed for result in results)
            assert ledger.outstanding == 1
            assert ledger.checkouts == 1
        assert ledger.outstanding == owner.units_in_flight() == 0
        async with owner.read_transaction() as reused:
            assert (await reused.get_raw_connection()).driver_connection is driver
            if database.dialect is Dialect.POSTGRESQL:
                assert (
                    await reused.scalar(
                        text("SELECT count(*) FROM pg_cursors WHERE name <> ''")
                    )
                    == 0
                )
            assert await reused.scalar(select(1)) == 1
    assert saved is not None
    assert saved.namespace_outstanding_used == 202
    assert saved.graph_execution_runs_used == 4
    assert budget.remaining == 100_000 - 3 * len(runs) - 8
    assert sum("r.id NOT IN" in sql for sql, _ in queries) == 1
    assert sum("recovery_id" in sql for sql, _ in queries) == 1
    assert sum("node_instance " in sql and "FROM" in sql for sql, _ in queries) <= 6
    assert sum("attempt " in sql and "FROM" in sql for sql, _ in queries) <= 4


@pytest.mark.asyncio
async def test_usage_charges_limit_and_sparse_continuation(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        selected, sibling = await select_runs(seed, namespace, 2)
    async with snapshot(database, 9) as (reader, budget):
        usage = await read_known_run_usage(reader, namespace, selected.run_id, budget)
        assert usage is not None
        assert usage.namespace_outstanding_used == 2
        assert budget.remaining == 3
    for remaining in (8, 6, 5):
        async with snapshot(database, remaining) as (reader, budget):
            with pytest.raises(PhysicalWorkLimit):
                await read_known_run_usage(reader, namespace, selected.run_id, budget)
            assert budget.remaining >= 0
    async with database.transaction() as writer:
        seed = Seeder(writer)
        node = await seed.node(sibling.run_id, "nested@1.step", "succeeded", False)
        await seed.attempt(node, "succeeded")
        await fill_attempts(seed, [node] * 99, 2)
        await seed.attempt(node, "finishing", 301)
    async with snapshot(database, 109) as (reader, budget):
        with executed_queries(reader) as queries:
            usage = await read_known_run_usage(
                reader, namespace, selected.run_id, budget
            )
        assert usage is not None
        assert usage.graph_execution_runs_used == 1
        assert budget.remaining == 1
    seeks = [
        sql
        for sql, _ in queries
        if "FROM main.attempt " in sql or "FROM attempt " in sql
    ]
    assert len(seeks) == 2
    assert "number >" in seeks[1]
    assert all("recovery" not in sql and "execution_state" not in sql for sql in seeks)
    async with snapshot(database, 108) as (reader, budget):
        with pytest.raises(PhysicalWorkLimit):
            await read_known_run_usage(reader, namespace, selected.run_id, budget)
        assert budget.remaining == 0
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt).where(attempt.c.number == 301).values(status="damaged")
        )
    await assert_usage_rejected(database, namespace, selected.run_id)


@pytest.mark.asyncio
async def test_usage_reserves_before_nested_reads(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        selected, *others = await select_runs(seed, namespace, 101)
        for sibling in others:
            await seed.node(sibling.run_id, "job")
    async with snapshot(database) as (reader, budget):
        charges: list[int] = []

        def observe_charge(
            connection: object, cursor: object, statement: str, *args: object
        ) -> None:
            if (
                "FROM main.node_instance " in statement
                or "FROM node_instance " in statement
            ):
                charges.append(100_000 - budget.remaining)

        event.listen(reader.sync_connection, "before_cursor_execute", observe_charge)
        try:
            usage = await read_known_run_usage(
                reader, namespace, selected.run_id, budget
            )
        finally:
            event.remove(
                reader.sync_connection, "before_cursor_execute", observe_charge
            )
        assert usage is not None
        assert usage.namespace_outstanding_used == 101
        assert usage.graph_execution_runs_used == 0
        reserve = 3 if database.dialect is Dialect.SQLITE else 0
        assert charges == [3, 303 + reserve, 403 + reserve]
        assert budget.remaining == 100_000 - 403

    async with database.transaction() as writer:
        seed = Seeder(writer)
        extra = await seed.run(namespace, selected.graph_id, selected.version_id)
        await seed.node(extra, "job")
    async with snapshot(database, 463) as (reader, budget):
        if database.dialect is Dialect.POSTGRESQL:
            with pytest.raises(PhysicalWorkLimit):
                await read_known_run_usage(reader, namespace, selected.run_id, budget)
            assert budget.remaining == 60
        else:
            usage = await read_known_run_usage(
                reader, namespace, selected.run_id, budget
            )
            assert usage is not None
            assert usage.namespace_outstanding_used == 102
            assert budget.remaining == 56


async def check_plan(reader: AsyncConnection, query: Query) -> None:
    sql, args = query
    assert "ORDER BY" not in sql
    assert "LIMIT" in sql
    assert all(
        field not in sql
        for field in (
            "target_key",
            "params",
            "trigger",
            "retention",
            "limits",
            "projection",
            "v.ir",
            "execution_contract",
        )
    )
    if reader.dialect.name == "sqlite":
        with await reader.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args) as result:
            plan = "\n".join(str(tuple(row)[3]) for row in result)
        assert (
            "SEARCH r USING INDEX ix_run_namespace_target (namespace_id=?)" in plan
        ), plan
        assert "SEARCH g USING INDEX" in plan, plan
        assert "SEARCH v USING INDEX" in plan, plan
        assert "SCAN" not in plan, plan
        assert "TEMP B-TREE" not in plan, plan
    else:
        for mode in ("force_custom_plan", "force_generic_plan"):
            (
                await reader.exec_driver_sql(f"SET LOCAL plan_cache_mode = {mode}")
            ).close()
            (await reader.exec_driver_sql("PREPARE usage_probe AS " + sql)).close()
            try:
                bound = parameters(reader, sql, args)
                with await reader.exec_driver_sql(
                    "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF) "
                    f"EXECUTE usage_probe({bound})"
                ) as result:
                    plan = "\n".join(str(row[0]) for row in result)
            finally:
                (await reader.exec_driver_sql("DEALLOCATE usage_probe")).close()
            assert any(
                f"Index Scan using {index} on run r" in plan
                for index in (
                    "ix_run_namespace_target",
                    "ix_run_namespace_created_at_id",
                )
            ), plan
            assert "Index Cond: ((namespace_id)::text =" in plan, plan
            assert "pk_graph " in plan, plan
            assert "pk_graph_version " in plan, plan
            assert "Seq Scan" not in plan, plan
            assert "Sort" not in plan, plan
    with await reader.exec_driver_sql(sql, args) as result:
        row = tuple(result.one())
    assert len(row) == 8
    assert all(len(value) <= 64 for value in row if isinstance(value, (bytes, str)))


async def measure_sibling(database: Database, namespace: str, key: str) -> None:
    async with snapshot(database) as (reader, budget):
        with executed_queries(reader) as queries:
            usage = await read_known_run_usage(reader, namespace, key, budget)
        assert usage is not None
        assert usage.namespace_outstanding_used == 2
        assert usage.graph_execution_runs_used == 0
        assert budget.remaining == 99_994
    (query,) = [entry for entry in queries if "r.id NOT IN" in entry[0]]
    async with database.read_transaction() as reader:
        await check_plan(reader, query)


@pytest.mark.asyncio
async def test_usage_namespace_seeks_and_widths(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        selected, sibling = await select_runs(seed, namespace, 2)
        wide = {"private": "x" * 262144}
        await writer.execute(
            update(run)
            .where(run.c.id == sibling.run_id)
            .values(
                params=wide,
                trigger=wide,
                retention=wide,
                limits=wide,
                target_key="owner",
                target_held_since=START,
            )
        )
        unrelated = await seed.namespace("larger")
        (foreign,) = await select_runs(seed, unrelated, 1)
        await seed.attempt(await seed.node(foreign.run_id, "body"))
        for index in range(100):
            await select_runs(seed, await seed.namespace(f"elsewhere-{index}"), 10)
    await grow_unrelated(database, unrelated)
    await measure_sibling(database, namespace, selected.run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
async def test_usage_encoded_owner(tmp_path: Path, encoding: str) -> None:
    settings = encoded_sqlite_settings(tmp_path / "usage.db", encoding)
    await upgrade_database(settings)
    async with owned_reader(settings) as database:
        async with database.transaction() as writer:
            seed = Seeder(writer)
            namespace = await seed.namespace()
            selected, sibling = await select_runs(seed, namespace, 2)
            await writer.execute(
                update(run)
                .where(run.c.id == sibling.run_id)
                .values(status="failed", target_key="held", target_held_since=START)
            )
        await measure_sibling(database, namespace, selected.run_id)
        for statement in (
            "UPDATE run SET target_held_since='invalid' WHERE id=?",
            "UPDATE run SET target_held_since=NULL,"
            "status=printf('%*s',262144,'x') WHERE id=?",
            "UPDATE run SET status=CAST('running' AS BLOB) WHERE id=?",
        ):
            async with database.transaction() as writer:
                await writer.exec_driver_sql(statement, (sibling.run_id,))
            await assert_usage_rejected(database, namespace, selected.run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("opening", [True, False])
async def test_usage_stream_failure(database: Database, opening: bool) -> None:
    async with owned_reader(database.settings) as owner:
        if owner.dialect is Dialect.POSTGRESQL:
            async with owner.read_transaction() as reader:
                await reader.exec_driver_sql("SET statement_timeout = '250ms'")
            query = text(
                "SELECT pg_sleep(CASE WHEN x=:stop THEN 3600 ELSE 0 END) "
                "FROM generate_series(1,102) AS x"
            )
        else:
            query = text(
                "WITH RECURSIVE numbers(x) AS (SELECT 1 UNION ALL "
                "SELECT x+1 FROM numbers WHERE x<102) "
                "SELECT CASE WHEN x=:stop THEN abs(-9223372036854775808) "
                "ELSE 1 END FROM numbers"
            )
        stop = 101 if owner.dialect is Dialect.POSTGRESQL else 102
        opened = False
        fetched = 0
        driver: object = None

        async def read() -> None:
            nonlocal driver, opened, fetched
            async with snapshot(owner) as (reader, _):
                driver = (await reader.get_raw_connection()).driver_connection
                async with usage_rows(
                    reader, query, {"stop": 1 if opening else stop}
                ) as result:
                    opened = True
                    fetched = len(await result.fetchmany(100))
                    await result.fetchmany(1)

        with pytest.raises(DatabaseSnapshotRejected) as refused:
            await read()
        assert opened is not opening
        assert fetched == (0 if opening else 100)
        assert refused.value.reason is DatabaseSnapshotFailure.UNAVAILABLE
        assert refused.value.__cause__ is refused.value.__context__ is None
        assert owner.units_in_flight() == 0
        async with owner.read_transaction() as reused:
            assert (await reused.get_raw_connection()).driver_connection is driver
            if owner.dialect is Dialect.POSTGRESQL:
                assert (
                    await reused.scalar(
                        text("SELECT count(*) FROM pg_cursors WHERE name <> ''")
                    )
                    == 0
                )
            assert await reused.scalar(select(1)) == 1
