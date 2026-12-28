from pathlib import Path

import pytest

from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.contracts import SCHEMA_DIALECT
from kora.ir.document import GraphDocument
from kora.ir.export import export_ir
from tests.cli.test_compile_command import compile_json
from tests.engine.graph_output_cases import child

IMPLICIT_PARAMS = """from kora.graph import (
    PARAMS,
    Harness,
    Input,
    JsonType,
    Runtime,
    Schema,
    StructuredOutput,
    graph,
    node,
)

@graph(namespace="example", runtime=Runtime.LOCAL)
def classify() -> None:
    _prediction = node.agent(
        "score",
        harness=Harness.CODEX,
        prompt="Score these reviews.",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Schema(type=JsonType.NUMBER, minimum=-1, maximum=1),
    )
"""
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
    assert graph["params"] == {
        "type": "object",
        "properties": {key: {"type": "string", "minLength": 1} for key in identifiers},
        "required": identifiers,
        "additionalProperties": False,
    }
    assert graph["triggers"] == [{"kind": "manual"}]
    assert list(child(graph, "nodes")) == ["triage"]
    agent = child(graph, "nodes", "triage")
    assert agent["source"] == {"file": "<source>", "line": 24}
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
    path.write_text(IMPLICIT_PARAMS)

    compiled = compile_graph(path)

    assert isinstance(compiled, CompiledGraph)
    assert child(compiled.document, "graph")["params"] == {"type": "object"}
    nodes = child(compiled.document, "graph", "nodes")
    assert list(nodes) == ["score"]
    assert child(nodes, "score", "config", "output_schema") == {
        "$schema": SCHEMA_DIALECT,
        "type": "number",
        "minimum": -1,
        "maximum": 1,
    }


@pytest.mark.parametrize(
    "params",
    [
        "load()",
        "[]",
        "Schema(type=JsonType.BAD)",
        "Schema(type=JsonType.ARRAY)",
        "Schema(type=[JsonType.NULL, JsonType.NUMBER])",
        "Schema(type=JsonType.OBJECT, type=JsonType.ARRAY)",
        "Schema(), params=Schema()",
    ],
)
def test_invalid_parameter_schema_is_refused(tmp_path: Path, params: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        IMPLICIT_PARAMS.replace(
            "runtime=Runtime.LOCAL", f"runtime=Runtime.LOCAL, params={params}"
        )
    )

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors


@pytest.mark.parametrize(
    "fields",
    [
        "type=JsonType.NOT_A_SCHEMA_TYPE",
        'schema="invalid", type=JsonType.OBJECT',
        "type=JsonType.OBJECT, type=JsonType.OBJECT",
        '**{"type": JsonType.OBJECT}',
        "maximum=1e999",
        "type=unknown()",
        "type=[item for item in things]",
        'ref="https://example.com/external.json"',
    ],
)
def test_invalid_output_schema_is_refused(tmp_path: Path, fields: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        IMPLICIT_PARAMS.replace("type=JsonType.NUMBER, minimum=-1, maximum=1", fields)
    )

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Harness.CODEX", "Harness.UNKNOWN"),
        ('"triage"', '"not valid"'),
        ("Runtime.LOCAL", "Runtime.REMOTE"),
        ('Input("data", PARAMS)', 'Input("data", "another")'),
        ("StructuredOutput", "VcsRef"),
        ('"Classify', '"{{data}} Classify'),
        ("harness=", "trust_repo_config=True, harness="),
        ("graph, node", "graph, node as other"),
    ],
)
def test_invalid_single_agent_is_refused(tmp_path: Path, old: str, new: str) -> None:
    path = tmp_path / "graph.py"
    source = EXAMPLE.read_text()
    assert old in source
    path.write_text(source.replace(old, new))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors


def test_agent_ports_can_be_named(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    source = EXAMPLE.read_text().replace('"summary"', '"decision"')
    path.write_text(source.replace('"data"', '"tickets"'))

    result = compile_graph(path)

    assert isinstance(result, CompiledGraph)
    node = child(result.document, "graph", "nodes", "triage")
    assert child(node, "inputs", "tickets") == {
        "type": "StructuredOutput",
        "from": "$params",
    }
    assert child(node, "outputs") == {
        "session": {"type": "AgentSession"},
        "decision": {"type": "StructuredOutput"},
    }


@pytest.mark.parametrize("key", ['"session"', "decision"])
def test_agent_output_requires_distinct_literal_key(tmp_path: Path, key: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(EXAMPLE.read_text().replace('"summary"', key))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    [error] = result.diagnostics.errors
    assert error.code == "DSL016"
    assert (
        error.message
        == "Declare one literal StructuredOutput port distinct from session."
    )


def test_schema_call_is_never_executed(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    action = f'open("{marker}", "w")'
    graph = IMPLICIT_PARAMS.replace(
        "runtime=Runtime.LOCAL",
        "runtime=Runtime.LOCAL, params=Schema(type=JsonType.OBJECT)",
    )
    sources = (
        graph.replace("JsonType.OBJECT", action, 1),
        graph.replace("JsonType.NUMBER", action, 1),
    )
    path = tmp_path / "graph.py"
    for source in sources:
        path.write_text(source)
        line = source[: source.index(action)].count("\n") + 1

        result = compile_graph(path)

        assert isinstance(result, CompileFindings)
        (error,) = result.diagnostics.errors
        assert error.location is not None
        assert error.location.line == line
        assert not marker.exists()


@pytest.mark.parametrize(
    ("original", "replacement", "code", "expected"),
    [
        ('Input("data", PARAMS)', 'Input("data", "tickets")', "DSL003", "Bind PARAMS"),
        ("output_schema=", "private_keyword=", "DSL011", "output_schema"),
        ("_classify = ", "", "DSL016", "Assign the node.agent(...)"),
        ("node.agent", "node.agnet", "DSL016", "Unsupported node.* operation"),
        ("_classify = ", "if True:\n        _classify = ", "DSL016", "Control flow"),
    ],
)
def test_single_agent_diagnostics_explain_the_supported_form(
    tmp_path: Path, original: str, replacement: str, code: str, expected: str
) -> None:
    path = tmp_path / "feedback.py"
    source = EXAMPLE.read_text()
    path.write_text(source.replace(original, replacement, 1))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (finding,) = result.diagnostics.errors
    assert finding.code == code
    assert expected in (finding.hint or finding.message)
    assert finding.location is not None
    assert finding.location.line == source[: source.index(original)].count("\n") + 1
    assert "private_keyword" not in finding.model_dump_json()
    assert "command" not in finding.message


def test_identifier_diagnostics_explain_limits_without_echoing_values(
    tmp_path: Path,
) -> None:
    path = tmp_path / "graph.py"
    invalid = "a" * 65
    source = EXAMPLE.read_text()

    for name in ("feedback", "triage", "default"):
        path.write_text(source.replace(name, invalid, 1))

        result = compile_graph(path)

        assert isinstance(result, CompileFindings)
        (finding,) = result.diagnostics.errors
        assert finding.code == "DSL016"
        assert (
            "1 to 64 lowercase ASCII letters, digits, or underscores" in finding.message
        )
        assert "starting with a lowercase letter" in finding.message
        assert invalid not in finding.model_dump_json()
