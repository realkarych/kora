import asyncio
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TypeAlias, cast

import aiosqlite
import pytest
from sqlalchemy import Integer, String, insert, literal, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.connection import Database, Dialect
from kora.db.graph_physical_queries import RunningRun
from kora.db.graph_physical_work import (
    PhysicalWorkLimit,
    PhysicalWorkRejected,
    read_graph_physical_work,
)
from kora.db.migrations import upgrade_database
from kora.db.tables import attempt, graph, graph_version, node_instance, run
from tests.db.seed import Seeder
from tests.db.test_graph_physical_work import observe, select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.support.databases import encoded_sqlite_settings

Query: TypeAlias = tuple[str, tuple[object, ...]]
WIDTHS = (1, 50, 100)


async def fill_attempts(
    seed: Seeder, nodes: Sequence[str], starting_number: int = 1
) -> None:
    template = (
        (await seed.connection.execute(select(attempt).limit(1))).mappings().one()
    )
    values = [
        dict(template)
        | {
            "id": seed.new_id(),
            "node_instance_id": node,
            "number": index if starting_number > 1 else 1,
            "status": "cancelled",
            "execution_state": "stopped",
            "handle": None,
            "recovery": None,
        }
        for index, node in enumerate(nodes, starting_number)
    ]
    await seed.connection.execute(insert(attempt), values)


async def populate(database: Database) -> tuple[str, list[RunningRun], str]:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        selected = await select_runs(seed, namespace, 100)
        nodes = [await seed.node(item.run_id, "body") for item in selected]
        await seed.attempt(nodes[0], "created")
        await fill_attempts(seed, nodes[1:])
        return namespace, selected, nodes[0]


async def grow_unrelated(database: Database, namespace: str) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        for ns in (namespace, await seed.namespace("foreign")):
            unrelated = await select_runs(seed, ns, 1500, "other")
            for offset in range(0, len(unrelated), 100):
                entries = [
                    seed.node_values(item.run_id, "other", "cancelled", True)
                    for item in unrelated[offset : offset + 100]
                ]
                await writer.execute(insert(node_instance), entries)
                await fill_attempts(seed, [str(entry["id"]) for entry in entries])
        with await writer.execute(select(graph_version).limit(1)) as saved:
            template = dict(saved.mappings().one())
        graph_ids = [seed.new_id() for _ in range(1500)]
        await writer.execute(
            insert(graph),
            [
                {
                    "id": graph_id,
                    "namespace_id": namespace,
                    "name": f"other_{index}",
                    **seed.stamps(),
                }
                for index, graph_id in enumerate(graph_ids)
            ],
        )
        await writer.execute(
            insert(graph_version),
            [
                template | {"id": seed.new_id(), "graph_id": graph_id}
                for graph_id in graph_ids
            ],
        )
        for command in (
            "ANALYZE run",
            "ANALYZE graph",
            "ANALYZE graph_version",
            "ANALYZE node_instance",
            "ANALYZE attempt",
        ):
            (await writer.execute(text(command))).close()


async def sqlite_work(connection: AsyncConnection, queries: list[Query]) -> int:
    native = (await connection.get_raw_connection()).driver_connection
    assert isinstance(native, aiosqlite.Connection)
    steps = 0

    def visit() -> int:
        nonlocal steps
        steps += 1
        return 0

    for sql, args in queries:
        with await connection.exec_driver_sql(
            "EXPLAIN QUERY PLAN " + sql, args
        ) as result:
            plan = [str(tuple(row)[3]) for row in result]
        if "main.wait " in sql:
            seeks = [step for step in plan if "ix_wait_open_owner" in step]
            assert len(seeks) == sql.count("INDEXED BY")
            assert all(
                "SEARCH" in step and "node_instance_id=?" in step for step in seeks
            )
            assert not any("SCAN wait" in step for step in plan)
        elif "main.attempt" in sql or "main.node_instance" in sql:
            table = "attempt" if "main.attempt" in sql else "node_instance"
            parent = "node_instance_id" if table == "attempt" else "run_id"
            key = "number" if table == "attempt" else "node_path"
            seeks = [step for step in plan if f"sqlite_autoindex_{table}_2" in step]
            assert len(seeks) == sql.count("INDEXED BY")
            assert all("SEARCH" in step and parent + "=?" in step for step in seeks)
            if f"{key} >" in sql:
                assert all(key + ">?" in step for step in seeks)
        else:
            assert sum("SEARCH" in step and "id=?" in step for step in plan) == 3
        await native.set_progress_handler(visit, 1)
        try:
            with await connection.exec_driver_sql(sql, args) as result:
                rows = result.all()
                assert len(rows) <= 100
                assert all(
                    len(value) <= 8192
                    for row in rows
                    for value in row
                    if isinstance(value, (bytes, str))
                )
        finally:
            await native.set_progress_handler(visit, 0)
    return steps


def parameters(
    connection: AsyncConnection, sql: str, values: tuple[object, ...]
) -> str:
    fields: list[str] = []
    for index, value in enumerate(values, 1):
        field = literal(value)
        if isinstance(value, list):
            integer = f"${index}::INTEGER[]" in sql
            array = cast(list[object], value)
            if all(item is None for item in array):
                kind = "integer" if integer else "varchar"
                fields.append(f"array_fill(NULL::{kind}, ARRAY[{len(array)}])")
                continue
            if integer:
                field = literal(value, type_=ARRAY(Integer()))
            else:
                field = literal(value, type_=ARRAY(String()))
        fields.append(
            field.compile(
                dialect=connection.dialect, compile_kwargs={"literal_binds": True}
            ).string
        )
    return ", ".join(fields)


async def postgres_work(
    connection: AsyncConnection,
    queries: list[Query],
    generic: bool,
    grown: bool,
    *,
    capped_rows: int | None = None,
) -> int:
    mode = (
        "SET LOCAL plan_cache_mode = force_generic_plan"
        if generic
        else "SET LOCAL plan_cache_mode = force_custom_plan"
    )
    (await connection.execute(text(mode))).close()
    hits = 0
    for sql, args in queries:
        (await connection.exec_driver_sql("PREPARE physical_probe AS " + sql)).close()
        try:
            bound = parameters(connection, sql, args)
            with await connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, COSTS OFF, TIMING OFF, SUMMARY OFF) "
                f"EXECUTE physical_probe({bound})"
            ) as result:
                plan = "\n".join(str(row[0]) for row in result)
        finally:
            (await connection.exec_driver_sql("DEALLOCATE physical_probe")).close()
        top = re.search(r"Buffers: shared hit=(\d+)(?: read=(\d+))?", plan)
        assert top is not None, plan
        hits += int(top[1]) + int(top[2] or 0)
        if capped_rows is not None:
            actual = f"(actual rows={capped_rows} loops=1)"
            assert re.match(r"Limit\s+" + re.escape(actual), plan), plan
            assert re.search(r"Nested Loop\s+" + re.escape(actual), plan), plan
            assert "Sort" not in plan, plan
        if "FROM wait " in sql or "FROM wait\n" in sql:
            assert "Limit (actual" in plan, plan
            if grown:
                assert "Index Scan using ix_wait_node_status" in plan, plan
                assert re.search(
                    r"Index Cond:.*node_instance_id.*=.*status.*=.*'open'", plan
                ), plan
                assert "Seq Scan on wait" not in plan, plan
                assert "Sort" not in plan.split("Limit (actual", 1)[1], plan
        elif "LATERAL" in sql:
            table = "attempt" if "FROM attempt" in sql else "node_instance"
            parent = "node_instance_id" if table == "attempt" else "run_id"
            key = "number" if table == "attempt" else "node_path"
            assert "Limit (actual" in plan, plan
            if grown:
                assert f"Index Scan using uq_{table}_{parent}_{key}" in plan, plan
                assert re.search(rf"Index Cond:.*{parent}.*=", plan), plan
                if " > selection.boundary" in sql:
                    assert re.search(rf"Index Cond:.*{key}.*>", plan), plan
                assert f"Seq Scan on {table}" not in plan, plan
                assert "Sort" not in plan.split("Limit (actual", 1)[1], plan
        elif grown:
            for owner in ("run", "graph", "graph_version"):
                assert f"Index Scan using pk_{owner} " in plan, plan
    return hits


async def measure(
    database: Database,
    namespace: str,
    selected: list[RunningRun],
    history: int,
    grown: bool,
) -> dict[str, int]:
    async with snapshot(database) as (connection, budget):
        with executed_queries(connection) as captured:
            observed = await read_graph_physical_work(
                connection, namespace, selected, budget
            )

    assert observed == {item.run_id: item == selected[0] for item in selected}
    charged = 100_000 - budget.remaining
    assert charged == 5 * len(selected) + history
    queries = [(sql, args) for sql, args in captured if sql != "PRAGMA encoding"]
    assert len(queries) <= 16
    assert all(
        field not in sql
        for sql, _ in queries
        for field in (
            "execution_request",
            "input_bindings",
            "params",
            "handle",
            "outcome_payload",
        )
    )
    work = {"rows": charged, "queries": len(queries)}
    async with database.read_transaction() as reader:
        if database.dialect is Dialect.SQLITE:
            work["steps"] = await sqlite_work(reader, queries)
        else:
            work["custom"] = await postgres_work(reader, queries, False, grown)
            work["generic"] = await postgres_work(reader, queries, True, grown)
    return work


@pytest.mark.asyncio
async def test_graph_physical_work_bounds_native_reads(
    database: Database, tmp_path: Path
) -> None:
    namespace, selected, first = await populate(database)
    observations: dict[str, dict[str, int]] = {}

    for width in WIDTHS:
        observations[f"initial-{width}"] = await measure(
            database, namespace, selected[:width], 0, False
        )
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await seed.nodes(
            selected[0].run_id, [f"history{i}" for i in range(120)], "cancelled", False
        )
        await fill_attempts(seed, [first] * 220, 2)
    for width in WIDTHS:
        observations[f"selected-{width}"] = await measure(
            database, namespace, selected[:width], 340, False
        )
    async with database.transaction() as writer:
        wide = {"wide": "x" * 262144}
        await writer.execute(
            update(run).where(run.c.id == selected[0].run_id).values(params=wide)
        )
        await writer.execute(
            update(attempt)
            .where(attempt.c.node_instance_id == first, attempt.c.number == 1)
            .values(handle=wide, recovery=wide)
        )
    observations["wide"] = await measure(database, namespace, selected[:1], 340, False)
    await grow_unrelated(database, namespace)
    for width in WIDTHS:
        observations[f"grown-{width}"] = await measure(
            database, namespace, selected[:width], 340, True
        )

    (tmp_path / "work.json").write_text(json.dumps(observations))
    for width in WIDTHS:
        assert (
            observations[f"grown-{width}"]["queries"]
            == observations[f"selected-{width}"]["queries"]
        )


@pytest.mark.asyncio
async def test_sparse_nodes_keep_shared_owner_groups(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        selected = await select_runs(seed, namespace, 100)
        for selected_run in (selected[0], selected[-1]):
            await seed.node(selected_run.run_id, "last")
    async with snapshot(database, 303) as (reader, budget):
        with executed_queries(reader) as queries:
            decisions = await read_graph_physical_work(
                reader, namespace, selected, budget
            )
        assert decisions == {item.run_id: False for item in selected}
        assert budget.remaining == 1
        pages = [
            sql
            for sql, _ in queries
            if "FROM main.node_instance " in sql or "FROM node_instance" in sql
        ]
        assert len(pages) == 2
        assert "node_path >" in pages[-1]


@pytest.mark.asyncio
async def test_graph_physical_work_charges_shared_remainder(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        selected = await select_runs(seed, namespace, 1)
        node = await seed.node(selected[0].run_id, "one")
        await seed.attempt(node)
        await fill_attempts(seed, [node] * 100, 2)

    async with snapshot(database, 106) as (connection, budget):
        exact = await read_graph_physical_work(connection, namespace, selected, budget)
        assert budget.remaining == 1
        with pytest.raises(PhysicalWorkLimit):
            await read_graph_physical_work(connection, namespace, selected, budget)
    for allowance in (0, 3, 4, 104, 105):
        async with snapshot(database, allowance) as (connection, budget):
            with pytest.raises(PhysicalWorkLimit):
                await read_graph_physical_work(connection, namespace, selected, budget)
            assert budget.remaining == 0
    async with snapshot(database) as (connection, budget):
        budget.deadline = asyncio.get_running_loop().time()
        with executed_queries(connection) as queries, pytest.raises(PhysicalWorkLimit):
            await read_graph_physical_work(connection, namespace, selected, budget)

    assert exact == {selected[0].run_id: True}
    assert queries == []


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
async def test_graph_physical_sqlite_key_order_and_native_refusal(
    tmp_path: Path, encoding: str
) -> None:
    settings = encoded_sqlite_settings(tmp_path / "owned.db", encoding)
    await upgrade_database(settings)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            seed = Seeder(writer)
            namespace = await seed.namespace()
            selected = await select_runs(seed, namespace, 1)
            paths = [chr(0x410 + i) for i in range(95)] + [
                chr(0x100 * i) for i in range(1, 21)
            ]
            nodes = await seed.nodes(selected[0].run_id, paths, "cancelled", False)
            original = await seed.attempt(nodes[-1], "created")

        async with snapshot(database) as (connection, budget):
            observed = await read_graph_physical_work(
                connection, namespace, selected, budget
            )
        assert observed == {selected[0].run_id: True}
        assert budget.remaining == 100_000 - 3 - len(nodes) - 1

        async with database.transaction() as writer:
            (
                await writer.execute(
                    text("UPDATE attempt SET status=zeroblob(1048576) WHERE id=:key"),
                    {"key": original},
                )
            ).close()
        async with snapshot(database) as (connection, budget):
            with (
                executed_queries(connection) as queries,
                pytest.raises(PhysicalWorkRejected),
            ):
                await read_graph_physical_work(connection, namespace, selected, budget)
            sql, args = queries[-1]
            with await connection.exec_driver_sql(sql, args) as result:
                assert tuple(result.one())[2] is None
        async with database.transaction() as writer:
            (
                await writer.execute(
                    text(
                        "UPDATE node_instance SET node_path=zeroblob(1048576) "
                        "WHERE id=:key"
                    ),
                    {"key": nodes[-1]},
                )
            ).close()
        with pytest.raises(PhysicalWorkRejected):
            await observe(database, namespace, selected)
    finally:
        await database.close()
