import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from tests.api.deployment_cases import deployment_token, preparer
from tests.api.support import api_capture, application, deployment_services
from tests.cli.process import kora
from tests.client.support import running_app
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import start_rows
from tests.mcp.session import start

__all__ = ["api_capture", "preparer"]

GRAPH = """
from kora.graph import (PARAMS, Copy, Input, Project, Rotation, RotationTarget,
    Runtime, graph, node)
from pydantic import BaseModel

class Note(BaseModel):
    text: str

@graph(namespace="example", runtime=Runtime.LOCAL, rotation=Rotation(targets=[
    RotationTarget(id="first", params={}),
    RotationTarget(id="second", params={"path": "src"}),
]))
def report():
    result = node.transform("copy", inputs=[Input("data", PARAMS)],
        op=Project([Copy("text", "data.text")]), output_schema=Note)
"""
RUNS = "/api/v1/namespaces/example/graphs/report/runs"


def deployment(path: Path, source: str) -> DeployRequest:
    path.write_text(source)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    return DeployRequest(
        graph="report", ir=OpaqueObject(compiled.document), resources=()
    )


@pytest.mark.asyncio
async def test_trigger_options_replay_one_pinned_start_across_http_cli_and_mcp(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> None:
    token = await deployment_token(database)
    services = deployment_services(database, preparer, "codex")
    personal = replace(services, selection=replace(services.selection, personal=True))
    app = application(database, api_capture, personal)
    path = tmp_path / "graph.py"
    key = "private-start-key"
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": key}
    params: JsonObject = {"text": "private-note", "values": [1, None, False]}
    async with (
        running_app(app) as origin,
        KoraClient(origin, token) as client,
        httpx.AsyncClient(base_url=origin, trust_env=False) as http,
    ):
        published = await client.deploy("example", deployment(path, GRAPH))
        version = published.response.graph_version_id
        newer = await client.deploy(
            "example", deployment(path, GRAPH.replace("src", "web"))
        )
        body: JsonObject = {
            "graph_version": version,
            "rotation_target_id": "second",
            "allow_unenforced_secrets": True,
            "params": params,
        }
        arguments: JsonObject = {
            "namespace": "example",
            "graph": "report",
            "idempotency_key": key,
            **body,
        }
        command = [
            "trigger",
            "report",
            "--namespace",
            "example",
            "--json",
            "--graph-version",
            version,
            "--idempotency-key",
            key,
            "--allow-unenforced-secrets",
            "--param",
            'text="private-note"',
            "--param",
            "values=[1,null,false]",
            "--rotation-target",
        ]
        env = {"KORA_URL": origin, "KORA_TOKEN": token}
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": token}, "operating"
        )

        try:
            created = await http.post(RUNS, json=body, headers=headers)
            before = await start_rows(database)
            cli = await kora([*command, "second"], env)
            mcp = await session.request(
                "tools/call", {"name": "kora_trigger", "arguments": arguments}
            )
            conflict = await http.post(
                RUNS, json={**body, "rotation_target_id": "first"}, headers=headers
            )
            refused = await kora([*command, "first"], env)
            mismatch = await session.request(
                "tools/call",
                {
                    "name": "kora_trigger",
                    "arguments": {**arguments, "rotation_target_id": "first"},
                },
            )
            after = await start_rows(database)
        finally:
            code, stderr = await session.close()

    assert newer.response.graph_version_id != version
    assert body.keys() == TriggerRequest.model_fields.keys()
    assert created.status_code == 201
    assert code == cli.code == 0
    assert child(mcp, "result").get("isError") is not True
    assert (
        created.json()
        == json.loads(cli.stdout)
        == child(mcp, "result", "structuredContent")
    )
    accepted = AcceptedRun.model_validate(created.json())
    assert accepted.graph_version_id == version
    assert before == after
    assert all(len(rows) == 1 for rows in after.values())
    [saved] = after["run"]
    assert saved["id"] == accepted.run_id.removeprefix("run_")
    assert saved["graph_version_id"] == version.removeprefix("gv_")
    assert saved["idempotency_key"] == key
    assert saved["allow_unenforced_secrets"] is True
    inputs = after["run_inputs"][0]["params"]
    assert isinstance(inputs, bytes)
    assert json.loads(inputs) == {
        **params,
        "_rotation": {"id": "second", "params": {"path": "src"}},
    }
    assert conflict.status_code == 409
    assert refused.code == 1
    assert child(mismatch, "result")["isError"] is True
    expected_error = child(conflict.json(), "error")
    assert expected_error["code"] == "API004"
    for document in (
        json.loads(refused.stdout),
        child(mismatch, "result", "structuredContent"),
    ):
        error = child(document, "error")
        assert error["request_id"]
        assert error == {**expected_error, "request_id": error["request_id"]}
    for private in (token, key, "private-note"):
        assert private.encode() not in cli.stderr + refused.stderr + stderr
