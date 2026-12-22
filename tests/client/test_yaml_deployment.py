import hashlib
import json
import os
from pathlib import Path

import pytest

from kora.client.documents import (
    MAX_DOCUMENT_BYTES,
    DocumentProblem,
    GraphDocumentError,
    read_graph_deployment,
)
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.mcp.session import start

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
    assert (cli.code, cli.stderr, code) == (2, b"", 0)
    assert json.loads(cli.stdout)["error"]["details"]["problem"] == "not_yaml"
    assert response["isError"] is True
    assert "not_yaml" in json.dumps(response)
    assert b"marker" not in cli.stdout + stderr + json.dumps(session.lines).encode()


def test_alternating_valid_and_invalid_reads_release_descriptors(
    tmp_path: Path,
) -> None:
    valid_json = tmp_path / "valid.json"
    valid_json.write_text(
        json.dumps({"graph": {"namespace": "default", "id": "feedback"}}),
        encoding="utf-8",
    )
    valid_yaml = tmp_path / "valid.yaml"
    valid_yaml.write_text(GRAPH, encoding="utf-8")
    invalid_yaml = tmp_path / "invalid.yml"
    invalid_yaml.write_text(GRAPH + "nested: &anchor [a, *anchor]", encoding="utf-8")
    invalid_json = tmp_path / "invalid.json"
    invalid_json.write_text(GRAPH, encoding="utf-8")
    directory = tmp_path / "directory.yaml"
    directory.mkdir()
    fifo = tmp_path / "pipe.yaml"
    os.mkfifo(fifo)
    cases: tuple[tuple[Path, DocumentProblem | None], ...] = (
        (valid_yaml, None),
        (invalid_yaml, DocumentProblem.NOT_YAML),
        (valid_json, None),
        (invalid_json, DocumentProblem.NOT_JSON),
        (directory, DocumentProblem.UNREADABLE),
        (fifo, DocumentProblem.UNREADABLE),
    )
    open_before = len(os.listdir("/dev/fd"))
    outcomes: list[DocumentProblem | None] = []

    for _ in range(5):
        for path, _ in cases:
            try:
                deployment = read_graph_deployment(path)
            except GraphDocumentError as error:
                outcomes.append(error.problem)
            else:
                assert deployment.namespace == "default"
                assert deployment.request.graph == "feedback"
                outcomes.append(None)
    open_after = len(os.listdir("/dev/fd"))

    assert outcomes == [expected for _ in range(5) for _, expected in cases]
    assert open_after == open_before


@pytest.mark.asyncio
async def test_cli_and_mcp_alternate_valid_and_invalid_yaml_with_json_parity(
    tmp_path: Path,
) -> None:
    document = {
        "graph": {"namespace": "default", "id": "feedback"},
        "values": {
            "date": "2026-12-19",
            "flag": "true",
            "count": 2,
            "note": "Café ☕",
        },
    }
    json_path = tmp_path / "graph.json"
    json_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    yaml_body = (
        "graph:\n"
        "  namespace: default\n"
        "  id: feedback\n"
        "values:\n"
        "  date: 2026-12-19\n"
        "  flag: 'true'\n"
        "  count: 2\n"
        "  note: Café ☕\n"
    )
    yaml_path = tmp_path / "graph.yaml"
    yaml_path.write_text(yaml_body, encoding="utf-8")
    yml_path = tmp_path / "graph.yml"
    yml_path.write_text("%YAML 1.2\n---\n" + yaml_body + "...\n", encoding="utf-8")
    invalid_path = tmp_path / "invalid.yaml"
    invalid_path.write_text(
        GRAPH + "nested: !private-marker secret-marker", encoding="utf-8"
    )
    sequence = (json_path, invalid_path, yaml_path, invalid_path, yml_path)
    bodies: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        raw = await read_request(reader)
        _, _, body = raw.partition(b"\r\n\r\n")
        bodies.append(body)
        payload = json.loads(body)
        canonical = json.dumps(payload["ir"], separators=(",", ":")).encode("ascii")
        digest = hashlib.sha256(canonical).hexdigest()
        receipt: dict[str, object] = {
            "graph_version_id": "gv_01J00000000000000000000000",
            "number": 1,
            "ir_digest": digest,
            "execution_contract_digest": "e" * 64,
            "deployment_digest": "d" * 64,
            "reused": len(bodies) > 1,
            "warnings": [],
        }
        reply(writer, json.dumps(receipt).encode("utf-8"))

    async with peer(handle) as api:
        cli_results = [
            await kora(
                ["deploy", str(path), "--json"],
                {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL},
            )
            for path in sequence
        ]
        session = await start({"KORA_URL": api.url, "KORA_MCP_TOKEN": CREDENTIAL})
        try:
            mcp_results = [await session.call(path) for path in sequence]
        finally:
            code, stderr = await session.close()

    assert len(bodies) == 6
    assert len(set(bodies)) == 1
    assert code == 0
    for index in (0, 2, 4):
        assert cli_results[index].code == 0
        assert mcp_results[index].get("isError") is not True
        cli_receipt = json.loads(cli_results[index].stdout)
        mcp_receipt = mcp_results[index]["structuredContent"]
        assert isinstance(mcp_receipt, dict)
        assert cli_receipt["ir_digest"] == mcp_receipt["ir_digest"]
    for index in (1, 3):
        assert (cli_results[index].code, cli_results[index].stderr) == (2, b"")
        error = json.loads(cli_results[index].stdout)["error"]
        assert error["code"] == "API003"
        assert error["details"]["problem"] == "not_yaml"
        assert mcp_results[index]["isError"] is True
        assert "not_yaml" in json.dumps(mcp_results[index])
        assert b"marker" not in cli_results[index].stdout
    assert b"marker" not in stderr + json.dumps(session.lines).encode()
