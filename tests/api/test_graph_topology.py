import json

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_topology import project_body, project_topology
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import graph_version
from kora.ir.document import GraphDocument
from kora.ir.graph_json import GraphValueFailure, GraphValueRejected, TextBudget
from kora.ir.json import JsonObject
from kora.models.graph_topology import GraphTopology
from kora.models.launchable_graphs import LaunchableGraph
from tests.api.deployment_cases import HARNESS, preparer, skeleton_ir
from tests.api.run_read_support import VIEWER_CREDENTIAL, authorization, token
from tests.api.support import api_capture, application, deployment_services
from tests.api.test_launchable_graphs import PATH, PRIVATE, publish
from tests.cli.process import kora
from tests.client.support import running_app
from tests.client.test_event_identity import assert_invalid_read
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.engine.join_support import join_ir
from tests.engine.subgraph_support import loop_ir
from tests.mcp.session import start

__all__ = ["api_capture", "preparer"]

VERSION = "gv_" + "1" * 26
RELEASE = LaunchableGraph(graph="report", number=1, graph_version_id=VERSION)
TOOL = "kora_launchable_graphs"


@pytest.mark.asyncio
async def test_read_retired_release_through_each_client(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    await token(database, ns)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    async with (
        running_app(app) as origin,
        KoraClient(origin, VIEWER_CREDENTIAL) as reader,
        httpx.AsyncClient(base_url=origin, trust_env=False) as http,
    ):
        version = await publish(reader)
        default = await publish(reader, revision=2)
        foreign = await publish(reader, name="other")
        async with database.transaction() as writer:
            await writer.execute(
                update(graph_version)
                .where(graph_version.c.id == version[3:])
                .values(status="retired")
            )
        path = PATH + "/report/topology"
        args = ["launchable-graphs", "report", "--topology"]
        env = {
            "KORA_URL": origin,
            "KORA_NAMESPACE": "default",
            "KORA_TOKEN": VIEWER_CREDENTIAL,
        }
        tool = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        arguments: JsonObject = {
            "namespace": "default",
            "graph": "report",
            "topology": True,
        }

        try:
            api = await http.get(
                path, params={"graph_version": version}, headers=authorization()
            )
            topology = await reader.get_graph_topology(
                "default", "report", graph_version=version
            )
            cli = await kora([*args, "--graph-version", version, "--json"], env)
            human = await kora([*args, "--graph-version", version], env)
            missing = await kora(args, env)
            mcp = [
                child(
                    await tool.request("tools/call", {"name": TOOL, "arguments": data}),
                    "result",
                )
                for data in (
                    {**arguments, "graph_version": version},
                    arguments,
                    {**arguments, "graph_version": foreign},
                )
            ]
            refused = [
                await http.get(path + suffix, headers=authorization())
                for suffix in (
                    "",
                    "?graph_version=bad",
                    f"?graph_version={version}&graph_version={default}",
                    f"?graph_version={version}&limit=1",
                )
            ]
            hidden = await http.get(
                path, params={"graph_version": foreign}, headers=authorization()
            )
            anonymous = await http.get(path, params={"graph_version": version})
            active = await reader.get_launchable_graph("default", "report")
        finally:
            code, stderr = await tool.close()

    assert code == cli.code == human.code == 0
    assert missing.code == 2
    assert api.status_code == 200
    assert api.headers["cache-control"] == "no-store"
    assert (
        api.json()
        == topology.document
        == json.loads(cli.stdout)
        == mcp[0]["structuredContent"]
        == {
            "graph": "report",
            "number": 1,
            "graph_version_id": version,
            "root": {
                "nodes": [
                    {"id": "agent", "kind": "agent", "body": None},
                    {"id": "approve", "kind": "human_input", "body": None},
                    {"id": "gate", "kind": "command", "body": None},
                ],
                "edges": [
                    {"source": "agent", "target": "gate", "kinds": ["control"]},
                    {
                        "source": "gate",
                        "target": "approve",
                        "kinds": ["input"],
                        "input": "gate",
                    },
                ],
            },
            "subgraphs": {},
        }
    )
    assert b"agent -> gate  control" in human.stdout
    assert b"gate -> approve  input (gate)" in human.stdout
    assert PRIVATE.encode() not in human.stdout + cli.stdout + stderr
    assert all(r.status_code == 422 for r in refused)
    assert mcp[1]["isError"] is True
    assert hidden.status_code == 404
    assert (
        child(mcp[2], "structuredContent", "error")["code"]
        == hidden.json()["error"]["code"]
        == "API001"
    )
    assert anonymous.status_code == 401
    assert active.response.graph_version_id == default
    assert PRIVATE not in str(api_capture.finish())
    assert database.units_in_flight() == 0
    assert not preparer.busy


def test_topology_preserves_branch_targets_and_shared_inputs() -> None:
    graph = GraphDocument.model_validate(
        join_ir("all_success", optional=False, slots=2, routed=True)
    ).graph

    projected = project_topology(RELEASE, graph)
    edges = {(edge.source, edge.target): edge.kinds for edge in projected.root.edges}

    assert [
        (edge.source, edge.input)
        for edge in projected.root.edges
        if edge.target == "join" and edge.input
    ] == [
        ("right", "second"),
        ("left", "first"),
    ]
    assert edges == {
        ("find", "decide"): ("input",),
        ("find", "left"): ("input",),
        ("find", "right"): ("input",),
        ("decide", "left"): ("branch", "control"),
        ("decide", "right"): ("branch", "control"),
        ("decide", "join"): ("control",),
        ("left", "join"): ("control", "input"),
        ("right", "join"): ("input",),
    }


def test_subgraph_links_stay_in_their_definition() -> None:
    graph = GraphDocument.model_validate(loop_ir(2, "1h")).graph

    view = project_topology(RELEASE, graph)
    trial = view.subgraphs["trial"]

    assert [(n.id, n.body) for n in view.root.nodes] == [
        ("after", None),
        ("loop", "trial"),
    ]
    assert [(e.source, e.target) for e in view.root.edges] == [("loop", "after")]
    assert ("exit", "$fail_attempt", ("branch",)) in [
        (e.source, e.target, e.kinds) for e in trial.edges
    ]
    assert "inputs.choice" not in view.model_dump_json()


def test_topology_budget_refuses_partial_graphs() -> None:
    graph = GraphDocument.model_validate(loop_ir(2, "1h")).graph

    with pytest.raises(GraphValueRejected) as caught:
        project_body(graph, TextBudget(80))

    assert caught.value.reason is GraphValueFailure.BUDGET


def test_inconsistent_topology_is_refused() -> None:
    node: JsonObject = {"id": "one", "kind": "agent", "body": None}
    edge: JsonObject = {"source": "one", "target": "two", "kinds": ["input"]}
    other = {**node, "id": "two"}
    nodes = [node, other]
    call = {**node, "kind": "subgraph", "body": "missing"}
    invalid = (
        (nodes, [edge, {**edge, "source": "two", "target": "one"}]),
        (nodes, [{**edge, "target": "absent"}]),
        ([node, other, node], [edge]),
        (nodes, [{**edge, "kinds": ["control", "branch"]}]),
        ([call, other], [edge]),
        (nodes, [edge, edge]),
        (nodes, [edge, {**edge, "input": "left"}]),
        (nodes, [{**edge, "input": "left"}, {**edge, "input": "left"}]),
        (nodes, [{**edge, "input": "untrusted-name"}]),
        (nodes, [{**edge, "kinds": ["control"], "input": "left"}]),
        (nodes, [{**edge, "kinds": ["input", "input"]}]),
        (nodes, [{**edge, "target": "$fail_attempt"}]),
    )

    for members, links in invalid:
        body = {"nodes": members, "edges": links}
        with pytest.raises(ValidationError) as caught:
            GraphTopology.model_validate(
                {**RELEASE.model_dump(), "root": body, "subgraphs": {}}
            )

        assert caught.value.error_count() == 1


@pytest.mark.asyncio
async def test_clients_reject_topology_for_another_version() -> None:
    graph = GraphDocument.model_validate(loop_ir(2, "1h")).graph
    response = project_topology(RELEASE, graph).model_dump(mode="json")
    other = "gv_" + "2" * 26

    await assert_invalid_read(
        response,
        [
            "launchable-graphs",
            "report",
            "--topology",
            "--graph-version",
            other,
            "--json",
        ],
        TOOL,
        {
            "namespace": "default",
            "graph": "report",
            "topology": True,
            "graph_version": other,
        },
        private=VERSION,
    )


def test_topology_keeps_distinct_bindings_from_one_source() -> None:
    ir = skeleton_ir(graph="report", namespace="default")
    gate = child(ir, "graph", "nodes", "approve", "inputs", "gate")
    child(ir, "graph", "nodes", "approve")["inputs"] = {
        "left": gate,
        "right": {"type": "StructuredOutput", "from": "agent", "output": "summary"},
        "again": dict(gate),
    }
    graph = GraphDocument.model_validate(ir).graph

    view = project_topology(RELEASE, graph)

    assert [(e.source, e.input) for e in view.root.edges if e.target == "approve"] == [
        ("gate", "left"),
        ("agent", "right"),
        ("gate", "again"),
    ]
