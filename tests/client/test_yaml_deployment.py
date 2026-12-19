import json
from pathlib import Path

import pytest

from kora.client.documents import (
    MAX_DOCUMENT_BYTES,
    DocumentProblem,
    GraphDocumentError,
    read_graph_deployment,
)
from tests.cli.test_deploy_command import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.mcp.test_stdio_deploy import start

GRAPH = "graph: {namespace: default, id: feedback}\n"


def test_yaml_preserves_field_order_and_json_types(tmp_path: Path) -> None:
    path = tmp_path / "graph.yml"
    path.write_text(
        "%YAML 1.2\n---\n"
        + GRAPH
        + """values:
  z: [2026-12-19, 2026-12-19T05:00:00Z, on, 'true', "42"]
  a: [true, FALSE, null, ~, -3, +0.5, 1e3, 0xFF]
  text: |-
    Café ☕
    Second line
...
""",
        encoding="utf-8",
    )

    deployment = read_graph_deployment(path)

    assert deployment.namespace == "default"
    assert deployment.request.graph == "feedback"
    assert deployment.request.resources == ()
    assert json.dumps(deployment.request.ir, ensure_ascii=False) == json.dumps(
        {
            "graph": {"namespace": "default", "id": "feedback"},
            "values": {
                "z": ["2026-12-19", "2026-12-19T05:00:00Z", "on", "true", "42"],
                "a": [True, False, None, None, -3, 0.5, 1000.0, 255],
                "text": "Café ☕\nSecond line",
            },
        },
        ensure_ascii=False,
    )


@pytest.mark.parametrize(
    "suffix",
    [
        "graph: {}",
        'nested: [{key: first, "k\\u0065y": second}]',
        "nested: {true: value}",
        "nested: {1: value}",
        "nested: {[a, b]: value}",
        "nested: {<<: {key: value}}",
        "nested: [&id text, *id]",
        "nested: &id {key: value}",
        "nested: *id",
        "nested: !!str value",
        "nested: ! value",
        "nested: !local [a, b]",
        "nested: !custom {value: 1}",
        "nested: .inf",
        "nested: -.Inf",
        "nested: .NaN",
        "nested: 1e999",
        'nested: "\\uD800"',
        "nested: [broken",
        "---\n" + GRAPH,
        "...\n---",
    ],
)
def test_yaml_refuses_unsupported_values(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / "definition.yaml"
    path.write_text(GRAPH + suffix, encoding="utf-8")

    with pytest.raises(GraphDocumentError) as error:
        read_graph_deployment(path)

    assert error.value.problem == DocumentProblem.NOT_YAML


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"%YAML 1.1\n---\n" + GRAPH.encode(),
        b"%YAML 1.3\n---\n" + GRAPH.encode(),
        b"%TAG !t! tag:example.com,2026:\n---\n" + GRAPH.encode(),
        GRAPH.encode() + b"field: \xff",
        b'{"graph":{"namespace":"default","id":"a","id":"b"}}',
    ],
)
def test_yaml_refuses_invalid_documents(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "graph.yml"
    path.write_bytes(data)

    with pytest.raises(GraphDocumentError) as error:
        read_graph_deployment(path)

    assert error.value.problem == DocumentProblem.NOT_YAML


def test_yaml_requires_a_recognized_suffix(tmp_path: Path) -> None:
    path = tmp_path / "graph.json"
    path.write_text(GRAPH, encoding="utf-8")

    with pytest.raises(GraphDocumentError) as error:
        read_graph_deployment(path)

    assert error.value.problem == DocumentProblem.NOT_JSON


@pytest.mark.parametrize("size", [MAX_DOCUMENT_BYTES, MAX_DOCUMENT_BYTES + 1])
def test_yaml_bounds_the_file_and_the_json_request(tmp_path: Path, size: int) -> None:
    path = tmp_path / "graph.yaml"
    prefix = '{"graph":{"id":"feedback","namespace":"default"},"text":"'
    path.write_text(prefix + "a" * (size - len(prefix) - 2) + '"}', encoding="utf-8")

    with pytest.raises(GraphDocumentError) as error:
        read_graph_deployment(path)

    assert error.value.problem == DocumentProblem.TOO_LARGE


@pytest.mark.parametrize("depth", [300, 2000])
def test_yaml_refuses_excessive_nesting(tmp_path: Path, depth: int) -> None:
    path = tmp_path / "graph.yml"
    path.write_text(GRAPH + "data: " + "[" * depth + "]" * depth, encoding="utf-8")

    with pytest.raises(GraphDocumentError) as error:
        read_graph_deployment(path)

    assert error.value.problem in {
        DocumentProblem.NOT_A_GRAPH,
        DocumentProblem.NOT_YAML,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value", ["!private-marker secret-marker", '"secret-marker\\UFFFFFFFF"']
)
async def test_cli_and_mcp_reject_invalid_yaml_before_http(
    tmp_path: Path, value: str
) -> None:
    path = tmp_path / "graph.yml"
    path.write_text(GRAPH + "value: " + value, encoding="utf-8")
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        reply(writer, b"{}")

    async with peer(handle) as api:
        cli = await kora(
            ["deploy", str(path), "--json"],
            {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL},
        )
        session = await start({"KORA_URL": api.url, "KORA_MCP_TOKEN": CREDENTIAL})
        try:
            response = await session.call(path)
        finally:
            code, stderr = await session.close()

    assert requests == []
    assert (cli.code, cli.stdout, code) == (2, b"", 0)
    assert b"not_yaml" in cli.stderr
    assert response["isError"] is True
    assert "not_yaml" in json.dumps(response)
    assert b"marker" not in cli.stderr + stderr + json.dumps(session.lines).encode()
