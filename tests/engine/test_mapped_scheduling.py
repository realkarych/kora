from pathlib import Path

import pytest
from sqlalchemy import func, select, update

from kora.db.connection import Database
from kora.db.graph_resource_owner_reads import AcquiredGraphResourceOwners
from kora.db.tables import fan_out_item, node_instance
from kora.engine.admission_preparation import checked_admission_graph
from kora.engine.fan_out import create_items
from kora.engine.graph_resource_references import (
    GraphResourceScope,
    NativeGraphResourceTransport,
)
from kora.engine.graph_snapshot import AcquiredGraphSnapshot
from kora.engine.run_materialization import prepare_run_materialization
from kora.engine.run_promotion import PromotionOutcome
from kora.engine.subgraphs import SubgraphPlan, Work, advance_subgraphs
from kora.graph import CompiledGraph, compile_graph
from kora.ir.personal_dag import MAX_EXPANDED_NODES
from kora.ir.vcs_ref_json import canonical_bytes
from tests.db.seed import FakeClock, Seeder
from tests.db.test_graph_read_admission import executed_queries
from tests.engine.admission_snapshot_support import LIMITS
from tests.engine.expiry_support import expiry_context
from tests.engine.graph_output_cases import child
from tests.engine.large_admission_support import graph_sources
from tests.engine.lock_support import DeliberateRollback
from tests.engine.promotion_support import PromotionCase, insert_pending
from tests.engine.test_graph_execution_contract import insert_case, transport

SOURCE = """from pydantic import BaseModel
from kora.graph import (
    FAIL_ATTEMPT, PARAMS, Copy, Export, Input, Project, Runtime,
    branch, graph, node, select, subgraph,
)

class Row(BaseModel):
    id: str

@subgraph
def copy() -> Export:
    row = node.transform(
        "row", inputs=[Input("data", PARAMS)],
        op=Project([Copy("id", "data.id")]), output_schema=Row,
    )
    return Export("result", row.output)

@subgraph
def check() -> Export:
    seed = node.transform(
        "seed", inputs=[Input("data", PARAMS)],
        op=Project([Copy("id", "data.id")]), output_schema=Row,
    )
    accept = node.transform(
        "accept", inputs=[Input("seed", seed.output)],
        op=Project([Copy("id", "seed.id")]), output_schema=Row,
    )
    branch("gate", inputs=[Input("seed", seed.output)],
           when='inputs.seed.id != ""', then=accept, otherwise=FAIL_ATTEMPT)
    return Export("result", accept.output)

@graph(namespace="default", runtime=Runtime.LOCAL)
def combined() -> None:
    mapped = node.fan_out("fan_0", items=select(PARAMS, "items"), body=copy,
                          max_items={limit})
    checked = node.subgraph("sub_one", body=check, max_attempts=2)
"""


async def _after_scatter(
    database: Database, tmp_path: Path, limit: int, count: int
) -> tuple[PromotionCase, SubgraphPlan]:
    path = tmp_path / "combined.py"
    path.write_text(SOURCE.format(limit=limit))
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    raw = compiled.document
    child(raw, "graph").pop("triggers")
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace("default")
        scope = GraphResourceScope(
            namespace, await seed.graph(namespace, "combined"), seed.new_id()
        )
    prepared, pin, refs = graph_sources(raw, scope)
    snapshot = AcquiredGraphSnapshot(
        transport(prepared, scope),
        NativeGraphResourceTransport(canonical_bytes(refs), "utf-8"),
        AcquiredGraphResourceOwners(scope.version_id, ()),
    )
    materialization = prepare_run_materialization(
        checked_admission_graph(snapshot, LIMITS),
        max_ir_bytes=LIMITS.graph.identity.max_encoded_bytes,
        max_top_level_nodes=MAX_EXPANDED_NODES,
    )
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await insert_case(seed, scope, 1, prepared, refs)
        case = await insert_pending(
            writer,
            PromotionCase(
                scope,
                pin,
                materialization,
                seed.new_id(),
                seed.new_id(),
                FakeClock(),
                seed.generator,
            ),
        )
    assert await case.promote(database) is PromotionOutcome.APPLIED
    plan = SubgraphPlan.prepare(case.run_id, snapshot, LIMITS, b"{}")
    batch = next(node.batch for node in plan.root.nodes if node.path == "fan_0__batch")
    assert batch is not None
    async with database.transaction() as writer:
        context = await expiry_context(writer, case)
        node = node_instance.c
        await writer.execute(
            update(node_instance)
            .where(
                node.run_id == case.run_id,
                node.node_path.in_(("fan_0__batch", "sub_one")),
            )
            .values(status="succeeded")
        )
        owner = await writer.scalar(
            select(node.id).where(node.run_id == case.run_id, node.node_path == "fan_0")
        )
        assert isinstance(owner, str)
        await create_items(
            context,
            owner,
            batch,
            canonical_bytes({f"item{i}": {"id": str(i)} for i in range(count)}),
        )
    return case, plan


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "count"), [(32, 0), (16, 2), (16, 3), (16, 16), (3, 2), (3, 3)]
)
async def test_unused_mapped_slots_share_bounded_scheduler_sweeps(
    database: Database, tmp_path: Path, limit: int, count: int
) -> None:
    case, plan = await _after_scatter(database, tmp_path, limit, count)
    _, initial, _ = await case.snapshot(database)
    ids = {str(row["node_path"]): str(row["id"]) for row in initial}
    paths = {f"fan_0__item{i}" for i in range(count)}
    unused = [n.path for n in plan.root.nodes if n.mapped and n.path not in paths]
    settled: list[int] = []
    reads = 0
    work = Work()

    for _ in range(limit + 1):
        async with database.transaction() as writer:
            context = await expiry_context(writer, case)
            with executed_queries(writer) as statements:
                work = await advance_subgraphs(context, plan)
            reads += sum("FROM fan_out_item" in sql for sql, _ in statements)
            skipped_count = await writer.scalar(
                select(func.count()).where(
                    node_instance.c.run_id == case.run_id,
                    node_instance.c.status == "skipped",
                )
            )
        if not work.changed:
            break
        assert skipped_count is not None
        settled.append(skipped_count - sum(settled))
    saved, rows, events = await case.snapshot(database)
    skipped = [row for row in events if row["kind"] == "node.skipped"]
    async with database.read_snapshot() as reader:
        items = (
            (
                await reader.execute(
                    select(fan_out_item).where(fan_out_item.c.run_id == case.run_id)
                )
            )
            .mappings()
            .all()
        )

    assert {row["node_path"] for row in rows if row["status"] == "skipped"} == set(
        unused
    )
    assert {row["child_node_prefix"] for row in items} == paths
    assert all(row["status"] == "pending" and not row["attempts"] for row in items)
    assert all(
        row["attempt_count"] == 0 and row["current_attempt_id"] is None
        for row in rows
        if row["node_path"] in unused
    )
    assert [
        (row["node_instance_id"], row["payload"])
        for row in sorted(skipped, key=lambda row: str(row["id"]))
    ] == [
        (ids[path], {"node_path": path, "reason": "branch_not_selected"})
        for path in unused
    ]
    assert work == Work(
        candidates=tuple(
            (ids[n.path], None)
            for n in plan.root.nodes
            if n.path in (paths or {"fan_0"})
        )
    )
    assert saved["status"] == "running"
    assert database.units_in_flight() == 0
    assert all(1 <= size <= 8 for size in settled)
    assert len(settled) == (len(unused) + 7) // 8
    assert reads <= limit + len(settled) * (count + 1)


@pytest.mark.asyncio
async def test_mapped_sweep_rolls_back_and_yields_to_cancellation(
    database: Database, tmp_path: Path
) -> None:
    case, plan = await _after_scatter(database, tmp_path, 12, 1)
    before = await case.snapshot(database)

    async def interrupted_sweep() -> None:
        async with database.transaction() as writer:
            assert await advance_subgraphs(
                await expiry_context(writer, case), plan
            ) == Work(True)
            raise DeliberateRollback()

    with pytest.raises(DeliberateRollback):
        await interrupted_sweep()
    rolled_back = await case.snapshot(database)
    async with database.transaction() as writer:
        first = await advance_subgraphs(await expiry_context(writer, case), plan)
    async with database.transaction() as writer:
        stopped = await advance_subgraphs(
            await expiry_context(writer, case), plan, cancel=True
        )
    saved, rows, events = await case.snapshot(database)
    async with database.read_snapshot() as reader:
        item = (
            await reader.execute(
                select(fan_out_item.c.status, fan_out_item.c.attempts).where(
                    fan_out_item.c.run_id == case.run_id
                )
            )
        ).one()

    assert before == rolled_back
    assert first == stopped == Work(True)
    assert saved["status"] == "cancelled"
    assert sum(row["status"] == "skipped" for row in rows) == 8
    assert sum(row["status"] == "cancelled" for row in rows) == 5
    assert sum(row["kind"] == "node.skipped" for row in events) == 8
    assert tuple(item) == ("skipped", 0)
    assert database.writer_is_free()
    assert database.units_in_flight() == 0
