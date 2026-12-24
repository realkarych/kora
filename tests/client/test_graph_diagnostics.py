import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

import pytest

from kora.client import KoraClient
from kora.client.documents import read_graph_deployment
from kora.client.graph_diagnostics import GraphValidationError, graph_diagnostics
from kora.ir.diagnostic_collection import (
    EMPTY_BYTES,
    MAX_DIAGNOSTIC_BYTES,
    encoded_diagnostic,
)
from kora.ir.diagnostics import Diagnostic
from kora.ir.json import JsonObject
from tests.cli.process import kora
from tests.cli.test_compile_command import EXAMPLE
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.mcp.session import start

YAML = """graph:
  namespace: example
  id: triage
  nodes:
    classify:
      config:
        harness: codex
"""
STATUS = b"HTTP/1.1 422 Unprocessable Entity"
HEADERS = (b"X-Request-ID: req_current",)


def respond(body: bytes) -> Callable[[Reader, Writer], Awaitable[None]]:
    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, body, STATUS, HEADERS)

    return handle


def refusal(
    *, localized: bool = False, line: int | str = 54321, extended: bool = False
) -> JsonObject:
    location: JsonObject = (
        {"file": "<yaml>", "line": 7}
        if localized
        else {"file": "private.py", "line": line}
    )
    finding: JsonObject = {
        "code": "IR018",
        "message": "Unavailable harness.",
        "path": ["graph", "nodes", "classify", "config", "harness"],
        "node": "classify",
        "location": location,
    }
    details: JsonObject = {
        "errors": [finding, {"code": "IR001", "message": "Invalid graph."}],
        "warnings": [{**finding, "code": "IR002"}],
        "errors_omitted": 1,
        "warnings_omitted": 2,
    }
    if extended:
        details["added"] = "private-details"
        details["field_path"] = "private-path"
        finding["extra"] = {"value": "private-finding"}
        location["future"] = "private-location"
    return {
        "error": {
            "code": "API003",
            "message": "Request validation failed.",
            "location": None,
            "retryable": False,
            "request_id": "req_saved",
            "additional": True,
            "details": details,
        },
        "future": [1],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", [False, True], ids=["deploy", "stage"])
async def test_yaml_cli_and_mcp_preserve_api_refusal_extensions(
    tmp_path: Path, stage: bool
) -> None:
    path = tmp_path / "graph.yaml"
    path.write_text(YAML)
    body = json.dumps(refusal(extended=stage)).encode()
    expected = refusal(localized=True, extended=stage)
    arguments: JsonObject = {"path": str(path)}
    if stage:
        args = ["stage-candidate", str(path), "--expected-revision", "1"]
        arguments["expected_revision"] = 1
    else:
        args = ["deploy", str(path)]
    tool = "kora_stage_candidate" if stage else "kora_deploy"

    async with peer(respond(body)) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
        cli = await kora([*args, "--json"], env)
        plain = await kora(args, env)
        session = await start({"KORA_URL": api.url, "KORA_MCP_TOKEN": CREDENTIAL})
        try:
            response = await session.request(
                "tools/call", {"name": tool, "arguments": arguments}
            )
        finally:
            code, stderr = await session.close()

    assert (cli.code, cli.stderr, code) == (1, b"", 0)
    assert json.loads(cli.stdout) == expected
    assert (plain.code, plain.stdout) == (1, b"")
    assert b"API003" in plain.stderr
    assert b"graph.nodes.classify.config.harness (YAML line 7)" in plain.stderr
    assert b"private" not in plain.stderr + stderr
    result = cast("JsonObject", response["result"])
    assert result["isError"] is True
    assert result["structuredContent"] == expected
    (content,) = cast("list[JsonObject]", result["content"])
    assert json.loads(cast("str", content["text"])) == expected


@pytest.mark.asyncio
async def test_json_and_python_preserve_extended_validation_response_bytes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "graph.json"
    path.write_text('{"graph":{"namespace":"example","id":"triage"}}')
    body = json.dumps(refusal(extended=True), indent=2).encode()

    async with peer(respond(body)) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
        results = [
            await kora(["deploy", str(p), "--json"], env) for p in (path, EXAMPLE)
        ]

    for result in results:
        assert (result.code, result.stdout, result.stderr) == (1, body + b"\n", b"")


@pytest.mark.asyncio
@pytest.mark.parametrize("line", [True, "7"])
async def test_yaml_cli_and_mcp_reject_invalid_line_before_localizing(
    tmp_path: Path, line: int | str
) -> None:
    path = tmp_path / "graph.yaml"
    path.write_text(YAML)
    body = json.dumps(refusal(line=line, extended=True)).encode()

    async with peer(respond(body)) as api:
        cli = await kora(
            ["deploy", str(path), "--json"],
            {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL},
        )
        session = await start({"KORA_URL": api.url, "KORA_MCP_TOKEN": CREDENTIAL})
        try:
            result = await session.call(path)
        finally:
            code, stderr = await session.close()

    assert (cli.code, cli.stderr, code) == (1, b"", 0)
    assert json.loads(cli.stdout)["error"]["code"] == "CLT003"
    assert result["isError"] is True
    assert result["structuredContent"] == json.loads(cli.stdout)
    assert b"private" not in cli.stdout + json.dumps(result).encode() + stderr


@pytest.mark.asyncio
async def test_yaml_keeps_refusal_and_correlation_when_lines_exceed_byte_limit(
    tmp_path: Path,
) -> None:
    path = tmp_path / "graph.yaml"
    path.write_text(YAML)
    deployment = read_graph_deployment(path)
    finding = Diagnostic(
        code="IR018",
        message="x" * 1024,
        path=("graph", "nodes", "classify", "config", "harness"),
    )
    count = (MAX_DIAGNOSTIC_BYTES - EMPTY_BYTES) // (
        len(encoded_diagnostic(finding)) + 1
    )
    body = refusal()
    record = cast("JsonObject", body["error"])
    details = cast("JsonObject", record["details"])
    details["errors"] = [finding.model_dump(mode="json") for _ in range(count)]
    details["warnings"] = []
    content = json.dumps(body).encode()

    async with (
        peer(respond(content)) as api,
        KoraClient(api.url, CREDENTIAL) as client,
    ):
        with (
            pytest.raises(GraphValidationError) as caught,
            graph_diagnostics(deployment),
        ):
            await client.deploy(deployment.namespace, deployment.request)

    assert caught.value.status == 422
    assert caught.value.body == json.loads(caught.value.content) == body
    assert caught.value.correlation.request_id == "req_current"
    assert caught.value.correlation.replayed_request_id == "req_saved"
