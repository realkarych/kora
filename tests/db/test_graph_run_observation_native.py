import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update

from kora.db.connection import Database, Dialect
from kora.db.graph_physical_queries import RunningRun
from kora.db.graph_physical_work import PhysicalWorkLimit
from kora.db.graph_run_observation import read_graph_run_observations
from kora.db.tables import graph_version, node_instance, wait
from tests.db.seed import Seeder
from tests.db.test_graph_physical_native import (
    WIDTHS,
    grow_unrelated,
    populate,
    postgres_work,
    sqlite_work,
)
from tests.db.test_graph_physical_work import select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.db.test_graph_run_observation import counts, wait_values


async def measure_observation(
    database: Database,
    namespace: str,
    selected: list[RunningRun],
    extra: int,
    grown: bool,
) -> dict[str, int]:
    async with snapshot(database) as (connection, budget):
        with executed_queries(connection) as captured:
            observed = await read_graph_run_observations(
                connection, namespace, selected, budget
            )
    assert len(observed) == len(selected)
    for index, item in enumerate(selected):
        saved = observed[item.run_id]
        expected = 1 + extra if index == 0 else 1
        assert saved.run == item
        assert saved.version_number == 1
        assert saved.physical_work == (index == 0)
        assert saved.top_level_counts == counts(waiting=expected)
        assert saved.admission_waits == expected
    charged = 100_000 - budget.remaining
    assert charged == 6 * len(selected) + 2 * extra
    queries = [(sql, args) for sql, args in captured if sql != "PRAGMA encoding"]
    assert all(
        field not in sql
        for sql, _ in queries
        for field in (
            "reason",
            "observation",
            "subscription",
            "evaluation_error",
            "consumed_versions",
            "execution_contract",
            "deployment_digest",
            "input_bindings",
            "execution_request",
            "v.ir",
            "handle",
            "params",
        )
    )
    wait_queries = sum(
        "FROM main.wait " in sql or "FROM wait" in sql for sql, _ in queries
    )
    if not extra:
        assert wait_queries == (len(selected) + 49) // 50
    work = {
        "rows": charged,
        "queries": len(queries),
        "wait_queries": wait_queries,
        "max_sql": max(len(sql.encode()) for sql, _ in queries),
    }
    async with database.read_transaction() as reader:
        if database.dialect is Dialect.SQLITE:
            work["steps"] = await sqlite_work(reader, queries)
        else:
            work["custom"] = await postgres_work(reader, queries, False, grown)
            work["generic"] = await postgres_work(reader, queries, True, grown)
        transfer = 0
        for sql, args in queries:
            with await reader.exec_driver_sql(sql, args) as rows:
                batch = rows.all()
                assert len(batch) <= 100
                transfer = max(
                    transfer,
                    sum(
                        len(value.encode()) if isinstance(value, str) else len(value)
                        for row in batch
                        for value in row
                        if isinstance(value, (bytes, str))
                    ),
                )
        work["max_variable_bytes"] = transfer
    return work


@pytest.mark.asyncio
async def test_graph_run_observation_bounds_native_work(
    database: Database, tmp_path: Path
) -> None:
    namespace, selected, first = await populate(database)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await writer.execute(update(node_instance).values(status="waiting"))
        nodes = await writer.scalars(select(node_instance.c.id))
        await writer.execute(insert(wait), [wait_values(seed, node) for node in nodes])

    observations: dict[str, dict[str, int]] = {}
    for width in WIDTHS:
        observations[f"initial-{width}"] = await measure_observation(
            database, namespace, selected[:width], 0, False
        )
    async with database.transaction() as writer:
        seed = Seeder(writer)
        added = await seed.nodes(
            selected[0].run_id, [f"selected{i}" for i in range(120)], "waiting", True
        )
        await writer.execute(insert(wait), [wait_values(seed, node) for node in added])
    for width in WIDTHS:
        observations[f"selected-{width}"] = await measure_observation(
            database, namespace, selected[:width], 120, False
        )
    async with database.transaction() as writer:
        seed = Seeder(writer)
        for _ in range(30):
            await writer.execute(
                insert(wait),
                [wait_values(seed, first, status="satisfied") for _ in range(100)],
            )
        wide = {"private": "x" * 262144}
        await writer.execute(
            update(graph_version).values(ir=wide, execution_contract=wide)
        )
        await writer.execute(
            update(wait)
            .where(wait.c.node_instance_id == first, wait.c.status == "open")
            .values(reason=wide, observation=wide)
        )
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == first)
            .values(consumed_versions=wide)
        )
        await writer.exec_driver_sql("ANALYZE wait")
    observations["history-wide"] = await measure_observation(
        database, namespace, selected[:1], 120, False
    )
    async with database.transaction() as writer:
        await writer.execute(
            update(graph_version).values(ir={"nodes": []}, execution_contract={})
        )
    await grow_unrelated(database, namespace)
    async with database.transaction() as writer:
        await writer.execute(
            update(graph_version)
            .where(graph_version.c.id == selected[0].version_id)
            .values(ir=wide, execution_contract=wide)
        )
        seed = Seeder(writer)
        unrelated = list(
            await writer.scalars(
                select(node_instance.c.id).where(node_instance.c.node_path == "other")
            )
        )
        assert len(unrelated) == 3000
        for offset in range(0, len(unrelated), 100):
            await writer.execute(
                insert(wait),
                [wait_values(seed, node) for node in unrelated[offset : offset + 100]],
            )
        await writer.exec_driver_sql("ANALYZE wait")
    for width in WIDTHS:
        observations[f"grown-{width}"] = await measure_observation(
            database, namespace, selected[:width], 120, True
        )
        for field in ("queries", "wait_queries", "max_variable_bytes"):
            assert (
                observations[f"selected-{width}"][field]
                == observations[f"grown-{width}"][field]
            )
    (tmp_path / "work.json").write_text(json.dumps(observations))


@pytest.mark.asyncio
async def test_graph_run_observation_spends_one_allowance(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        selected = await select_runs(seed, namespace, 1)
        node = await seed.node(selected[0].run_id, "root", "waiting")
        await writer.execute(insert(wait).values(**wait_values(seed, node)))
        await seed.attempt(node, "created")

    async with snapshot(database, 13) as (connection, budget):
        for remaining in (7, 1):
            saved = await read_graph_run_observations(
                connection, namespace, selected, budget
            )
            assert budget.remaining == remaining
            assert saved[selected[0].run_id].admission_waits == 1
            assert saved[selected[0].run_id].physical_work
    for allowance in (3, 4, 5, 6):
        async with snapshot(database, allowance) as (connection, budget):
            with (
                executed_queries(connection) as queries,
                pytest.raises(PhysicalWorkLimit),
            ):
                await read_graph_run_observations(
                    connection, namespace, selected, budget
                )
            assert budget.remaining == 0
            assert sum(
                "FROM main.wait " in sql or "FROM wait" in sql for sql, _ in queries
            ) == int(allowance >= 5)
            assert sum(
                "FROM main.attempt " in sql or "FROM attempt" in sql
                for sql, _ in queries
            ) == int(allowance >= 6)
    async with snapshot(database) as (connection, budget):
        budget.deadline = asyncio.get_running_loop().time()
        with executed_queries(connection) as queries, pytest.raises(PhysicalWorkLimit):
            await read_graph_run_observations(connection, namespace, selected, budget)
        assert queries == []
