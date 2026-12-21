from pathlib import Path

import pytest

from kora.dsl import CompiledGraph, CompileFindings, compile_graph
from kora.ir.contracts import SCHEMA_DIALECT
from kora.ir.document import GraphDocument
from kora.ir.export import export_ir
from tests.cli.test_compile_command import compile_json
from tests.engine.graph_output_cases import child

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/feedback/graph.py"


@pytest.mark.asyncio
async def test_compile_feedback_graph() -> None:
    identifiers = ["M1", "M2", "M3", "M4"]

    result = await compile_json(EXAMPLE)

    assert result.code == 0
    document = export_ir(GraphDocument.model_validate_json(result.stdout))
    assert document["runtime"] == {"runtime": "local", "vcs": "git"}
    assert set(child(document, "type_contracts")) == {
        "AgentSession",
        "StructuredOutput",
    }
    graph = child(document, "graph")
    assert (graph["id"], graph["namespace"]) == ("feedback", "default")
    assert graph["params"] == {"type": "object"}
    assert graph["triggers"] == [{"kind": "manual"}]
    assert list(child(graph, "nodes")) == ["triage"]
    agent = child(graph, "nodes", "triage")
    assert agent["source"] == {"file": "<source>", "line": 8}
    assert agent["kind"] == "agent"
    assert agent["inputs"] == {"data": {"type": "StructuredOutput", "from": "$params"}}
    assert agent["outputs"] == {
        "session": {"type": "AgentSession"},
        "summary": {"type": "StructuredOutput"},
    }
    config = child(agent, "config")
    assert set(config) == {"harness", "prompt", "workspace", "output_schema"}
    assert config["harness"] == "codex"
    assert config["workspace"] == {"repo": "local"}
    assert config["output_schema"] == {
        "$schema": SCHEMA_DIALECT,
        "type": "object",
        "properties": {
            key: {"type": "string", "enum": ["delivery", "billing"]}
            for key in identifiers
        },
        "required": identifiers,
        "additionalProperties": False,
    }


def test_node_id_and_schema_come_from_source(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        """from kora import graph, node
from kora.artifacts import StructuredOutput

@graph(namespace="example", runtime="local")
def classify() -> None:
    prediction = node.agent(
        "score",
        harness="codex",
        prompt="Score these reviews.",
        inputs={"data": "$params"},
        output={"summary": StructuredOutput},
        output_schema={"type": "number", "minimum": -1, "maximum": 1},
    )
"""
    )

    compiled = compile_graph(path)

    assert isinstance(compiled, CompiledGraph)
    nodes = child(compiled.document, "graph", "nodes")
    assert list(nodes) == ["score"]
    assert child(nodes, "score", "config", "output_schema") == {
        "$schema": SCHEMA_DIALECT,
        "type": "number",
        "minimum": -1,
        "maximum": 1,
    }


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"codex"', '"claude"'),
        ('runtime="local"', 'runtime="local", params=load()'),
        ('runtime="local"', 'runtime="local", params=[]'),
        ('runtime="local"', 'runtime="local", params={"type": "bad"}'),
        ('runtime="local"', 'runtime="local", params={"type": "array"}'),
        ('runtime="local"', 'runtime="local", params={"type": ["null", "number"]}'),
        ('runtime="local"', 'runtime="local", params={"type":"object","type":"array"}'),
        ('runtime="local"', 'runtime="local", params={}, params={}'),
        ('"triage"', '"not valid"'),
        ('"local"', '"remote"'),
        ('"data": "$params"', '"data": "another"'),
        ('"summary": StructuredOutput', '"summary": VcsRef'),
        ('"type": "object"', '"type": "not-a-schema-type"'),
        ('"type": "object"', '"$schema": "invalid", "type": "object"'),
        ('"type": "object"', '"type": "object", "type": "object"'),
        ('"type": "object"', '**{"type": "object"}'),
        ('"type": "object"', '"maximum": 1e999'),
        ('"type": "object"', '"type": unknown()'),
        ('"type": "object"', '"type": [item for item in things]'),
        ('"type": "object"', '"$ref": "https://example.com/external.json"'),
        ('"Classify', '"{{data}} Classify'),
        ("harness=", "trust_repo_config=True, harness="),
        ("from kora import graph, node", "from kora import graph, node as other"),
    ],
)
def test_invalid_single_agent_is_refused(tmp_path: Path, old: str, new: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(EXAMPLE.read_text().replace(old, new))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors


@pytest.mark.parametrize("key", ['"decision"', "decision"])
def test_agent_output_requires_summary_key(tmp_path: Path, key: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(EXAMPLE.read_text().replace('"summary":', f"{key}:"))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    [error] = result.diagnostics.errors
    assert error.code == "DSL016"
    assert (
        error.message == 'The agent output key must be named "summary". '
        'Use output={"summary": StructuredOutput}.'
    )


def test_schema_call_is_never_executed(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    path = tmp_path / "graph.py"
    action = f'open("{marker}", "w")'
    path.write_text(EXAMPLE.read_text().replace('"object"', action))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert not marker.exists()


@pytest.mark.parametrize(
    ("original", "replacement", "code", "expected"),
    [
        ('"data"', '"tickets"', "DSL003", 'inputs={"data": "$params"}'),
        ("output_schema=", "private_keyword=", "DSL011", "output_schema"),
        ("_classify = ", "", "DSL016", "Assign the node.agent(...)"),
    ],
)
def test_single_agent_diagnostics_explain_the_supported_form(
    tmp_path: Path, original: str, replacement: str, code: str, expected: str
) -> None:
    path = tmp_path / "feedback.py"
    path.write_text(EXAMPLE.read_text().replace(original, replacement, 1))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (finding,) = result.diagnostics.errors
    assert finding.code == code
    assert expected in (finding.hint or finding.message)
    assert "private_keyword" not in finding.model_dump_json()
    assert "command" not in finding.message
