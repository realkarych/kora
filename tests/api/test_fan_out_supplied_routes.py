import asyncio
import copy
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import insert, select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.bootstrap import initialize
from kora.db.connection import Database
from kora.db.tables import fan_out_item, graph_state_entry, node_instance, wait
from kora.graph import CompiledGraph, compile_graph
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject, JsonObjectField
from kora.ir.personal_dag import dag_issue, personal_extension
from kora.ir.personal_extensions import Signal
from kora.ir.topology import CommandNode
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.run_cancellation import CancelRunRequest, SignalRequest
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_directory
from kora.standalone.personal_exchange import PersonalClient
from kora.standalone.personal_worker import PersonalWorker
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.support import lifespan
from tests.api.test_infra_graphs_e2e import start_run
from tests.api.test_personal_extensions import LocalService, until, worker
from tests.db.seed import Seeder

__all__ = ["api_capture", "preparer", "storage_dir"]
ROUTED = """
from pydantic import BaseModel
from kora.graph import (
    Constant, Copy, Export, Input, PARAMS, Project, Runtime, branch, graph, node,
    select, subgraph,
)

class Message(BaseModel):
    id: str

class Flag(BaseModel):
    run: bool
    collect: bool

class Batch(BaseModel):
    items: list[Message]

@subgraph
def process():
    result = node.transform("copy", inputs=[Input("item", PARAMS)],
        op=Project([Copy("id","item.id")]), output_schema=Message)
    return Export("result", result.output)

@graph(namespace="default", runtime=Runtime.LOCAL)
def batch():
    source = node.state_filter("unseen", items=select(PARAMS,"items"), state_key="seen")
    result = node.fan_out("analysis", items=select(source.output,"items"), body=process,
        max_items=3, max_parallel=2, skip_failures=True, state_key="seen")
    flag = node.transform("flag", inputs=[Input("data", PARAMS)],
        op=Project([Copy("run","data.run"), Copy("collect","data.collect")]),
        output_schema=Flag)
    fallback = node.transform("fallback", inputs=[Input("data", PARAMS)],
        op=Project([Constant("items", [])]), output_schema=Batch)
    branch("gate", inputs=[Input("flag", flag.output)],
        when="inputs.flag.run", then=result, otherwise=fallback)
"""


def supplied_ir(path: Path, mode: str, source: str = ROUTED) -> JsonObject:
    if mode == "item":
        source = (
            source.replace(
                '    source = node.state_filter("unseen", '
                'items=select(PARAMS,"items"), state_key="seen")\n',
                "",
            )
            .replace('select(source.output,"items")', 'select(PARAMS,"items")')
            .replace("max_items=3, max_parallel=2", "max_items=1, max_parallel=1")
        )
    if mode == "fallback_needs_batch":
        source = source.replace(
            "max_items=3, max_parallel=2", "max_items=1, max_parallel=1"
        )
    path.write_text(source)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    doc = copy.deepcopy(compiled.document)
    nodes = cast(dict[str, JsonObject], cast(JsonObject, doc["graph"])["nodes"])
    gate = nodes["gate"]
    cfg = cast(JsonObject, gate["config"])
    cases = cast(list[JsonObject], cfg["cases"])
    nodes["analysis__batch"]["depends_on"] = ["gate"]
    if mode == "item":
        cases[0]["to"] = ["analysis", "analysis__item0"]
        nodes["analysis__item0"]["depends_on"] = ["gate"]
        nodes["analysis__batch"].pop("depends_on")
    elif mode in ("fallback_needs_batch", "optional_fallback"):
        nodes["analysis__batch"].pop("depends_on")
        fallback_inputs = cast(dict[str, JsonObject], nodes["fallback"]["inputs"])
        fallback_inputs["data"] = {
            "from": "analysis__batch",
            "type": "StructuredOutput",
            "output": "output",
        }
        if mode == "optional_fallback":
            fallback_inputs["data"]["optional"] = True
            nodes["fallback"]["trigger_rule"] = "one_success"
    elif mode in ("read_batch", "nested_batch"):
        if mode == "nested_batch":
            outer = copy.deepcopy(gate)
            outer["config"] = {
                "cases": [{"when": "inputs.flag.collect", "to": ["gate"]}],
                "else": ["outer_other"],
            }
            nodes["outer"] = outer
            nodes["outer_other"] = {
                **copy.deepcopy(nodes["fallback"]),
                "depends_on": ["outer"],
            }
            gate["depends_on"] = ["outer"]
        nodes["analysis__batch"].pop("depends_on")
        gate_inputs = cast(dict[str, JsonObject], gate["inputs"])
        gate_inputs["batch"] = {
            "from": "analysis__batch",
            "type": "StructuredOutput",
            "output": "output",
        }
    elif mode == "scatter_only":
        cases[0]["to"] = ["analysis__batch"]
        nodes["analysis"].pop("depends_on", None)
    elif mode == "grouped_both":
        cases[0]["to"] = ["analysis__batch", "analysis"]
    elif mode in ("separate_branches", "optional_batch"):
        if mode == "optional_batch":
            inputs = cast(dict[str, JsonObject], nodes["analysis"]["inputs"])
            inputs["batch"]["optional"] = True
        nodes["alt"] = {**copy.deepcopy(nodes["fallback"]), "depends_on": ["gate"]}
        cases[0]["to"], cfg["else"] = ["analysis__batch"], ["alt"]
        collect = copy.deepcopy(gate)
        collect["config"] = {
            "cases": [{"when": "inputs.flag.collect", "to": ["analysis"]}],
            "else": ["fallback"],
        }
        nodes["collect_gate"] = collect
        nodes["analysis"]["depends_on"] = ["collect_gate"]
        nodes["fallback"]["depends_on"] = ["collect_gate"]
    elif mode == "incompatible_same_branch":
        cases[0]["to"], cfg["else"] = ["analysis__batch"], ["analysis"]
        nodes.pop("fallback")
    return doc


async def _observe(
    db: Database, run_id: str
) -> tuple[list[str], list[str], tuple[str, str]]:
    fi, gs, ni = fan_out_item.c, graph_state_entry.c, node_instance.c
    async with db.read_snapshot() as r:
        items = list(
            await r.scalars(
                select(fi.status).where(fi.run_id == run_id[4:]).order_by(fi.item_index)
            )
        )
        saved = list(await r.scalars(select(gs.entry_key).order_by(gs.entry_key)))
        q = select(ni.node_path, ni.status).where(ni.run_id == run_id[4:])
        status = dict((await r.execute(q)).all())
    return items, saved, (status["analysis__batch"], status["analysis"])


@pytest.mark.parametrize(
    ("mode", "accepted"),
    [
        ("item", True),
        ("optional_batch", True),
        ("optional_fallback", True),
        ("read_batch", True),
        ("nested_batch", True),
        ("scatter_only", True),
        ("grouped_both", True),
        ("separate_branches", True),
        ("incompatible_same_branch", False),
        ("fallback_needs_batch", False),
    ],
)
def test_supplied_fan_out_route_validation(
    tmp_path: Path, mode: str, accepted: bool
) -> None:
    graph = GraphDocument.model_validate(supplied_ir(tmp_path / "graph.py", mode)).graph

    issue = dag_issue(graph)

    assert (issue is None) is accepted, issue


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "scatter_only",
        "grouped_both",
        "separate_branches",
        "item",
        "optional_batch",
        "optional_fallback",
        "read_batch",
        "nested_batch",
    ],
)
async def test_supplied_fan_out_route_execution(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    mode: str,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    ir = supplied_ir(storage_dir / "graph.py", mode)
    req = DeployRequest(graph="batch", ir=OpaqueObject(ir), resources=())
    identities = ["a"] if mode == "item" else ["a", "b"]
    items: JsonObject = {"items": [{"id": key} for key in identities]}

    app = service.application(preparer)
    alternate = None

    async with (
        lifespan(app),
        worker(service),
        KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as client,
    ):
        await client.deploy("default", req)
        skip_id = await start_run(
            client,
            "batch",
            f"{mode}-skip",
            {**items, "run": False, "collect": mode != "nested_batch"},
        )
        skipped_result = (await client.get_run_result("default", skip_id)).response
        skip_out = skipped_result.output
        skipped = await _observe(database, skip_id)
        if mode == "separate_branches":
            other = await start_run(
                client,
                "batch",
                "skip-collector",
                {**items, "run": True, "collect": False},
            )
            alternate = await _observe(database, other)
        run_id = await start_run(
            client, "batch", f"{mode}-run", {**items, "run": True, "collect": True}
        )
        run_out = (await client.get_run_result("default", run_id)).response.output
        ran = await _observe(database, run_id)

    if mode in ("read_batch", "nested_batch"):
        assert skipped == (["skipped", "skipped"], [], ("succeeded", "skipped"))
    else:
        assert skipped == ([], [], ("skipped", "skipped"))
    if mode == "separate_branches":
        assert alternate == skipped
    elif mode == "nested_batch":
        assert skipped_result.node_path == "analysis__batch"
        assert skip_out == {"item0": {"id": "a"}, "item1": {"id": "b"}}
    else:
        assert skip_out == {"items": []}
    assert ran == (
        ["succeeded"] * len(identities),
        identities,
        ("succeeded", "succeeded"),
    )
    assert run_out == items


@pytest.mark.asyncio
async def test_recorded_scatter_skip_precedes_collector_decision(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    raw = supplied_ir(storage_dir / "graph.py", "separate_branches")
    nodes = cast(dict[str, JsonObject], cast(JsonObject, raw["graph"])["nodes"])
    gate_inputs = cast(dict[str, JsonObject], nodes["collect_gate"]["inputs"])
    later = copy.deepcopy(nodes["flag"])
    later["inputs"] = {"data": copy.deepcopy(gate_inputs["flag"])}
    gate_inputs["flag"]["from"] = "later"
    nodes["later"] = later
    request = DeployRequest(graph="batch", ir=OpaqueObject(raw), resources=())
    members = ("analysis__batch", *(f"analysis__item{i}" for i in range(3)))
    completed: set[str] = set()

    async def restore_skip(claim: WorkerClaim) -> None:
        completed.add(claim.node_path)
        if (
            claim.node_path not in ("flag", "unseen")
            or not {"flag", "unseen"} <= completed
        ):
            return
        async with database.transaction() as writer:
            node = node_instance.c
            old = await writer.scalars(
                update(node_instance)
                .where(
                    node.run_id == claim.run_id,
                    node.node_path.in_(members),
                    node.status == "pending",
                    node.attempt_count == 0,
                )
                .values(status="skipped")
                .returning(node.node_path)
            )
            assert set(old) == set(members)
            assert (
                await writer.scalar(
                    select(node.status).where(
                        node.run_id == claim.run_id,
                        node.node_path == "collect_gate",
                    )
                )
                == "pending"
            )

    class EarlierWorker(PersonalWorker):
        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            await super().execute(client, claim)
            await restore_skip(claim)

    class EarlierService(LocalService):
        worker_type = EarlierWorker

    service = EarlierService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    application = service.application(preparer)
    async with (
        lifespan(application),
        worker(service),
        KoraClient(
            "http://127.0.0.1", issued.cli_credential, asgi_app=application
        ) as client,
    ):
        await client.deploy("default", request)

        run_id = await start_run(
            client,
            "batch",
            "earlier-skip",
            {"items": [{"id": "a"}], "run": False, "collect": False},
        )
        result = (await client.get_run_result("default", run_id)).response
        observed = await _observe(database, run_id)

    assert result.status == "succeeded"
    assert observed == ([], [], ("skipped", "skipped"))
    assert "later" in completed
    assert completed.isdisjoint(members)


WAITING = """
from pydantic import BaseModel
from kora.graph import (
    Export, Input, PARAMS, Runtime, branch, graph, node, select, subgraph,
)

class Decision(BaseModel):
    run: bool

@subgraph
def wait_item():
    reply = node.wait("reply", inputs=[Input("data", PARAMS)],
        event="confirm", timeout_seconds=300, output_schema=Decision)
    return Export("result", reply.output)

@graph(namespace="default", runtime=Runtime.LOCAL)
def batch():
    result = node.fan_out("analysis", items=select(PARAMS, "items"),
        body=wait_item, max_items=1)
    flag = node.wait("flag", inputs=[Input("data", PARAMS)],
        event="choose", timeout_seconds=300, output_schema=Decision)
    fallback = node.rank("fallback", items=select(PARAMS, "items"), limit=1)
    branch("gate", inputs=[Input("flag", flag.output)],
        when="inputs.flag.run", then=result, otherwise=fallback)
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [False, True])
async def test_earlier_operator_wait_needs_operator_cancellation(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    answered: bool,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    raw = supplied_ir(storage_dir / "graph.py", "read_batch", WAITING)
    reply = GraphDocument.model_validate(raw).graph.nodes["analysis__item0"]
    assert isinstance(reply, CommandNode)
    signal = personal_extension(reply.config.model_dump(mode="json", by_alias=True))
    assert isinstance(signal, Signal)
    request = DeployRequest(graph="batch", ir=OpaqueObject(raw), resources=())
    scatter = asyncio.Event()
    fallback = asyncio.Event()
    response = JsonObjectField(run=True)

    class ObservedWorker(PersonalWorker):
        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            await super().execute(client, claim)
            if claim.node_path == "analysis__batch":
                scatter.set()
            if claim.node_path == "fallback":
                fallback.set()

    class ObservedService(LocalService):
        worker_type = ObservedWorker

    service = ObservedService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = service.application(preparer)
    params = TriggerRequest(params=OpaqueObject({"items": [{"id": "one"}]}))
    async with (
        lifespan(app),
        KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as client,
        worker(service),
    ):
        await client.deploy("default", request)
        start = (await client.trigger("default", "batch", params, "waiting")).response
        assert isinstance(start, AcceptedRun)
        run_id = start.run_id
        await until(client, run_id, "wait.opened")
        await asyncio.wait_for(scatter.wait(), 30)
        async with database.transaction() as writer:
            key = Seeder(writer).new_id()
            now = clock.now()
            node = node_instance.c
            slot = (
                await writer.execute(
                    update(node_instance)
                    .where(
                        node.run_id == run_id[4:],
                        node.node_path == "analysis__item0",
                        node.status == "pending",
                    )
                    .values(status="waiting", updated_at=now)
                    .returning(node.id)
                )
            ).scalar_one()
            await writer.execute(
                insert(wait).values(
                    id=key,
                    node_instance_id=slot,
                    kind="admission",
                    status="open",
                    wake_at=now + timedelta(seconds=signal.timeout_seconds),
                    subscription=signal.model_dump(mode="json"),
                    reason={"kind": "operator_event"},
                    created_at=now,
                    updated_at=now,
                )
            )
        if answered:
            await client.signal_run(
                "default",
                run_id,
                SignalRequest(
                    node="analysis__item0", event="confirm", payload=response
                ),
            )

        await client.signal_run(
            "default",
            run_id,
            SignalRequest(
                node="flag", event="choose", payload=JsonObjectField(run=False)
            ),
        )
        await asyncio.wait_for(fallback.wait(), 30)
        async with database.read_snapshot() as reader:
            current = (
                await reader.execute(
                    select(
                        node.status,
                        node.attempt_count,
                        wait.c.status,
                        wait.c.observation,
                    )
                    .select_from(node_instance)
                    .join(wait, wait.c.node_instance_id == node.id)
                    .where(wait.c.id == key)
                )
            ).one()
        preview = (await client.preview_run_cancellation("default", run_id)).response
        if preview.cancellable:
            await client.cancel_run(
                "default", run_id, CancelRunRequest(revision=preview.revision)
            )
        async with database.read_snapshot() as reader:
            released = await reader.scalar(
                select(wait.c.status).where(wait.c.id == key)
            )

    assert current == ("waiting", 0, "open", {"event": response} if answered else None)
    assert preview.cancellable
    assert released == "cancelled"
