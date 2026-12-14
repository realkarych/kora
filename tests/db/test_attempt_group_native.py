import json
import re
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import cast

import aiosqlite
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.attempt_group_reads import (
    AttemptInterval,
    RetainedAttempt,
    VerifiedAttemptGroup,
    read_attempt_group,
)
from kora.db.connection import Database, Dialect
from kora.db.graph_physical_work import PhysicalWorkLimit, PhysicalWorkRejected
from kora.db.migrations import upgrade_database
from kora.db.tables import attempt
from tests.db.test_attempt_group_reads import (
    Group,
    allowance,
    borrowed,
    expected,
    members,
    populate_group,
)
from tests.db.test_graph_physical_native import (
    WIDTHS,
    Query,
    grow_unrelated,
    parameters,
)
from tests.db.test_graph_physical_work import Allowance
from tests.db.test_graph_read_admission import executed_queries
from tests.support.databases import encoded_sqlite_settings


@asynccontextmanager
async def traced(
    database: Database, group: Group, budget: Allowance, queries: list[Query]
) -> AsyncGenerator[VerifiedAttemptGroup]:
    async with borrowed(database, group, budget) as source:
        with executed_queries(source.connection) as statements:
            try:
                yield source
            finally:
                queries.extend(statements)


async def replay(
    database: Database,
    group: Group,
    queries: Sequence[Query],
    saved: Sequence[RetainedAttempt],
    charged: int,
    interval: AttemptInterval | None = None,
) -> None:
    seen: list[RetainedAttempt] = []
    witnesses = 0
    positions = {
        (node, flag): interval.after if interval else None
        for node in group.nodes
        for flag in (False, True)
    }
    probes = (
        {(node, above) for node in group.nodes for above in (None, 0, 1)}
        if database.dialect is Dialect.SQLITE
        else set[tuple[str, int | None]]()
    )
    async with database.read_transaction() as reader:
        for sql, args in queries:
            with await reader.exec_driver_sql(sql, args) as rows:
                values = [tuple(row) for row in rows]
            assert len(values) <= 100
            if "attempt_key" not in sql:
                assert "checked_flag" in sql
                branches = sql.count("INDEXED BY")
                assert len(values) <= branches <= 100
                width = len(args) // branches
                for pos in range(0, len(args), width):
                    above = (
                        int(str(args[pos + 1]))
                        if "recovery_required > ?" in sql
                        else None
                    )
                    probes.remove((str(args[pos]), above))
                    assert args[pos + width - 2 : pos + width] == (1, 0)
                witnesses += len(values)
                continue
            assert not any(
                name in sql
                for name in (
                    "execution_request",
                    "handle",
                    "scratch",
                    "number",
                    "status",
                )
            )
            branches = sql.count("INDEXED BY")
            if branches:
                width = len(args) // branches
                owners = [str(node) for node in args[::width]]
                flags = {bool(value) for value in args[1::width]}
                assert len(flags) == 1
                recovery = flags.pop()
                starts = [
                    str(args[pos + 2]) if "id > ?" in sql else None
                    for pos in range(0, len(args), width)
                ]
                quotas = [
                    int(str(args[pos - 2]))
                    for pos in range(width, len(args) + 1, width)
                ]
                assert all(
                    args[pos - 1] == 0 for pos in range(width, len(args) + 1, width)
                )
            else:
                owners = cast(list[str], args[0])
                starts = cast(list[str | None], args[1])
                recovery = bool(args[2])
                quotas = [int(str(args[-1]))] * len(owners)
            assert 0 < min(quotas) <= sum(quotas) <= 100
            batch = [
                RetainedAttempt(key, node, bool(flag)) for node, flag, key in values
            ]
            assert len(owners) == len(set(owners))
            assert all(
                item.node_id in owners and item.recovery_required == recovery
                for item in batch
            )
            for node, start, quota in zip(owners, starts, quotas, strict=True):
                assert positions.pop((node, recovery)) == start
                keys = [item.attempt_id for item in batch if item.node_id == node]
                assert len(keys) <= quota
                if len(keys) == quota:
                    positions[node, recovery] = max(keys)
            seen.extend(batch)
    assert not positions
    assert not probes
    assert sorted(seen) == [
        item
        for item in saved
        if interval is None or interval.after < item.attempt_id <= interval.ceiling
    ]
    assert len(seen) + witnesses == charged


async def sqlite_plan(reader: AsyncConnection, queries: Sequence[Query]) -> int:
    native = (await reader.get_raw_connection()).driver_connection
    assert isinstance(native, aiosqlite.Connection)
    root = await reader.scalar(
        text(
            "SELECT rootpage FROM main.sqlite_schema "
            "WHERE name='ix_attempt_run_recovery'"
        )
    )
    steps = 0

    def visit() -> int:
        nonlocal steps
        steps += 1
        return 0

    for sql, args in queries:
        with await reader.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args) as result:
            plan = [str(tuple(row)[3]) for row in result]
        assert not any("TEMP B-TREE" in step for step in plan), plan
        seeks = [
            step for step in plan if "COVERING INDEX ix_attempt_run_recovery" in step
        ]
        assert len(seeks) == sql.count("INDEXED BY"), plan
        for seek in seeks:
            assert "SEARCH" in seek
            assert "node_instance_id=?" in seek
            if "attempt_key" in sql:
                assert "recovery_required=?" in seek
                if "id > ?" in sql:
                    assert "id>?" in seek
                if "id <= ?" in sql:
                    assert "id<?" in seek
            elif "recovery_required > ?" in sql:
                assert "recovery_required>?" in seek
        with await reader.exec_driver_sql("EXPLAIN " + sql, args) as result:
            opened = [tuple(row)[3] for row in result if tuple(row)[1] == "OpenRead"]
        assert opened == [root] * len(seeks)
        await native.set_progress_handler(visit, 1)
        try:
            with await reader.exec_driver_sql(sql, args) as result:
                assert len(result.all()) <= 100
        finally:
            await native.set_progress_handler(visit, 0)
    return steps


async def postgres_plan(
    reader: AsyncConnection, queries: Sequence[Query], generic: bool
) -> dict[str, int]:
    mode = (
        "SET LOCAL plan_cache_mode = force_generic_plan"
        if generic
        else "SET LOCAL plan_cache_mode = force_custom_plan"
    )
    (await reader.execute(text(mode))).close()
    hits = loops = 0
    for sql, args in queries:
        (await reader.exec_driver_sql("PREPARE group_probe AS " + sql)).close()
        try:
            bound = parameters(reader, sql, args)
            with await reader.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, COSTS OFF, TIMING OFF, SUMMARY OFF) "
                f"EXECUTE group_probe({bound})"
            ) as result:
                plan = "\n".join(str(row[0]) for row in result)
        finally:
            (await reader.exec_driver_sql("DEALLOCATE group_probe")).close()
        top = re.search(r"Buffers: shared hit=(\d+)(?: read=(\d+))?", plan)
        assert top is not None, plan
        hits += int(top[1]) + int(top[2] or 0)
        assert "Sort" not in plan, plan
        assert "Seq Scan" not in plan, plan
        assert "Filter:" not in plan, plan
        assert "Rows Removed" not in plan, plan
        assert "Limit (actual" in plan, plan
        scan = re.search(
            r"Index (?:Only )?Scan using ix_attempt_run_recovery "
            r".*actual rows=(\d+) loops=(\d+)",
            plan,
        )
        assert scan is not None, plan
        assert int(scan[1]) <= int(str(args[-1]))
        assert int(scan[2]) == len(cast(list[str], args[0]))
        loops += int(scan[2])
        condition = next(line for line in plan.splitlines() if "Index Cond:" in line)
        assert "node_instance_id" in condition
        assert "recovery_required" in condition
        assert condition.count("recovery_required") == 2, plan
        if "selection.boundary" in sql:
            assert " > " in condition, plan
            assert "selection.boundary" in condition, plan
        if "id) <= " in sql:
            assert re.search(
                r"ROW\(recovery_required, .*?\bid\b.*? <= ROW", condition
            ), plan
    return {"buffers": hits, "loops": loops}


async def measure(
    database: Database,
    group: Group,
    saved: Sequence[RetainedAttempt],
    interval: AttemptInterval | None = None,
    recovery: bool | None = None,
) -> dict[str, object]:
    budget = allowance()
    queries: list[Query] = []
    start = perf_counter()
    answer = await read_attempt_group(
        traced(database, group, budget, queries),
        interval=interval,
        recovery_required=recovery,
    )
    elapsed = perf_counter() - start
    assert answer == expected(saved, recovery=recovery, interval=interval)
    charged = 100_000 - budget.remaining - group.parent_rows
    await replay(database, group, queries, saved, charged, interval)
    work: dict[str, object] = {
        "rows": charged,
        "queries": len(queries),
        "seconds": elapsed,
    }
    async with database.read_transaction() as reader:
        if database.dialect is Dialect.SQLITE:
            work["steps"] = await sqlite_plan(reader, queries)
        else:
            work["custom"] = await postgres_plan(reader, queries, False)
            work["generic"] = await postgres_plan(reader, queries, True)
    return work


@pytest.mark.asyncio
async def test_attempt_group_visits_five_thousand_once(
    database: Database, tmp_path: Path
) -> None:
    group = await populate_group(database, count=5000, stride=47)
    saved = await members(database, group)
    assert len(saved) == 5000
    assert expected(saved, recovery=True).extra_id == saved[4701].attempt_id
    async with database.transaction() as writer:
        (await writer.execute(text("ANALYZE attempt"))).close()
    results: dict[str, dict[str, object]] = {}
    for flag in (None, True):
        work = await measure(database, group, saved, recovery=flag)
        assert work["rows"] == (5002 if database.dialect is Dialect.SQLITE else 5000)
        results[str(flag)] = work
    late = AttemptInterval(saved[4899].attempt_id, saved[4911].attempt_id)
    results["late"] = await measure(database, group, saved, late, True)
    (tmp_path / "five-thousand.json").write_text(json.dumps(results))


@pytest.mark.asyncio
async def test_attempt_group_bounds_native_work(
    database: Database, tmp_path: Path
) -> None:
    group = await populate_group(database, 100, 450, 3)
    saved = await members(database, group)
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt)
            .where(attempt.c.id == saved[0].attempt_id)
            .values(scratch={"wide": "x" * 262144})
        )
    await grow_unrelated(database, group.namespace)
    results: dict[str, dict[str, object]] = {}
    for width in WIDTHS:
        selected = replace(group, nodes=group.nodes[:width])
        scoped = [row for row in saved if row.node_id in selected.nodes]
        for kind, interval in (
            ("all", None),
            ("late", AttemptInterval(saved[-16].attempt_id, saved[-2].attempt_id)),
        ):
            results[f"{width}-{kind}"] = await measure(
                database, selected, scoped, interval
            )
    (tmp_path / "group-width.json").write_text(json.dumps(results))


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16be", "UTF-16le"])
async def test_attempt_group_encoded_ranges(tmp_path: Path, encoding: str) -> None:
    settings = encoded_sqlite_settings(tmp_path / "group.db", encoding)
    await upgrade_database(settings)
    database = Database(settings)
    try:
        group = await populate_group(database, 2, 130, 3)
        rows = await members(database, group)
        interval = AttemptInterval(rows[5].attempt_id, rows[-1].attempt_id)
        await measure(database, group, rows, interval)
        for value in (bytes(262144), "0" * 26 + "\0", "0" * 262144):
            async with database.transaction() as writer:
                await writer.exec_driver_sql(
                    "UPDATE attempt SET id=? WHERE number=1 AND node_instance_id=?",
                    (value, group.nodes[0]),
                )
            with pytest.raises(PhysicalWorkRejected):
                await read_attempt_group(borrowed(database, group))
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_attempt_group_charges_every_read(database: Database) -> None:
    group = await populate_group(database, count=201, stride=2)
    saved = await members(database, group)
    probes = 2 if database.dialect is Dialect.SQLITE else 0
    exact = group.parent_rows + probes + len(saved)
    for remaining in (0, 1, 99, 100, 101, len(saved)):
        budget = allowance(group.parent_rows + probes + remaining)
        captured: list[Query] = []
        with pytest.raises(PhysicalWorkLimit):
            await read_attempt_group(
                traced(database, group, budget, captured), recovery_required=True
            )
        assert budget.remaining == 0
        async with database.read_transaction() as reader:
            admitted = 0
            for sql, args in captured:
                with await reader.exec_driver_sql(sql, args) as rows:
                    entries = rows.all()
                assert admitted < remaining + probes
                admitted += len(entries)
            assert admitted == remaining + probes
    budget = allowance(exact + 1)
    assert await read_attempt_group(borrowed(database, group, budget)) == expected(
        saved
    )
    assert budget.remaining == 1


@pytest.mark.asyncio
async def test_attempt_group_stops_at_total_limit(database: Database) -> None:
    group = await populate_group(database, count=201)
    budget = allowance()
    queries: list[Query] = []
    probes = 2 if database.dialect is Dialect.SQLITE else 0
    reserve = probes + 100
    prior = 0

    @asynccontextmanager
    async def prior_reads() -> AsyncGenerator[VerifiedAttemptGroup]:
        nonlocal prior
        async with borrowed(database, group, budget) as source:
            while budget.remaining > reserve:
                quota = min(100, budget.remaining - reserve)
                with await source.connection.execute(
                    select(attempt.c.id)
                    .where(attempt.c.node_instance_id == group.nodes[0])
                    .limit(quota)
                ) as result:
                    returned = len(result.all())
                    assert returned == quota
                    prior += returned
                    budget.remaining -= returned
            with executed_queries(source.connection) as captured:
                try:
                    yield source
                finally:
                    queries.extend(captured)

    with pytest.raises(PhysicalWorkLimit):
        await read_attempt_group(prior_reads(), limit=1, recovery_required=True)
    assert budget.remaining == 0
    assert prior + group.parent_rows + reserve == 100_000
    assert sum("attempt_key" in sql for sql, _ in queries) == 1
    assert len(queries) == (4 if probes else 1)
    async with database.read_transaction() as reader:
        sql, args = queries[-1]
        with await reader.exec_driver_sql(sql, args) as result:
            assert len(result.all()) == 100
