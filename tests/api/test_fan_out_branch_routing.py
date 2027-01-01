import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_topology import project_topology
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.bootstrap import initialize
from kora.db.connection import Database
from kora.db.tables import attempt, fan_out_item, graph_state_entry, node_instance
from kora.graph import CompiledGraph, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonValue
from kora.models.launchable_graphs import LaunchableGraph
from kora.plugins.publisher.offline import Simulation
from kora.protocols.publisher import GitHubIssueTarget, PublicationIntent, Publisher
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_directory
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import Workflow
from tests.api.support import lifespan
from tests.api.test_infra_graphs_e2e import LABELS, start_run
from tests.api.test_personal_extensions import LocalService, worker
from tests.api.test_personal_publication import ISSUE, submission
from tests.engine.graph_output_cases import child

__all__ = ["api_capture", "preparer", "storage_dir"]

RELEASE = LaunchableGraph(graph="routed", number=1, graph_version_id="gv_" + "1" * 26)
PERSONAL = DeploymentSelection("codex", UNENFORCED, personal=True)


@dataclass(slots=True, repr=False)
class TrackedSimulation(Simulation):
    calls: int = field(default=0)

    def prepare(self, intent: PublicationIntent, payload: bytes) -> Publisher:
        self.calls += 1
        return Simulation.prepare(self, intent, payload)


ROUTED_PUBLISH = """from pydantic import BaseModel
from kora.graph import (
    Case,
    Constant,
    Export,
    Input,
    PARAMS,
    Project,
    Runtime,
    branch,
    graph,
    node,
    select,
    subgraph,
)


class Receipt(BaseModel):
    destination: str
    dry_run: bool
    status: str
    intent_digest: str


class Summary(BaseModel):
    status: str


@subgraph
def create_issue() -> Export:
    issue = node.publish(
        "issue",
        mode="live",
        destination="github_issue:tracker",
        inputs=[Input("data", PARAMS)],
        dedup_key="inputs.data.key",
        labels=["type:enhancement", "type:design"],
        notify_inbox=True,
        notify_mentions=["alice"],
        output_schema=Receipt,
    )
    return Export("result", issue.output)


@graph(namespace="default", runtime=Runtime.LOCAL)
def routed() -> None:
    unseen = node.state_filter(
        "unseen", items=select(PARAMS, "items"), state_key="sent", key="key"
    )
    submit_items = node.fan_out(
        "submit_items",
        items=select(unseen.output, "items"),
        body=create_issue,
        max_items=3,
        max_parallel=2,
        skip_failures=__SKIP__,
        state_key="sent",
        key="key",
    )
    __AUDIT__
    pending = node.transform(
        "pending",
        inputs=[Input("u", unseen.output)],
        op=Project([Constant("status", "pending")]),
        output_schema=Summary,
    )
    __BRANCH__
"""


DELAYED_GRAPH = """from pydantic import BaseModel
from kora.graph import (
    Constant,
    Copy,
    Export,
    Harness,
    Input,
    PARAMS,
    Project,
    Runtime,
    branch,
    graph,
    node,
    select,
    subgraph,
)


class Row(BaseModel):
    id: str


class Batch(BaseModel):
    items: list[Row]


class Decision(BaseModel):
    proceed: bool


class Note(BaseModel):
    status: str


@subgraph
def copy_row() -> Export:
    copied = node.transform(
        "copied",
        inputs=[Input("row", PARAMS)],
        op=Project([Copy("id", "row.id")]),
        output_schema=Row,
    )
    return Export("result", copied.output)


@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow() -> None:
    videos = node.transform(
        "videos",
        inputs=[Input("data", PARAMS)],
        op=Project([Constant("items", [{"id": "a"}, {"id": "b"}])]),
        output_schema=Batch,
    )
    decide = node.agent(
        "decide",
        harness=Harness.CODEX,
        prompt="decide",
        inputs=[Input("data", PARAMS)],
        output_schema=Decision,
    )
    analysis = node.fan_out(
        "analysis",
        items=select(videos.output, "items"),
        body=copy_row,
        max_items=3,
        max_parallel=2,
        skip_failures=True,
        state_key="seen",
    )
    fallback = node.transform(
        "fallback",
        inputs=[Input("d", decide.summary)],
        op=Project([Constant("status", "skipped")]),
        output_schema=Note,
    )
    branch(
        "gate",
        inputs=[Input("d", decide.summary)],
        when="inputs.d.proceed",
        then=analysis,
        otherwise=fallback,
    )
"""


NESTED_AND_CEL = """from pydantic import BaseModel
from kora.graph import (
    Constant,
    Copy,
    Export,
    Input,
    PARAMS,
    Project,
    Runtime,
    branch,
    graph,
    node,
    select,
    subgraph,
)


class Row(BaseModel):
    id: str


class Note(BaseModel):
    status: str


@subgraph
def copy_row() -> Export:
    copied = node.transform(
        "copied",
        inputs=[Input("row", PARAMS)],
        op=Project([Copy("id", "row.id")]),
        output_schema=Row,
    )
    return Export("result", copied.output)


@graph(namespace="default", runtime=Runtime.LOCAL)
def guarded() -> None:
    videos = node.rank("videos", items=select(PARAMS, "items"), limit=10)
    analysis = node.fan_out(
        "analysis",
        items=select(PARAMS, "items"),
        body=copy_row,
        max_items=3,
        max_parallel=2,
        skip_failures=False,
        state_key="seen",
    )
    inner_other = node.transform(
        "inner_other",
        inputs=[Input("v", videos.output)],
        op=Project([Constant("status", "inner_other")]),
        output_schema=Note,
    )
    outer_other = node.transform(
        "outer_other",
        inputs=[Input("v", videos.output)],
        op=Project([Constant("status", "outer_other")]),
        output_schema=Note,
    )
    inner = branch(
        "inner",
        inputs=[Input("v", videos.output)],
        when=__INNER_WHEN__,
        then=analysis,
        otherwise=inner_other,
    )
    branch(
        "outer",
        inputs=[Input("v", videos.output)],
        when=__OUTER_WHEN__,
        then=inner,
        otherwise=outer_other,
    )
"""


def _routed_source(mode: str, *, skip_failures: bool) -> str:
    audit = (
        ""
        if mode == "then_single"
        else """audit = node.transform(
        "audit",
        inputs=[Input("u", unseen.output)],
        op=Project([Constant("status", "audited")]),
        output_schema=Summary,
    )"""
    )
    statement = {
        "then_single": (
            'branch("gate", inputs=[Input("u", unseen.output)], '
            'when="size(inputs.u.items) != 2", then=submit_items, otherwise=pending)'
        ),
        "then_list": (
            'branch("gate", inputs=[Input("u", unseen.output)], '
            'when="size(inputs.u.items) != 2", then=[submit_items, audit], '
            "otherwise=pending)"
        ),
        "default": (
            'branch("gate", inputs=[Input("u", unseen.output)], '
            'cases=[Case(when="size(inputs.u.items) == 2", then=pending)], '
            "default=[submit_items, audit])"
        ),
    }[mode]
    return (
        ROUTED_PUBLISH.replace("__SKIP__", str(skip_failures))
        .replace("__AUDIT__", audit)
        .replace("__BRANCH__", statement)
    )


async def _node_states(
    database: Database, run_id: str
) -> tuple[dict[str, tuple[str, int]], set[str], list[str], list[str]]:
    raw_run_id = run_id[4:]
    async with database.read_snapshot() as reader:
        rows = (
            await reader.execute(
                select(
                    node_instance.c.node_path,
                    node_instance.c.status,
                    node_instance.c.attempt_count,
                ).where(node_instance.c.run_id == raw_run_id)
            )
        ).all()
        attempted = set(
            await reader.scalars(
                select(node_instance.c.node_path)
                .join(attempt, attempt.c.node_instance_id == node_instance.c.id)
                .where(node_instance.c.run_id == raw_run_id)
            )
        )
        items = list(
            await reader.scalars(
                select(fan_out_item.c.status).where(fan_out_item.c.run_id == raw_run_id)
            )
        )
        seen = list(
            await reader.scalars(
                select(graph_state_entry.c.entry_key).order_by(
                    graph_state_entry.c.entry_key
                )
            )
        )
    return {row[0]: (row[1], row[2]) for row in rows}, attempted, items, seen


def test_branch_targeted_fan_out_validation_and_topology(tmp_path: Path) -> None:
    path = tmp_path / "routed.py"
    path.write_text(_routed_source("then_single", skip_failures=True))
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    ir = compiled.document
    nodes = child(ir, "graph", "nodes")
    graph = GraphDocument.model_validate(ir).graph

    topology = project_topology(RELEASE, graph)
    edges = {(edge.source, edge.target): edge.kinds for edge in topology.root.edges}
    saved_valid = check_deployment_document(
        GraphDocument.model_validate(ir), PERSONAL, DEFAULT_POLICY
    )
    direct_item = deepcopy(ir)
    child(direct_item, "graph", "nodes", "gate", "config")["cases"] = [
        {"when": "size(inputs.u.items) != 2", "to": ["submit_items__item0"]}
    ]
    child(direct_item, "graph", "nodes", "submit_items").pop("depends_on")
    child(direct_item, "graph", "nodes", "submit_items__item0")["depends_on"] = ["gate"]
    batch_input = deepcopy(ir)
    child(batch_input, "graph", "nodes", "gate", "inputs")["batch"] = {
        "type": "StructuredOutput",
        "from": "submit_items__batch",
        "output": "output",
    }
    effect = deepcopy(ir)
    child(effect, "graph", "nodes", "gate", "inputs")["receipt"] = {
        "type": "StructuredOutput",
        "from": "submit_items__item0",
        "output": "output",
    }
    incompatible = deepcopy(ir)
    child(incompatible, "graph", "nodes", "submit_items__batch", "inputs")["items"] = {
        "type": "StructuredOutput",
        "from": "pending",
        "output": "output",
        "path": "status",
    }
    checked = [
        check_deployment_document(
            GraphDocument.model_validate(doc), PERSONAL, DEFAULT_POLICY
        )
        for doc in (direct_item, batch_input, incompatible, effect)
    ]

    assert child(nodes, "submit_items")["depends_on"] == ["gate"]
    assert "depends_on" not in child(nodes, "submit_items__batch")
    assert edges[("gate", "submit_items")] == ("branch", "control")
    assert ("gate", "submit_items__batch") not in edges
    assert saved_valid.deployable
    assert checked[0].deployable
    assert checked[1].deployable
    assert not checked[2].deployable
    assert not checked[3].deployable
    assert any(
        "cyclic" in error.message.lower() for error in checked[3].diagnostics.errors
    )
    assert any(
        "Mandatory inputs" in error.message for error in checked[2].diagnostics.errors
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "skip_failures"),
    [
        ("then_single", True),
        ("then_single", False),
        ("then_list", True),
        ("default", False),
    ],
)
async def test_branch_targeted_fan_out_skips_unselected_and_runs_selected(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    mode: str,
    skip_failures: bool,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    publisher = TrackedSimulation(
        GitHubIssueTarget.model_validate(
            ISSUE.model_dump() | {"allowed_labels": LABELS}
        )
    )
    service.bindings[publisher.target.name] = publisher.binding()
    source = _routed_source(mode, skip_failures=skip_failures)
    request = submission(storage_dir / "graph.py", source, "routed")
    two: list[JsonValue] = [
        {"key": "k1", "title": "First", "body": "Body 1"},
        {"key": "k2", "title": "Second", "body": "Body 2"},
    ]
    three: list[JsonValue] = [
        *two,
        {"key": "k3", "title": "Third", "body": "Body 3"},
    ]
    app = service.application(preparer)

    async with (
        lifespan(app),
        worker(service),
        KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as client,
    ):
        await client.deploy("default", request)
        unselected_run = await start_run(client, "routed", "skip", {"items": two})
        unselected_result = (
            await client.get_run_result("default", unselected_run)
        ).response.output
        unselected_events = (
            await client.list_run_events("default", unselected_run)
        ).response.items
        inbox_before = (await client.list_personal_inbox("default")).response.items
        calls_before = publisher.calls
        pages_before = len(publisher.pages)
        states_skip, attempted_skip, items_skip, seen_skip = await _node_states(
            database, unselected_run
        )

        selected_run = await start_run(client, "routed", "run", {"items": three})
        selected_events = (
            await client.list_run_events("default", selected_run)
        ).response.items
        selected_output = (
            await client.get_run_result("default", selected_run)
        ).response.output
        _, _, items_run, seen_run = await _node_states(database, selected_run)

        empty_run = await start_run(client, "routed", "empty", {"items": three})
        empty_output = (
            await client.get_run_result("default", empty_run)
        ).response.output
        states_empty, _, items_empty, _ = await _node_states(database, empty_run)

    fan_out_nodes = {
        "submit_items__batch",
        "submit_items__item0",
        "submit_items__item1",
        "submit_items__item2",
        "submit_items",
    }
    assert calls_before == 0
    assert pages_before == 0
    assert not inbox_before
    assert not items_skip
    assert not seen_skip
    assert attempted_skip.isdisjoint(fan_out_nodes)
    assert all(states_skip[name] == ("skipped", 0) for name in fan_out_nodes)
    assert unselected_result == {"status": "pending"}
    assert [
        e.selected_targets for e in unselected_events if e.kind == "branch.selected"
    ] == [("pending",)]
    expected_selected = (
        ("submit_items",) if mode == "then_single" else ("submit_items", "audit")
    )
    assert [
        e.selected_targets for e in selected_events if e.kind == "branch.selected"
    ] == [expected_selected]
    assert seen_run == ["k1", "k2", "k3"]
    assert items_run == ["succeeded", "succeeded", "succeeded"]
    assert len(publisher.pages) == 3
    assert states_empty["submit_items__batch"] == ("succeeded", 1)
    assert states_empty["submit_items"] == ("succeeded", 1)
    assert not items_empty
    if mode == "then_single":
        assert isinstance(selected_output, dict)
        collected = selected_output.get("items")
        assert isinstance(collected, list)
        assert len(collected) == 3
        assert empty_output == {"items": []}
    else:
        assert selected_output == {"status": "audited"}
        assert empty_output == {"status": "audited"}


@pytest.mark.asyncio
@pytest.mark.parametrize("proceed", [False, True])
async def test_delayed_branch_blocks_fan_out_until_decision(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    proceed: bool,
) -> None:
    barrier = storage_dir / "gate"
    barrier.mkdir()
    flow = Workflow(
        storage_dir,
        api_capture,
        preparer,
        {"decide": [{"proceed": proceed}]},
        blocked="decide",
        barrier=(str(barrier), 2),
        slots=3,
    )
    fan_out_nodes = {
        "analysis__batch",
        "analysis__item0",
        "analysis__item1",
        "analysis__item2",
        "analysis",
    }

    async with flow.serve(DELAYED_GRAPH) as (client, db):
        await flow.until("videos")
        async with asyncio.timeout(30):
            while True:
                states_mid, attempted_mid, items_mid, seen_mid = await _node_states(
                    db, flow.run_id
                )
                if any(barrier.iterdir()) and states_mid["videos"] == ("succeeded", 1):
                    break
                await asyncio.sleep(0.01)
        (barrier / "release").touch()
        await flow.finished(db)
        events = (await client.list_run_events("default", flow.run_id)).response.items
        output = (await client.get_run_result("default", flow.run_id)).response.output
        states_end, attempted_end, items_end, seen_end = await _node_states(
            db, flow.run_id
        )

    assert all(states_mid[name] == ("pending", 0) for name in fan_out_nodes)
    assert attempted_mid.isdisjoint(fan_out_nodes)
    assert not items_mid
    assert not seen_mid
    if not proceed:
        assert all(states_end[name] == ("skipped", 0) for name in fan_out_nodes)
        assert attempted_end.isdisjoint(fan_out_nodes)
        assert not items_end
        assert not seen_end
        assert output == {"status": "skipped"}
        assert [e.selected_targets for e in events if e.kind == "branch.selected"] == [
            ("fallback",)
        ]
    else:
        assert output == {"items": [{"id": "a"}, {"id": "b"}]}
        assert seen_end == ["a", "b"]
        assert items_end == ["succeeded", "succeeded"]
        branch_event = next(e for e in events if e.kind == "branch.selected")
        first_fan_out_id = min(e.id for e in events if e.node_path in fan_out_nodes)
        assert branch_event.selected_targets == ("analysis",)
        assert branch_event.id < first_fan_out_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "outer_when", "inner_when", "items", "reason"),
    [
        ("nested_skip", "false", "true", [{"id": "a"}, {"id": "b"}], None),
        (
            "cel_error",
            "true",
            'inputs.v.items[9].id == "a"',
            [{"id": "a"}, {"id": "b"}],
            "config_error",
        ),
        (
            "cel_bound",
            "true",
            "size(inputs.v.items) > 0",
            [{"id": "x" * 4096}],
            "cel_bound_exceeded",
        ),
    ],
)
async def test_nested_unselected_branch_and_cel_failure_never_start_fan_out(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    case: str,
    outer_when: str,
    inner_when: str,
    items: list[JsonValue],
    reason: str | None,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    source = NESTED_AND_CEL.replace("__OUTER_WHEN__", repr(outer_when)).replace(
        "__INNER_WHEN__", repr(inner_when)
    )
    request = submission(storage_dir / "graph.py", source, "guarded")
    app = service.application(preparer)
    fan_out_nodes = {
        "analysis__batch",
        "analysis__item0",
        "analysis__item1",
        "analysis__item2",
        "analysis",
    }

    async with (
        lifespan(app),
        worker(service),
        KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as client,
    ):
        await client.deploy("default", request)
        run_id = await start_run(
            client, "guarded", case, {"items": items}, fails=reason is not None
        )
        events = (await client.list_run_events("default", run_id)).response.items
        result = (
            (await client.get_run_result("default", run_id)).response.output
            if reason is None
            else None
        )
    states, attempted, fan_items, seen = await _node_states(database, run_id)

    assert attempted.isdisjoint(fan_out_nodes)
    assert not fan_items
    assert not seen
    if reason is None:
        assert states["inner"] == ("skipped", 0)
        assert all(states[name] == ("skipped", 0) for name in fan_out_nodes)
        assert result == {"status": "outer_other"}
    else:
        assert states["inner"] == ("failed", 0)
        assert all(states[name] == ("upstream_failed", 0) for name in fan_out_nodes)
        assert any(
            e.kind == "node.failed" and e.node_path == "inner" and e.reason == reason
            for e in events
        )
        assert any(e.kind == "run.failed" and e.reason == reason for e in events)
