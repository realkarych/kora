from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update

from kora.db.connection import Database
from kora.db.graph_version_reads import acquire_graph_version
from kora.db.tables import artifact_version, attempt, node_instance
from kora.engine.attempt_publication import BranchGate, inputs_current, published_input
from kora.engine.branch_selection import BranchFailure, BranchInputs, select_branch
from kora.engine.dependency_settlement import DependencySettlementState
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_version_identity import read_graph_version_identity
from kora.engine.readiness import prepare_readiness
from kora.engine.run_materialization import prepare_run_materialization
from kora.engine.run_promotion import PromotionOutcome
from kora.graph import CompiledGraph, compile_graph
from kora.ir.vcs_ref_json import canonical_bytes
from tests.db.seed import FakeClock, Seeder
from tests.engine.dependency_settlement_support import DependencyCase
from tests.engine.graph_output_cases import child
from tests.engine.join_support import prepared_graph_case
from tests.engine.promotion_support import PromotionCase, insert_pending
from tests.engine.subgraph_support import Loop, loop_ir
from tests.engine.test_graph_execution_contract import LIMITS
from tests.engine.test_readiness import save_readiness_source

EXAMPLE = Path("examples/match-request/graph.py").resolve()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ids", "expected", "failure"),
    [
        (["A"], "link", None),
        (["B"], "review", None),
        ([], None, "config_error"),
        (["A"] * 257, None, "cel_bound_exceeded"),
        (["A" * 4096], None, "cel_bound_exceeded"),
    ],
)
async def test_branch_uses_only_projected_values_and_guards_target_reactivation(
    database: Database, ids: list[str], expected: str | None, failure: str | None
) -> None:
    compiled = compile_graph(EXAMPLE)
    assert isinstance(compiled, CompiledGraph)
    raw = compiled.document
    graph = child(raw, "graph")
    graph["params"] = {
        "type": "object",
        "properties": {"key": {"type": "string"}},
        "required": ["key"],
    }
    child(graph, "nodes", "decide", "config")["cases"] = [
        {"when": "inputs.choice.ids[0] == params.key", "to": ["link"]}
    ]
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        scope = GraphResourceScope(
            namespace, await seed.graph(namespace), seed.new_id()
        )
    checked = await save_readiness_source(database, scope, raw)
    readiness = prepare_readiness(
        checked, max_ir_bytes=LIMITS.resources.logical.ir_bytes
    )
    materialization = prepare_run_materialization(
        checked, max_ir_bytes=LIMITS.resources.logical.ir_bytes, max_top_level_nodes=4
    )
    async with database.transaction() as writer:
        seed = Seeder(writer)
        promotion = await insert_pending(
            writer,
            PromotionCase(
                scope,
                checked.pin,
                materialization,
                seed.new_id(),
                seed.new_id(),
                FakeClock(),
                seed.generator,
            ),
        )
    assert await promotion.promote(database) is PromotionOutcome.APPLIED
    run_id = promotion.run_id
    summary = canonical_bytes({"ids": [*ids]})
    digest = sha256(summary).hexdigest()
    inputs = BranchInputs(summary, {"key": "A", "irrelevant": "x" * 5000})
    async with database.transaction() as writer:
        seed = Seeder(writer)
        acquired = await acquire_graph_version(
            writer,
            namespace,
            scope.graph_id,
            scope.version_id,
            max_encoded_bytes=LIMITS.identity.max_encoded_bytes,
        )
        assert acquired is not None
        version = read_graph_version_identity(
            acquired, checked.pin, limits=LIMITS.identity
        )
        nodes = {
            row.node_path: row.id
            for row in await writer.execute(
                select(node_instance).where(node_instance.c.run_id == run_id)
            )
        }
        worker_id = await seed.worker(await seed.token("a" * 64, kind="worker"))
        source = await seed.attempt(nodes["find"], "succeeded")
        await writer.execute(
            update(attempt).where(attempt.c.id == source).values(worker_id=worker_id)
        )
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == nodes["find"])
            .values(status="succeeded", current_attempt_id=source, attempt_count=1)
        )
        await writer.execute(
            insert(artifact_version).values(
                id=seed.new_id(),
                run_id=run_id,
                node_instance_id=nodes["find"],
                attempt_id=source,
                output_name="summary",
                type_name="StructuredOutput",
                contract_digest="a" * 64,
                validation_result={"outcome": "valid"},
                digest_selection={"fields": [""]},
                digest=digest,
                payload_digest=digest,
                size=len(summary),
                status="published",
                payload_state="present",
                worker_id=worker_id,
                **seed.stamps(),
            )
        )
        published = await published_input(
            writer, run_id, "find", "agent", "summary", "StructuredOutput"
        )
        assert published is not None
    case = DependencyCase(promotion, readiness, nodes)
    gate = BranchGate("decide", "link", "choice")
    owner = next(step for step in readiness.nodes if step.path == "decide")
    group = BranchGate(
        "decide",
        "link",
        "choice",
        sources=owner.inputs,
        choices=(("link",), ("review",)),
    )

    async with database.transaction() as writer:
        pending = await inputs_current(writer, run_id, (published,), (gate,))
        before = await inputs_current(writer, run_id, (), (group,))
        context = await case.context(writer)
        selected = await select_branch(
            context, version, LIMITS.projection, inputs, source, nodes["decide"]
        )
    states = {path: await case.settle(database, path) for path in ("link", "review")}
    _, rows, events = await promotion.snapshot(database)
    async with database.transaction() as writer:
        active = await inputs_current(writer, run_id, (published,), (gate,))
        selected_group = await inputs_current(writer, run_id, (), (group,))
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == nodes["decide"])
            .values(consumed_versions={"choice": source})
        )
        altered = await inputs_current(writer, run_id, (published,), (gate,))
        changed = await inputs_current(writer, run_id, (), (group,))

    if failure is not None:
        assert isinstance(selected, BranchFailure)
        assert selected.reason == failure
    else:
        assert selected == expected
    assert not before
    assert not changed
    assert selected_group is (expected == "link")
    assert not pending
    assert not altered
    assert active is (expected == "link")
    saved = {row["node_path"]: row for row in rows}
    assert saved["decide"]["consumed_versions"] == {"choice": published.version_id}
    if expected is None:
        assert saved["decide"]["status"] == "failed"
        assert saved["decide"]["branch_selection"] is None
        assert any(
            row["kind"] == "node.failed"
            and row["payload"] == {"node_path": "decide", "reason": failure}
            for row in events
        )
    for path, state in states.items():
        if path == expected:
            assert state is DependencySettlementState.UNCHANGED
            assert saved[path]["status"] == "pending"
        else:
            assert state is DependencySettlementState.SETTLED
            assert saved[path]["status"] == (
                "skipped" if expected else "upstream_failed"
            )
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_subgraph_branch_projection_preserves_cel_limit_reason(
    database: Database,
) -> None:
    ir = loop_ir(2, "10m")
    nodes = child(ir, "graph", "subgraphs", "trial", "nodes")
    schema = child(nodes, "find", "config", "output_schema")
    schema["required"] = ["stop", "left", "ids"]
    child(schema, "properties")["ids"] = {
        "type": "array",
        "items": {"type": "string"},
    }
    child(nodes, "decide", "config")["cases"] = [
        {"when": "size(inputs.choice.ids) == 1", "to": ["left"]}
    ]
    graph = await prepared_graph_case(database, ir, "loop", 2, subgraph_retries=True)
    loop = Loop(graph, database, {})
    assert await loop.step()
    assert await loop.step()
    await loop.finish("loop@1.seed")
    assert await loop.step()
    ids = b",".join([b'"A"'] * 254)
    await loop.finish("loop@1.find", b'{"left":true,"stop":true,"ids":[' + ids + b"]}")

    changed = await loop.step()
    _, rows, events = await graph.promotion.snapshot(database)

    assert changed
    decision = next(row for row in rows if row["node_path"] == "loop@1.decide")
    assert decision["status"] == "failed"
    assert decision["branch_selection"] is None
    assert [row["payload"] for row in events if row["kind"] == "node.failed"] == [
        {"node_path": "loop@1.decide", "reason": "cel_bound_exceeded"}
    ]
    assert database.units_in_flight() == 0
