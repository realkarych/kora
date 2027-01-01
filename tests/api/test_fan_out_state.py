import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.bootstrap import initialize
from kora.db.connection import Database
from kora.db.tables import (
    artifact_lineage,
    attempt_dispatcher,
    fan_out_item,
    graph_state_entry,
    node_instance,
    run_inputs,
    wait,
)
from kora.engine.fan_out import unseen
from kora.engine.staging_maintenance import StagingMaintenance
from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.json import JsonObject, JsonValue
from kora.ir.transforms import InvalidTransform, transform
from kora.models.graphs import OpaqueObject
from kora.models.run_cancellation import CancelRunRequest
from kora.models.runs import TriggerRequest
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_directory
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_mcp import tool, tools
from tests.api.personal_wave2_support import Workflow
from tests.api.test_infra_graphs_e2e import start_run
from tests.api.test_personal_extensions import LocalService, worker
from tests.api.test_personal_publication import submission
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.seed import START, Seeder

__all__ = ["api_capture", "preparer", "storage_dir"]
CODE = """
from pydantic import BaseModel
from kora.graph import (graph, Runtime, Input, PARAMS, node, subgraph, Export,
    select, Project, Copy, Rotation, RotationTarget)

class Message(BaseModel):
    id: str

@subgraph
def process():
    result=node.transform("copy",inputs=[Input("item",PARAMS)],op=Project([Copy("id","item.id")]),output_schema=Message)
    return Export("result",result.output)

@graph(namespace="default",runtime=Runtime.LOCAL,rotation=Rotation(targets=[RotationTarget(id="api",params={}),RotationTarget(id="ui",params={})]))
def batch():
    source=node.state_filter("unseen",items=select(PARAMS,"items"),state_key="seen")
    result=node.fan_out("analysis",items=select(source.output,"items"),body=process,max_items=3,max_parallel=2,skip_failures=True,state_key="seen")
    top=node.rank("top",items=select(result.output,"items"),limit=2,dedup_by="id")
"""


@pytest.mark.asyncio
async def test_state_filter_at_same_timestamp(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder.at(writer, START)
        namespace = await seed.namespace()
        graph = await seed.graph(namespace)
        version = await seed.graph_version(graph)
        first = await seed.run(namespace, graph, version)
        entry = insert(graph_state_entry).values(
            namespace_id=namespace, graph_id=graph, state_key="seen", value_json={}
        )
        await writer.execute(
            entry.values(entry_key="prior", last_run_id=first, **seed.stamps())
        )
        await writer.execute(entry.values(entry_key="unowned", **seed.stamps()))
    async with database.transaction() as writer:
        seed = replace(seed, connection=writer)
        second = await seed.run(namespace, graph, version)
        await writer.execute(
            entry.values(entry_key="current", last_run_id=second, **seed.stamps())
        )
        seed.clock.advance(1)
        await writer.execute(entry.values(entry_key="later", **seed.stamps()))

    async with database.read_snapshot() as reader:
        result = await unseen(
            reader,
            namespace,
            second,
            "seen",
            "id",
            ["prior", "unowned", "current", "later", "new"],
        )

    assert result == {"items": ["current", "later", "new"]}


@pytest.mark.asyncio
async def test_state_and_rotation(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    request = submission(storage_dir / "graph.py", CODE, "batch")
    params: JsonObject = {"items": [{"id": "a"}, {"id": "b"}]}

    async with (
        running_app(service.application(preparer)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
    ):
        await client.deploy("default", request)
        first = await start_run(client, "batch", "first", params)
        output = (await client.get_run_result("default", first)).response.output
        rotation = await client.get_rotation("default", "batch")
        state = await client.get_graph_state("default", "batch")
        environment = {
            "KORA_URL": url,
            "KORA_TOKEN": issued.cli_credential,
            "KORA_NAMESPACE": "default",
        }
        async with tools(url, issued, "operating") as session:
            for operation, expected in (("state", state), ("rotation", rotation)):
                cli = await kora([operation, "show", "batch", "--json"], environment)
                mcp = await tool(
                    session,
                    f"kora_{operation}_show",
                    {"namespace": "default", "graph": "batch"},
                )
                assert cli.code == 0
                assert json.loads(cli.stdout) == mcp == expected.document
        second = await start_run(client, "batch", "next", params)
        repeated = (await client.get_run_result("default", second)).response.output
    async with database.read_snapshot() as reader:
        rows = (await reader.execute(select(fan_out_item.c.status))).all()

        inputs = set(
            await reader.scalars(
                select(artifact_lineage.c.consumed_artifact_version_id).where(
                    artifact_lineage.c.input_name.in_(("item0", "item1"))
                )
            )
        )
        outputs = set(
            await reader.scalars(select(fan_out_item.c.result_artifact_version_id))
        )

    assert inputs == outputs
    assert len(outputs) == 2
    assert output == {"items": [{"id": "a"}, {"id": "b"}]}
    assert rotation.document["next_target_id"] == "ui"
    entries = state.document["entries"]
    assert isinstance(entries, list)
    assert {str(row["entry_key"]) for row in entries if isinstance(row, dict)} == {
        "a",
        "b",
    }
    assert repeated == {"items": []}
    assert rows == [("succeeded",), ("succeeded",)]


@pytest.mark.parametrize(
    "bad",
    [
        "max_items=65",
        "max_parallel=9",
        "max_parallel=0",
        "max_items=0",
        "max_items=True",
    ],
)
def test_reject_invalid_limit(tmp_path: Path, bad: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(CODE.replace("max_items=3,max_parallel=2", bad))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)


def test_rank_and_collect_are_stable() -> None:
    groups: JsonObject = {
        "batch": {"item0": "a", "item1": "b", "item2": "c"},
        "item2": {"ideas": [{"key": "a", "score": 4}, {"key": "b", "score": 5}]},
        "item0": {
            "ideas": [
                {"key": "a", "score": 1},
                {"key": "c", "score": 5},
                {"key": "d", "score": 0},
            ]
        },
    }
    options: JsonObject = {"limit": 3, "skip_failures": True}
    ports = ["batch", "item0", "item1", "item2"]

    values = transform("collect", options, ports, groups)
    ranked = transform(
        "rank",
        {"limit": 3, "score": "score", "dedup_by": "key", "flatten": "ideas"},
        ["items"],
        values,
    )

    assert values == {"items": [groups["item0"], groups["item2"]]}
    assert ranked == {
        "items": [
            {"key": "c", "score": 5},
            {"key": "b", "score": 5},
            {"key": "a", "score": 4},
        ]
    }
    with pytest.raises(InvalidTransform, match="item_failure"):
        transform("collect", options, ports, {"batch": groups["batch"]})
    with pytest.raises(InvalidTransform, match="item_failure"):
        transform("collect", {"limit": 3, "skip_failures": False}, ports, groups)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("mixed", ["failed", "succeeded"]),
        ("strict", ["failed", "skipped"]),
        ("all", ["failed", "failed"]),
        ("overflow", []),
    ],
)
async def test_fan_out_failures(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    case: str,
    expected: list[str],
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    source = CODE.replace('"item.id"', '"item.value"').replace(
        "max_parallel=2", "max_parallel=1"
    )
    if case == "strict":
        source = source.replace("skip_failures=True", "skip_failures=False")
    request = submission(storage_dir / "graph.py", source, "batch")
    items: list[JsonValue] = [
        {"id": "a"},
        {"id": "b", "value": "ok"} if case != "all" else {"id": "b"},
    ]
    if case == "overflow":
        items.extend([{"id": "c"}, {"id": "d"}])

    async with (
        running_app(service.application(preparer)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
    ):
        await client.deploy("default", request)
        run = await start_run(
            client, "batch", case, {"items": items}, fails=case != "mixed"
        )
        if case == "mixed":
            assert (await client.get_run_result("default", run)).response.output == {
                "items": [{"id": "ok"}]
            }
    async with database.read_snapshot() as reader:
        rows = list(
            await reader.scalars(
                select(fan_out_item.c.status).order_by(fan_out_item.c.item_index)
            )
        )
        saved = list(await reader.scalars(select(graph_state_entry.c.entry_key)))

    assert rows == expected
    assert saved == (["b"] if case == "mixed" else [])


MAPPED = """from pydantic import BaseModel
from kora.graph import (
    PARAMS, Export, Harness, Input, Runtime, graph, node, select, subgraph,
)
from kora.policy import Retry

class Row(BaseModel):
    id: str

class Batch(BaseModel):
    items: list[Row]

@subgraph
def read() -> Export:
    item = node.agent(
        "read", harness=Harness.CODEX, prompt="inspect", inputs=[Input("row", PARAMS)],
        output_schema=Row, retry=Retry(max_attempts=2),
    )
    return Export("result", item.summary)

@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow() -> None:
    seed = node.agent(
        "seed", harness=Harness.CODEX, prompt="seed", inputs=[Input("data", PARAMS)],
        output_schema=Batch,
    )
    mapped = node.fan_out(
        "mapped", items=select(seed.summary, "items"), body=read, max_items=2,
        max_parallel=1, state_key="processed",
    )
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [False, True])
async def test_reopen_branch_controlled_fan_out_with_old_admission_wait(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    selected: bool,
) -> None:
    graph = (
        MAPPED.replace("Runtime, graph,", "Runtime, branch, graph,")
        + """
    gate_input = node.rank("decision", items=select(seed.summary, "items"), limit=2)
    kept = node.rank("kept", items=select(seed.summary, "items"), limit=2)
    branch("gate", inputs=[Input("rows", gate_input.output)],
           when="size(inputs.rows.items) > 1", then=mapped, otherwise=kept)
"""
    )
    rows: list[JsonValue] = [{"id": "a"}]
    if selected:
        rows.append({"id": "b"})
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {"seed": [{"items": rows}], "inspect": [{"id": "a"}, {"id": "b"}]},
    )
    async with flow.serve(graph, stop_after="seed") as (_, db):
        await flow.until("seed")
        async with db.transaction() as writer:
            key = Seeder(writer).new_id()
            now = SystemClock().now()
            owner = (
                await writer.execute(
                    update(node_instance)
                    .where(
                        node_instance.c.run_id == flow.run_id[4:],
                        node_instance.c.node_path == "mapped__batch",
                        node_instance.c.status == "pending",
                    )
                    .values(status="waiting", updated_at=now)
                    .returning(node_instance.c.id)
                )
            ).scalar_one()
            await writer.execute(
                insert(wait).values(
                    id=key,
                    node_instance_id=owner,
                    kind="admission",
                    status="open",
                    wake_at=now + timedelta(seconds=1),
                    reason={
                        "version": 1,
                        "observed_at": now.isoformat(timespec="microseconds"),
                        "kind": "concurrency_limit",
                        "scope": {"kind": "global", "id": None},
                        "limit_name": "max_running_attempts",
                        "limit": 1,
                        "used": 1,
                        "source_graph_version_id": None,
                    },
                    created_at=now,
                    updated_at=now,
                )
            )

    async with flow.serve() as (client, db):
        states = await flow.finished(db)
        result = (await client.get_run_result("default", flow.run_id)).response
        async with db.read_snapshot() as reader:
            closed = await reader.scalar(select(wait.c.status).where(wait.c.id == key))
            seen = list(
                await reader.scalars(
                    select(graph_state_entry.c.entry_key).order_by(
                        graph_state_entry.c.entry_key
                    )
                )
            )

    assert result.status == "succeeded"
    assert closed == ("satisfied" if selected else "cancelled")
    assert seen == (["a", "b"] if selected else [])
    expected = ("succeeded", 1) if selected else ("skipped", 0)
    for name in ("mapped__batch", "mapped__item0", "mapped__item1", "mapped"):
        assert states[name] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["pending", "early_skip", "gate_error"])
async def test_reopen_fan_out_with_old_skip_order(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    scenario: str,
) -> None:
    early_skip = scenario != "pending"
    prefix = MAPPED.split("    mapped =")[0]
    graph = (
        prefix.replace("Runtime, graph,", "Runtime, branch, graph,")
        + """
    rows = node.rank("rows", items=select(seed.summary, "items"), limit=2)
    other = node.rank("other", items=select(seed.summary, "items"), limit=2)
    branch("first", inputs=[Input("rows", seed.summary)],
           when="size(inputs.rows.items) > 1", then=other, otherwise=rows)
    mapped = node.fan_out(
        "mapped", items=select(rows.output, "items"), body=read, max_items=2,
        max_parallel=1, state_key="processed",
    )
    more = node.rank("more", items=select(seed.summary, "items"), limit=2)
    gate_input = node.rank("decision", items=select(more.output, "items"), limit=2)
    kept = node.rank("kept", items=select(seed.summary, "items"), limit=2)
    branch("gate", inputs=[Input("rows", gate_input.output)],
           when="size(inputs.rows.items) == 0", then=mapped, otherwise=kept)
"""
    )
    if scenario == "gate_error":
        graph = (
            graph.replace(
                "size(inputs.rows.items) == 0", "inputs.rows.items[9].id == 'a'"
            )
            + """
    independent = node.rank(
        "independent", items=select(gate_input.output, "items"), limit=2
    )
"""
        )
    rows: list[JsonValue] = [{"id": "a"}]
    if early_skip:
        rows.append({"id": "b"})
    flow = Workflow(storage_dir, api_capture, preparer, {"seed": [{"items": rows}]})
    stop = "seed" if early_skip else "decision"
    members = ("mapped__batch", "mapped__item0", "mapped__item1")
    restored = members if early_skip else (*members, "mapped")
    previous = "skipped" if early_skip else "pending"
    async with flow.serve(graph, stop_after=stop) as (_, db):
        await flow.until(stop)
        async with db.transaction() as writer:
            cols = node_instance.c
            nodes = await writer.scalars(
                update(node_instance)
                .where(
                    cols.run_id == flow.run_id[4:],
                    cols.node_path.in_(restored),
                    cols.status == ("pending" if early_skip else "skipped"),
                    cols.attempt_count == 0,
                    cols.current_attempt_id.is_(None),
                )
                .values(status=previous)
                .returning(cols.node_path)
            )
            assert set(nodes) == set(restored)
        service = LocalService(
            db, storage_dir / "unused", SystemClock(), api_capture.diagnostics
        )
        limits = service.profile.limits
        maintenance = StagingMaintenance(
            db,
            limits.expiry,
            limits.snapshot.sources.attempt_row,
            service.clock.now,
            service.identifiers,
            "local",
            personal_codex=True,
        )

        progress = await maintenance.settle_marked(
            flow.run_id[4:],
            deadline=asyncio.get_running_loop().time() + 10,
            stopped=lambda: False,
        )
        async with db.read_snapshot() as reader:
            kept = await reader.scalar(
                select(cols.status).where(
                    cols.run_id == flow.run_id[4:],
                    cols.node_path == "kept",
                )
            )
    async with flow.serve() as (client, db):
        states = await flow.finished(db)
        if scenario == "gate_error":
            outcome = (await flow.conflict(client))["reason"]
        else:
            outcome = (
                await client.get_run_result("default", flow.run_id)
            ).response.status
        async with db.read_snapshot() as reader:
            seen = await reader.scalar(select(graph_state_entry.c.entry_key))

    assert seen is None
    assert progress is not early_skip
    assert kept == "pending"
    for name in members:
        assert states[name] == ("skipped", 0)
    if scenario == "gate_error":
        assert outcome == "run_failed"
        assert states["gate"] == ("failed", 0)
        assert states["mapped"] == ("upstream_failed", 0)
        assert states["independent"] == ("succeeded", 1)
    else:
        assert outcome == "succeeded"
        assert states["kept"] == ("succeeded", 1)
        assert states["mapped"] == ("skipped", 0)


@pytest.mark.asyncio
async def test_retry_one_item_after_restart(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {
            "seed": [{"items": [{"id": "a"}, {"id": "b"}]}],
            "inspect": [{"id": "a"}, {}, {"id": "b"}],
        },
    )

    async with flow.serve(MAPPED, stop_after="mapped__item0"):
        await flow.until("mapped__item0")
    async with flow.serve() as (client, db):
        states = await flow.finished(db)
        output = (await client.get_run_result("default", flow.run_id)).response.output
        async with db.read_snapshot() as reader:
            counts = list(
                await reader.scalars(
                    select(fan_out_item.c.attempts).order_by(fan_out_item.c.item_index)
                )
            )

    assert states["mapped__item0"] == ("succeeded", 1)
    assert states["mapped__item1"] == ("succeeded", 2)
    assert counts == [1, 2]
    assert output == {"items": [{"id": "a"}, {"id": "b"}]}
    assert len(flow.turns) == 4


@pytest.mark.asyncio
async def test_cancel_mapped_agent_releases_capacity(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    barrier = storage_dir / "started"
    barrier.mkdir()
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {"seed": [{"items": [{"id": "a"}, {"id": "b"}]}], "inspect": [{"id": "a"}]},
        blocked="inspect",
        barrier=(str(barrier), 2),
    )

    async with flow.serve(MAPPED) as (client, db):
        while not any(barrier.iterdir()):
            await asyncio.sleep(0.01)
        preview = (
            await client.preview_run_cancellation("default", flow.run_id)
        ).response
        await client.cancel_run(
            "default", flow.run_id, CancelRunRequest(revision=preview.revision)
        )
        (barrier / "release").touch()
        await flow.until("mapped__item0")
        states = await flow.finished(db)
        async with db.read_snapshot() as reader:
            statuses = list(await reader.scalars(select(fan_out_item.c.status)))
            unseen = await reader.scalar(select(graph_state_entry.c.entry_key))
            grants = await reader.scalar(
                select(attempt_dispatcher.c.id).where(
                    attempt_dispatcher.c.closed_at.is_(None)
                )
            )

    assert statuses == ["skipped", "skipped"]
    assert states["mapped__item1"] == ("cancelled", 0)
    assert unseen is None
    assert grants is None


@pytest.mark.asyncio
async def test_concurrent_rotation_and_receipt_replay(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    request = submission(storage_dir / "graph.py", CODE, "batch")
    trigger = TriggerRequest(params=OpaqueObject({"items": []}))

    async with (
        running_app(service.application(preparer)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
    ):
        await client.deploy("default", request)
        accepted = await asyncio.gather(
            *(
                client.trigger("default", "batch", trigger, key)
                for key in ("left", "right")
            )
        )
        replay = await client.trigger("default", "batch", trigger, "left")
        snapshot = await client.get_rotation("default", "batch")
        async with database.read_snapshot() as reader:
            values = list(await reader.scalars(select(run_inputs.c.params)))

    assert accepted[0].response == replay.response
    assert snapshot.document["selection_count"] == 2
    assert snapshot.document["next_target_id"] == "api"
    assert {json.loads(value)["_rotation"]["id"] for value in values} == {"api", "ui"}


def test_full_width_and_no_nesting(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(CODE.replace("max_items=3,", ""))
    nested = tmp_path / "nested.py"
    nested.write_text(
        CODE.replace(
            "    result=node.transform(",
            '    inner=node.fan_out("inner",items=select(PARAMS,"children"),'
            "body=process)\n    result=node.transform(",
        )
    )

    compiled = compile_graph(path)
    rejected = compile_graph(nested)

    assert isinstance(compiled, CompiledGraph), compiled
    assert isinstance(rejected, CompileFindings)


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_in_flight_siblings(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer, fails: bool
) -> None:
    path = storage_dir / "ready"
    path.mkdir()
    source = (
        MAPPED.replace(
            "PARAMS, Export, Harness", "PARAMS, Export, Constant, Project, Harness"
        )
        .replace("max_parallel=1", "max_parallel=2")
        .replace("seed.summary", "seed.output")
        .replace("max_attempts=2", "max_attempts=1")
    )
    source = (
        source[: source.index("    seed =")]
        + """
    seed=node.transform("seed", inputs=[Input("data", PARAMS)],
        op=Project([Constant("items",[{"id":"a"},{"id":"b"}])]),output_schema=Batch)
"""
        + source[source.index("    mapped =") :]
    )

    class Pair(Workflow):
        def answer(self, prompt: str) -> tuple[str, tuple[str, int] | None]:
            if '"id":"a"' in prompt:
                return '{"id":"a"}', (str(path), 2)
            return ("{}" if fails else '{"id":"b"}'), None

    flow = Pair(storage_dir, api_capture, preparer, {}, slots=2)

    async with flow.serve(source) as (client, db):
        await flow.until("mapped__item1")
        (path / "release").touch()
        states = await flow.finished(db)
        async with db.read_snapshot() as reader:
            grants = await reader.scalar(
                select(attempt_dispatcher.c.id).where(
                    attempt_dispatcher.c.closed_at.is_(None)
                )
            )
            items = list(
                await reader.scalars(
                    select(fan_out_item.c.status).order_by(fan_out_item.c.item_index)
                )
            )
        if not fails:
            result = (await client.get_run_result("default", flow.run_id)).response
            assert result.output == {"items": [{"id": "a"}, {"id": "b"}]}

    assert states["mapped__item0"] == ("cancelled" if fails else "succeeded", 1)
    assert items == (["skipped", "failed"] if fails else ["succeeded", "succeeded"])
    assert grants is None
