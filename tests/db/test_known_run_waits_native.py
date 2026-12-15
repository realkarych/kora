import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.connection import Database, Dialect
from kora.db.graph_physical_work import PhysicalWorkLimit, PhysicalWorkRejected
from kora.db.graph_run_observation import read_graph_run_observations
from kora.db.known_run_observation import (
    read_known_run_observation,
    read_known_run_usage,
)
from kora.db.tables import wait
from tests.db.seed import START, Seeder
from tests.db.test_graph_physical_lifetime import exercise_release
from tests.db.test_graph_physical_native import (
    Query,
    fill_attempts,
    postgres_work,
    sqlite_work,
)
from tests.db.test_graph_physical_work import select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.db.test_graph_run_observation import wait_values


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancel", "deadline", "shutdown"])
async def test_known_run_waits_snapshot_release(
    database: Database, ending: str
) -> None:
    await exercise_release(database, ending, "wait", usage=True)


async def measure_waits(
    database: Database, namespace: str, key: str, width: int, *, grown: bool = False
) -> dict[str, int]:
    async with snapshot(database) as (reader, budget):
        with executed_queries(reader) as captured:
            saved = await read_known_run_usage(reader, namespace, key, budget)
        assert saved is not None
        facts = saved.observation.waits
        assert facts.counts["admission"] == width
        expected = START - timedelta(microseconds=width) if width else None
        assert facts.recheck_at == expected
        assert saved.observation.activity.admission_waits == 0
        charged = 100_000 - budget.remaining
        assert charged == 3 + 2 * width
    queries = [
        (sql, args)
        for sql, args in captured
        if "FROM main.wait " in sql or "FROM wait" in sql
    ]
    assert len(queries) == (width + 49) // 50
    assert all("wake_at" in sql for sql, _ in queries)
    assert all(
        field not in sql
        for sql, _ in queries
        for field in ("reason", "subscription", "observation", "evaluation_error")
    )
    work = {"rows": charged, "queries": len(queries), "max_batch": 0}
    seen = 0
    async with database.read_transaction() as reader:
        if database.dialect is Dialect.SQLITE:
            work["steps"] = await sqlite_work(reader, queries)
        else:
            work["custom"] = await postgres_work(reader, queries, False, grown)
            work["generic"] = await postgres_work(reader, queries, True, grown)
        for sql, args in queries:
            with await reader.exec_driver_sql(sql, args) as rows:
                batch = rows.all()
                assert len(batch) <= 100
                seen += len(batch)
                work["max_batch"] = max(work["max_batch"], len(batch))
                for row in batch:
                    fields: tuple[object, ...] = tuple(row)
                    owner, identity, kind, wake, unscheduled = fields
                    assert isinstance(owner, str)
                    assert isinstance(identity, str)
                    assert len(owner) == len(identity) == 26
                    assert kind == "admission"
                    assert not unscheduled
                    if database.dialect is Dialect.SQLITE:
                        assert isinstance(wake, bytes)
                        assert len(wake) == 32
                    else:
                        assert isinstance(wake, datetime)
    assert seen == width
    return work


@pytest.mark.asyncio
async def test_known_run_waits_native_bounds(
    database: Database, tmp_path: Path
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        (item,) = await select_runs(seed, namespace, 1)
    key = item.run_id
    nodes: list[str] = []
    work = {"0": await measure_waits(database, namespace, key, 0)}
    for width in (1, 49, 50, 51, 100, 101):
        async with database.transaction() as writer:
            seed = Seeder(writer)
            new = await seed.nodes(
                key,
                [f"loop@1.step{i:03d}" for i in range(len(nodes), width)],
                "waiting",
                False,
            )
            await writer.execute(
                insert(wait),
                [
                    wait_values(seed, node)
                    | {"wake_at": START - timedelta(microseconds=i)}
                    for i, node in enumerate(new, len(nodes) + 1)
                ],
            )
            nodes.extend(new)
        work[str(width)] = await measure_waits(database, namespace, key, width)
        if width == 1:
            async with snapshot(database, 5) as (reader, budget):
                with pytest.raises(PhysicalWorkLimit):
                    await read_known_run_observation(reader, namespace, key, budget)
                assert budget.remaining == 0
            async with snapshot(database, 6) as (reader, budget):
                assert await read_known_run_observation(reader, namespace, key, budget)
                assert budget.remaining == 1
    async with database.transaction() as writer:
        seed = Seeder(writer)
        (outside,) = await select_runs(seed, await seed.namespace("other"), 1)
        wide = {"private": "x" * 262144}
        await writer.execute(
            update(wait)
            .where(wait.c.node_instance_id == nodes[0])
            .values(
                subscription=wide, reason=wide, observation=wide, evaluation_error=wide
            )
        )
        for offset in range(0, 3000, 100):
            await writer.execute(
                insert(wait),
                [wait_values(seed, nodes[0], status="satisfied") for _ in range(100)],
            )
            elsewhere = await seed.nodes(
                outside.run_id,
                [f"other{i}" for i in range(offset, offset + 100)],
                "waiting",
                True,
            )
            await writer.execute(
                insert(wait), [wait_values(seed, node) for node in elsewhere]
            )
        await writer.exec_driver_sql("ANALYZE wait")
    work["grown"] = await measure_waits(
        database, namespace, key, len(nodes), grown=True
    )
    for field in ("rows", "queries", "max_batch"):
        assert work["101"][field] == work["grown"][field]
    (tmp_path / "waits.json").write_text(json.dumps(work))


def probes(queries: list[Query], table: str) -> list[Query]:
    return [
        (sql, args)
        for sql, args in queries
        if f"FROM main.{table} " in sql or f"FROM {table}" in sql
    ]


async def assert_capped(reader: AsyncConnection, query: Query, rows: int) -> None:
    sql, args = query
    with await reader.exec_driver_sql(sql, args) as result:
        assert len(result.all()) == rows
    if reader.dialect.name == "sqlite":
        await sqlite_work(reader, [query])
        with await reader.exec_driver_sql("EXPLAIN " + sql, args) as result:
            instructions: list[tuple[object, ...]] = [tuple(row) for row in result]
        for i, op in enumerate(instructions):
            assert op[1] not in ("SorterOpen", "Sort")
            if op[1] == "OpenEphemeral":
                assert instructions[i - 1][1] == "Once"
                assert instructions[i + 1][1] == "String8"
        guards = [
            instructions[i + 1]
            for i, op in enumerate(instructions)
            if op[1] == "ResultRow"
        ]
        assert len(guards) == sql.count("INDEXED BY")
        assert all(op[1] == "DecrJumpZero" for op in guards)
        assert len({op[2] for op in guards}) == 1
    else:
        for generic in (False, True):
            await postgres_work(reader, [query], generic, grown=True, capped_rows=rows)


@pytest.mark.asyncio
async def test_known_run_waits_sparse_budget(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        (item,) = await select_runs(seed, namespace, 1)
        key = item.run_id
        nodes = await seed.nodes(
            key, [f"loop@1.n{i:03d}" for i in range(100)], "waiting", False
        )
        await writer.execute(
            insert(wait),
            [wait_values(seed, node, status="cancelled") for node in nodes],
        )
    async with snapshot(database, 106) as (reader, budget):
        with executed_queries(reader) as empty:
            usage = await read_known_run_usage(reader, namespace, key, budget)
        assert usage is not None
        assert not any(usage.observation.waits.counts.values())
        assert budget.remaining == 3
        assert len(probes(empty, "wait")) == 2
        assert len(probes(empty, "attempt")) == 1
    async with database.transaction() as writer:
        await writer.execute(
            update(wait)
            .where(wait.c.node_instance_id.in_((nodes[0], nodes[-1])))
            .values(status="open", wake_at=START)
        )
        seed = Seeder(writer)
        await seed.attempt(nodes[-1], "failed")
        await seed.attempt(nodes[-1], "failed", 3)
        await seed.attempt(nodes[-1], "created", 7)
    async with snapshot(database, 109) as (reader, budget):
        with executed_queries(reader) as sparse:
            selected = await read_known_run_observation(reader, namespace, key, budget)
        assert selected is not None
        assert selected.waits.counts["admission"] == 2
        assert selected.waits.recheck_at == START
        assert selected.execution_reserved
        assert budget.remaining == 1
        assert len(probes(sparse, "wait")) == 2
        attempts = probes(sparse, "attempt")
        assert len(attempts) == 2
        assert "number >" in attempts[-1][0]
    async with snapshot(database, 108) as (reader, budget):
        with pytest.raises(PhysicalWorkLimit):
            await read_known_run_observation(reader, namespace, key, budget)
        assert budget.remaining == 0
    async with database.transaction() as writer:
        await writer.execute(
            insert(wait).values(**wait_values(Seeder(writer), nodes[0], "event"))
        )
    async with snapshot(database, 106) as (reader, budget):
        with pytest.raises(PhysicalWorkRejected):
            await read_known_run_observation(reader, namespace, key, budget)


@pytest.mark.asyncio
async def test_wait_and_attempt_limits_precede_sort(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        (selected,) = await select_runs(seed, namespace, 1)
        nodes = await seed.nodes(
            selected.run_id, [f"n{i}" for i in range(100)], "waiting", True
        )
        await writer.execute(insert(wait), [wait_values(seed, node) for node in nodes])
        await seed.attempt(nodes[0], "failed")
        await fill_attempts(seed, nodes[1:])
        (foreign,) = await select_runs(seed, await seed.namespace("foreign"), 1)
        for offset in range(0, 3000, 100):
            other = await seed.nodes(
                foreign.run_id,
                [f"n{i}" for i in range(offset, offset + 100)],
                "waiting",
                True,
            )
            await writer.execute(
                insert(wait), [wait_values(seed, node) for node in other]
            )
            await fill_attempts(seed, other)
        await writer.exec_driver_sql("ANALYZE wait")
        await writer.exec_driver_sql("ANALYZE attempt")
    for table in ("wait", "attempt"):
        for catalogue in (True, False):
            async with snapshot(database, 106) as (reader, budget):
                reading = (
                    read_graph_run_observations(reader, namespace, [selected], budget)
                    if catalogue
                    else read_known_run_usage(
                        reader, namespace, selected.run_id, budget
                    )
                )
                with (
                    executed_queries(reader) as captured,
                    pytest.raises(PhysicalWorkLimit),
                ):
                    await reading
                assert budget.remaining == 0
                (query,) = probes(captured, table)
            async with database.read_transaction() as diagnostic:
                await assert_capped(diagnostic, query, 3)
        if table == "wait":
            async with database.transaction() as writer:
                await writer.execute(
                    update(wait)
                    .where(wait.c.node_instance_id.in_(nodes))
                    .values(status="satisfied")
                )
