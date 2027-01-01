from pathlib import Path

import pytest
from sqlalchemy import insert, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.admission_reasons import check_reason_shape
from kora.db.admission_waits import same_admission_reason
from kora.db.connection import Database, Dialect
from kora.db.graph_physical_work import PhysicalWorkLimit, PhysicalWorkRejected
from kora.db.migrations import upgrade_database
from kora.db.tables import wait
from kora.db.types import as_json_value
from kora.ir.json import JsonObject
from tests.db.native_read_support import owned_reader
from tests.db.seed import Seeder
from tests.db.test_grant_history_reads import plan_nodes
from tests.db.test_graph_physical_lifetime import exercise_release
from tests.db.test_graph_physical_native import Query, parameters, sqlite_work
from tests.db.test_graph_physical_work import select_runs, snapshot
from tests.db.test_graph_read_admission import executed_queries
from tests.db.test_known_run_admission_reasons import (
    EMPTY,
    RECOVERY,
    insert_reason,
    inspect_reasons,
    reason_for,
)
from tests.db.test_run_event_reads import near_toast_payload
from tests.support.databases import encoded_sqlite_settings


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancel", "deadline", "shutdown"])
async def test_known_run_admission_reasons_release(
    database: Database, ending: str
) -> None:
    await exercise_release(
        database, ending, "wait", usage=True, include_admission_reasons=True
    )


async def assert_early_limit(reader: AsyncConnection, query: Query) -> None:
    sql, args = query
    with await reader.exec_driver_sql(sql, args) as result:
        batch = result.all()
    assert len(batch) == 3
    assert all(len(tuple(row)) == 6 for row in batch)
    if reader.dialect.name == "sqlite":
        await sqlite_work(reader, [query])
        with await reader.exec_driver_sql("EXPLAIN " + sql, args) as result:
            ops: list[tuple[object, ...]] = [tuple(row) for row in result]
        assert all(op[1] not in ("SorterOpen", "Sort") for op in ops)
        guards = [ops[i + 1] for i, op in enumerate(ops) if op[1] == "ResultRow"]
        assert len(guards) == 50
        assert all(op[1] == "DecrJumpZero" for op in guards)
        assert len({op[2] for op in guards}) == 1
        return
    assert sql.count("jsonb_set_lax(") == 1
    for row in batch:
        assert tuple(row)[-1] == [
            "2026-10-20T12:00:00.000000+00:00",
            "execution_recovery",
            None,
            None,
        ]
    for mode in (
        "SET LOCAL plan_cache_mode=force_custom_plan",
        "SET LOCAL plan_cache_mode=force_generic_plan",
    ):
        (await reader.exec_driver_sql(mode)).close()
        (await reader.exec_driver_sql("PREPARE wait_plan AS " + sql)).close()
        try:
            bound = parameters(reader, sql, args)
            with await reader.exec_driver_sql(
                "EXPLAIN (ANALYZE, VERBOSE, TIMING OFF, FORMAT JSON) EXECUTE wait_plan("
                + bound
                + ")"
            ) as result:
                nodes = plan_nodes(as_json_value(result.scalar_one()))
        finally:
            (await reader.exec_driver_sql("DEALLOCATE wait_plan")).close()
        [limited] = [
            n for n in nodes if n.get("Subplan Name") == "CTE reason_candidates"
        ]
        [expanded] = [
            n for n in nodes if n.get("Subplan Name") == "CTE expanded_reasons"
        ]
        [raw] = [n for n in nodes if n.get("Subplan Name") == "CTE bounded_reasons"]
        assert limited["Node Type"] == "Limit"
        assert "jsonb_set_lax" not in str(limited)
        assert "pg_column_size" not in str(limited)
        assert "jsonb_set_lax" in str(expanded["Output"])
        assert "pg_column_compression" in str(expanded["Output"])
        assert "1024" in str(expanded["Output"])
        assert "pg_column_size" in str(raw["Output"])
        assert "1024" in str(raw["Output"])
        assert all(n["Actual Rows"] == 3 for n in (limited, expanded, raw))
        assert not any(n["Node Type"] == "Sort" for n in plan_nodes(limited))
        [access] = [n for n in nodes if n.get("Relation Name") == "wait"]
        assert access["Index Name"] == "ix_wait_node_status"
        assert "node_instance_id" in str(access["Index Cond"])
        assert "status" in str(access["Index Cond"])
        assert access["Actual Loops"] == 3


@pytest.mark.asyncio
async def test_known_run_admission_reasons_native_bounds(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        (item,) = await select_runs(seed, ns, 1)
        key = item.run_id
        reason = reason_for(ns, item, 5)
        nodes = await seed.nodes(
            key, [f"job{i:03d}" for i in range(50)], "waiting", True
        )
        await writer.execute(
            insert(wait),
            [
                dict(
                    id=seed.new_id(),
                    node_instance_id=node,
                    reason=reason,
                    status="open",
                    kind="admission",
                    **seed.stamps(),
                )
                for node in nodes
            ],
        )
        (outside,) = await select_runs(seed, await seed.namespace("foreign"), 1)
        for start in range(0, 3000, 100):
            foreign = await seed.nodes(
                outside.run_id,
                [f"job{i}" for i in range(start, start + 100)],
                "waiting",
                True,
            )
            await writer.execute(
                insert(wait),
                [
                    dict(
                        id=seed.new_id(),
                        node_instance_id=node,
                        status="open",
                        kind="admission",
                        **seed.stamps(),
                    )
                    for node in foreign
                ],
            )
        await writer.exec_driver_sql("ANALYZE wait")
    async with snapshot(database) as (reader, budget):
        with executed_queries(reader) as first:
            saved = await inspect_reasons(reader, ns, key, budget)
        assert saved.waits.admission_reasons == EMPTY | {RECOVERY: 50}
        assert sum("reason" in sql for sql, _ in first) == 1
    async with database.transaction() as writer:
        await insert_reason(Seeder(writer), key, "last", reason)
    async with snapshot(database) as (reader, budget):
        with executed_queries(reader) as second:
            saved = await inspect_reasons(reader, ns, key, budget)
        assert saved.waits.admission_reasons == EMPTY | {RECOVERY: 51}
        assert budget.remaining == 100_000 - 105
        assert sum("reason" in sql for sql, _ in second) == 2
    async with snapshot(database, 57) as (reader, budget):
        with executed_queries(reader) as captured, pytest.raises(PhysicalWorkLimit):
            await inspect_reasons(reader, ns, key, budget)
        assert budget.remaining == 0
        [query] = [q for q in captured if "reason" in q[0]]
    async with database.read_transaction() as diagnostic:
        await assert_early_limit(diagnostic, query)
    async with database.transaction() as writer:
        await writer.execute(
            update(wait)
            .where(wait.c.node_instance_id.in_(nodes))
            .values(status="cancelled")
        )
    async with snapshot(database, 58) as (reader, budget):
        with executed_queries(reader) as sparse:
            saved = await inspect_reasons(reader, ns, key, budget)
        assert budget.remaining == 3
        assert saved.waits.admission_reasons == EMPTY | {RECOVERY: 1}
        assert sum("reason" in sql for sql, _ in sparse) == 2


@pytest.mark.asyncio
async def test_reason_storage_extremes(database: Database) -> None:
    cases: list[tuple[str, JsonObject]] = []
    pg = database.dialect is Dialect.POSTGRESQL
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        (item,) = await select_runs(seed, ns, 1)
        key = item.run_id
        for codec in ("plain", "pglz", "lz4"):
            if pg and codec != "plain":
                await writer.execute(
                    text("SELECT set_config('default_toast_compression',:codec,true)"),
                    {"codec": codec},
                )
            for i in (4, 5):
                reason = reason_for(ns, item, i)
                row = await insert_reason(seed, key, f"n{i}_{codec}", reason)
                cases.append((row, reason))
                if codec != "plain":
                    await writer.execute(
                        update(wait)
                        .where(wait.c.id == row)
                        .values(observation=near_toast_payload(1520))
                    )
                if pg:
                    with await writer.execute(
                        text("""
                        SELECT pg_column_compression(reason),pg_column_size(reason),
                            pg_column_size(jsonb_set_lax(reason,ARRAY[]::text[],
                                NULL::jsonb,false,'return_target'))
                        FROM wait WHERE id=:id
                    """),
                        {"id": row},
                    ) as result:
                        actual, stored, expanded = tuple(result.one())
                    assert actual == (None if codec == "plain" else codec)
                    assert stored <= expanded <= 1024
                else:
                    assert await writer.scalar(
                        text("SELECT octet_length(reason) FROM wait WHERE id=:id"),
                        {"id": row},
                    ) in (750, 736)
    async with snapshot(database) as (reader, budget):
        saved = await inspect_reasons(reader, ns, key, budget)
        matches = [await same_admission_reason(reader, row, r) for row, r in cases]
        mismatches = [
            await same_admission_reason(reader, row, dict(r, kind="changed"))
            for row, r in cases
        ]

        assert all(matches)
        assert not any(mismatches)
        assert saved.waits.admission_reasons == EMPTY | {
            RECOVERY: 3,
            "runtime.max_concurrent": 3,
        }

    async with database.transaction() as writer:
        oversized: JsonObject = {"private": "s" * 32768}
        invalid = await insert_reason(Seeder(writer), key, "oversized", oversized)
        if pg:
            with await writer.execute(
                text("""
                SELECT pg_column_compression(reason),pg_column_size(reason),
                       pg_column_size(jsonb_set_lax(reason,ARRAY[]::text[],
                            NULL::jsonb,false,'return_target'))
                FROM wait WHERE id=:id
            """),
                {"id": invalid},
            ) as result:
                codec, stored, expanded = tuple(result.one())
            assert codec in ("pglz", "lz4")
            assert stored <= 1024 < expanded
    async with snapshot(database) as (reader, budget):
        accepted = await same_admission_reason(reader, invalid, oversized)
        with executed_queries(reader) as captured, pytest.raises(PhysicalWorkRejected):
            await inspect_reasons(reader, ns, key, budget)
    [(sql, args)] = [q for q in captured if "reason" in q[0]]
    async with database.read_transaction() as diagnostic:
        with await diagnostic.exec_driver_sql(sql, args) as result:
            projected = {tuple(row)[1]: tuple(row)[-1] for row in result}

    assert not accepted
    assert projected.pop(invalid) is None
    assert len(projected) == 6
    for fields in projected.values():
        if pg:
            assert fields in (
                ["2026-10-20T12:00:00.000000+00:00", "execution_recovery", None, None],
                ["2026-10-20T12:00:00.000000+00:00", "runtime", "max_concurrent", None],
            )
        else:
            assert isinstance(fields, bytes)
            assert len(fields) in (750, 736)


def test_sqlite_reason_shape_refuses_before_tree_construction() -> None:
    for value in (
        "[" + ",".join(["1"] * 2000) + "]",
        "[" + ",".join(["{}"] * 171) + "]",
        '{"blockers":{"ids":[' + ",".join(["1"] * 300) + "]}}",
        "{" + ",".join(f'"k{i}":1' for i in range(9)) + "}",
        "[" + ",".join(["1"] * 21) + "]",
        '"' + "x" * 256 + '"',
        "[" + ",".join(['"' + "x" * 255 + '"'] * 6) + "]",
        '[[[["x"]]]]',
    ):
        with pytest.raises(ValueError, match="^$"):
            check_reason_shape(value)
    check_reason_shape('{"id":"' + r"\u005c" * 255 + '"}')


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
async def test_reason_text_bound(tmp_path: Path, encoding: str) -> None:
    settings = encoded_sqlite_settings(tmp_path / "reasons.db", encoding)
    await upgrade_database(settings)
    async with owned_reader(settings) as database:
        async with database.transaction() as writer:
            seed = Seeder(writer)
            ns = await seed.namespace()
            (item,) = await select_runs(seed, ns, 1)
            await insert_reason(seed, item.run_id, "node", reason_for(ns, item, 4))
            await insert_reason(seed, item.run_id, "other", reason_for(ns, item, 5))
        async with snapshot(database) as (reader, budget):
            saved = await inspect_reasons(reader, ns, item.run_id, budget)
            assert saved.waits.admission_reasons == EMPTY | {
                "runtime.max_concurrent": 1,
                RECOVERY: 1,
            }
        for change in (
            """UPDATE wait SET reason=replace(reason,
                '"version":1','"version":1,"version":1')""",
            "UPDATE wait SET reason=CAST(X'FF' AS TEXT)",
            "UPDATE wait SET reason=zeroblob(32768)",
            "UPDATE wait SET reason=CAST(zeroblob(32768) AS TEXT)",
        ):
            async with database.transaction() as writer:
                await writer.exec_driver_sql(change)
            async with snapshot(database) as (reader, budget):
                with pytest.raises(PhysicalWorkRejected):
                    await inspect_reasons(reader, ns, item.run_id, budget)
