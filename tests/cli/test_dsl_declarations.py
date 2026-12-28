import json
import re
from pathlib import Path

import pytest

from kora.graph import CompiledGraph, CompileFindings, compile_graph
from tests.engine.graph_output_cases import child

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(__file__).with_name("typed_graph.py")
RETRY = "Retry(max_attempts=2, retry_on=[RetryOn.ARTIFACT_INVALID])"
INPUT = 'Input(name="data", source=PARAMS)'


def test_typed_declarations_preserve_payloads_and_resolve_custom_ports() -> None:
    path = SOURCE

    result = compile_graph(path)

    assert isinstance(result, CompiledGraph)
    nodes = child(result.document, "graph", "nodes")
    assert child(nodes, "extract", "config")["harness"] == "codex"
    assert child(nodes, "extract", "inputs", "data")["from"] == "$params"
    assert child(nodes, "extract", "retry") == {
        "max_attempts": 2,
        "retry_on": ["artifact_invalid"],
    }
    assert child(nodes, "finish", "inputs", "draft") == {
        "from": "extract",
        "output": "note",
        "type": "StructuredOutput",
    }
    assert child(nodes, "finish")["trigger_rule"] == "all_success"
    command = child(nodes, "finish", "config")["cmd"]
    assert isinstance(command, list)
    assert isinstance(command[2], str)
    assert command[:2] == ["kora-builtin", "project"]
    assert json.loads(command[2]) == {
        "ports": ["draft"],
        "spec": {
            "answer": "draft.text",
            "payload": {"literal": {"label": "other", "values": [True, None, -2.5]}},
        },
    }


@pytest.mark.parametrize(
    ("before", "after", "code"),
    [
        ("from kora.graph import", "from kora import", "DSL016"),
        ("from kora.graph import", "from kora.dsl import", "DSL016"),
        ("Runtime.LOCAL", '"local"', "DSL016"),
        ("Harness.CODEX", '"codex"', "DSL016"),
        ("Harness.CODEX", "Runtime.LOCAL", "DSL016"),
        ("Harness.CODEX", "Harness.CODEX.value", "DSL016"),
        ("TriggerRule.ALL_SUCCESS", '"all_success"', "DSL016"),
        ("JsonType.OBJECT", '"object"', "DSL016"),
        ("Schema(type=JsonType.OBJECT)", '{"type": "object"}', "DSL016"),
        ("output_schema=Answer", 'output_schema={"type": "object"}', "DSL016"),
        ("type=JsonType.OBJECT", 'properties={"text": Schema()}', "DSL016"),
        ("type=JsonType.OBJECT", "any_of=[{}]", "DSL016"),
        ("type=JsonType.OBJECT", "minLength=1", "DSL016"),
        (f"[{INPUT}]", '{"data": PARAMS}', "DSL003"),
        (INPUT, 'Input("data", "$params")', "DSL003"),
        (INPUT, 'Input("data", name="other", source=PARAMS)', "DSL003"),
        (INPUT, 'Input("data")', "DSL003"),
        (INPUT, 'Input(*["data", PARAMS])', "DSL003"),
        (INPUT, 'Input("data", select(PARAMS, "message"))', "DSL003"),
        ("extract.port", "extract.note", "DSL003"),
        ("extract.port", "extract.summmary", "DSL003"),
        ("extract.port", "extract.summary", "DSL003"),
        ('[StructuredOutput("note")]', '{"note": StructuredOutput}', "DSL016"),
        ('StructuredOutput("note")', "StructuredOutput", "DSL016"),
        ("outputs=", "output=", "DSL011"),
        (RETRY, '{"max_attempts": 2}', "DSL003"),
        (RETRY, "Retry(2)", "DSL003"),
        (RETRY, "Retry()", "DSL003"),
        (RETRY, "Retry(**{})", "DSL003"),
        (RETRY, "Retry(max_attempts=2, max_attempts=3)", "DSL003"),
        (RETRY, "Retry(max_attempts=True)", "DSL003"),
        (RETRY, "Retry(max_attempts=1 + 1)", "DSL003"),
        (RETRY, "Retry(max_attempts=2, delay=3)", "DSL003"),
        ("RetryOn.ARTIFACT_INVALID", '"artifact_invalid"', "DSL003"),
        ("RetryOn.ARTIFACT_INVALID", "RetryOn.PROVIDER_LIMITED", "DSL003"),
        ("RetryOn.ARTIFACT_INVALID", "RetryOn.TIMEOUT, RetryOn.TIMEOUT", "DSL003"),
        ("op=Project(", 'op="project", spec=dict(', "DSL011"),
        ('Copy("answer", path="draft.text")', '{"answer": "draft.text"}', "DSL003"),
        ('"values": [True, None, -2.5]', '"label": "duplicate"', "DSL016"),
        ('"values": [True, None, -2.5]', '"values": [1e999]', "DSL016"),
    ],
)
def test_refuse_untyped_or_ambiguous_arguments_at_their_source(
    tmp_path: Path, before: str, after: str, code: str
) -> None:
    path = tmp_path / "graph.py"
    source = SOURCE.read_text()
    line = source[: source.index(before)].count("\n") + 1
    path.write_text(source.replace(before, after, 1))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (error,) = result.diagnostics.errors
    assert error.code == code
    assert error.location is not None
    assert error.location.line == line


def test_invalid_retry_choice_lists_the_real_members(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(SOURCE.read_text().replace("RetryOn.ARTIFACT_INVALID", '"bad"'))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (error,) = result.diagnostics.errors
    assert error.hint is not None
    assert "RetryOn.ARTIFACT_INVALID" in error.hint
    assert "RetryOn.COMMAND_FAILED" in error.hint
    assert "bad" not in error.hint


def test_compiler_does_not_evaluate_configuration_expressions(tmp_path: Path) -> None:
    marker = tmp_path / "written"
    path = tmp_path / "graph.py"
    expression = f'open("{marker}", "w").write("data")'
    path.write_text(
        SOURCE.read_text().replace("max_attempts=2", f"max_attempts={expression}")
    )

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors[0].code == "DSL003"
    assert not marker.exists()


def test_schema_constructors_keep_names_and_data_in_their_own_positions(
    tmp_path: Path,
) -> None:
    path = tmp_path / "graph.py"
    source = SOURCE.read_text().replace(
        "    JsonType,", "    JsonType, Property, Dependency,"
    )
    schema = """Schema(
        type=JsonType.OBJECT,
        defs=[Property("label", Schema(type=JsonType.STRING, min_length=1))],
        properties=[
            Property("a", Schema(ref="#/$defs/label")),
            Property("b", Schema(type=[JsonType.NUMBER, JsonType.NULL], minimum=-1)),
            Property("c", Schema(
                type=JsonType.ARRAY, items=False, prefix_items=[True]
            )),
        ],
        required=["a"],
        dependent_required=[Dependency("b", ["c"])],
        additional_properties=False,
        examples=[{"a": "hello", "b": None, "c": [42]}],
    )"""
    path.write_text(source.replace("Schema(type=JsonType.OBJECT)", schema, 1))

    result = compile_graph(path)

    assert isinstance(result, CompiledGraph)
    assert child(result.document, "graph", "params") == {
        "type": "object",
        "$defs": {"label": {"type": "string", "minLength": 1}},
        "properties": {
            "a": {"$ref": "#/$defs/label"},
            "b": {"type": ["number", "null"], "minimum": -1},
            "c": {"type": "array", "items": False, "prefixItems": [True]},
        },
        "required": ["a"],
        "dependentRequired": {"b": ["c"]},
        "additionalProperties": False,
        "examples": [{"a": "hello", "b": None, "c": [42]}],
    }


@pytest.mark.parametrize(
    ("name", "count"),
    [
        ("README.md", 1),
        ("examples/compare-matches/README.md", 1),
        ("design/graph.md", 4),
    ],
)
def test_published_graph_snippets_compile(
    tmp_path: Path, name: str, count: int
) -> None:
    blocks = re.findall(
        r"^```python\n(.*?)^```", (ROOT / name).read_text(), re.MULTILINE | re.DOTALL
    )
    paths: list[Path] = []
    for index, block in enumerate(blocks):
        if re.search(r"@[Gg]raph\s*\(", block):
            path = tmp_path / f"graph{index}.py"
            path.write_text(block)
            paths.append(path)

    results = [compile_graph(path) for path in paths]

    assert len(results) == count
    for result in results:
        assert isinstance(result, CompiledGraph)


@pytest.mark.parametrize(
    ("example", "unused"),
    [
        ("walking-skeleton", "VcsRef, branch"),
        ("live-claude-local-git", "StructuredOutput, subgraph"),
        ("weekly-report", "approval, branch, subgraph"),
        ("review", "approval, branch"),
    ],
)
def test_unused_imports_do_not_select_a_graph_profile(
    tmp_path: Path, example: str, unused: str
) -> None:
    path = tmp_path / "graph.py"
    original = ROOT / "examples" / example / "graph.py"
    source = original.read_text()
    path.write_text(source.replace("Harness,", f"Harness, {unused},", 1))

    before = compile_graph(original)
    after = compile_graph(path)

    assert path.read_text() != source
    assert isinstance(before, CompiledGraph)
    assert isinstance(after, CompiledGraph)
    assert child(after.document, "graph", "nodes") == child(
        before.document, "graph", "nodes"
    )


def test_cannot_make_a_parameter_selection_optional(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    source = SOURCE.read_text().replace(
        "from kora.graph import (", "from kora.graph import (optional, select,"
    )
    path.write_text(
        source.replace(INPUT, 'Input("data", optional(select(PARAMS, "message")))')
    )

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (error,) = result.diagnostics.errors
    assert error.code == "DSL003"
    assert "Parameters cannot be optional" in error.message


@pytest.mark.parametrize("example", ["review", "checked-review"])
def test_inbox_agent_can_use_the_default_summary(tmp_path: Path, example: str) -> None:
    original = ROOT / "examples" / example / "graph.py"
    path = tmp_path / "graph.py"
    source = original.read_text().replace('outputs=[StructuredOutput("summary")],', "")
    path.write_text(source.replace("StructuredOutput,", ""))

    explicit = compile_graph(original)
    implicit = compile_graph(path)

    assert "StructuredOutput" not in path.read_text()
    assert isinstance(explicit, CompiledGraph)
    assert isinstance(implicit, CompiledGraph)
    assert child(implicit.document, "graph", "nodes") == child(
        explicit.document, "graph", "nodes"
    )


@pytest.mark.parametrize(
    ("example", "expected", "invalid"),
    [
        (
            "live-claude-local-git",
            "ApprovalTarget.CHANGE",
            "ApprovalTarget.WINNER_CHANGE",
        ),
        ("sql_orders", "ApprovalTarget.WINNER_CHANGE", "ApprovalTarget.CHANGE"),
    ],
)
def test_approval_suggests_only_the_target_of_the_declared_graph(
    tmp_path: Path, example: str, expected: str, invalid: str
) -> None:
    path = tmp_path / "graph.py"
    source = (ROOT / "examples" / example / "graph.py").read_text()
    line = source[: source.index(expected)].count("\n") + 1
    path.write_text(source.replace(expected, invalid))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (finding,) = result.diagnostics.errors
    assert finding.code == "DSL003"
    assert finding.location is not None
    assert finding.location.line == line
    assert finding.hint == f"Choose {expected}."


@pytest.mark.parametrize(
    ("declared", "access"),
    [
        ('StructuredOutput("note")', "step.port"),
        ('StructuredOutput("summary")', "step.summary"),
    ],
)
def test_unknown_port_suggests_the_declared_output(
    tmp_path: Path, declared: str, access: str
) -> None:
    path = tmp_path / "graph.py"
    source = SOURCE.read_text().replace('StructuredOutput("note")', declared)
    path.write_text(source.replace("extract.port", "extract.summmary"))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (finding,) = result.diagnostics.errors
    assert finding.hint is not None
    assert access in finding.hint


def test_branch_has_no_suggested_port(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    source = SOURCE.read_text().replace(
        "from kora.graph import (", "from kora.graph import (branch,"
    )
    source = source.replace(
        "    _finish = node.transform(",
        """    route = branch(
        "route", inputs=[Input("answer", extract.port)],
        when="true", then=extract, otherwise=_finish,
    )
    _finish = node.transform(""",
    )
    path.write_text(
        source.replace('Input("draft", extract.port)', 'Input("draft", route.port)')
    )

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (finding,) = result.diagnostics.errors
    assert finding.code == "DSL003"
    assert "branch has no output" in finding.message
    assert finding.hint is not None
    assert "step.port" not in finding.hint


@pytest.mark.parametrize(
    "example", ["checked-review", "compare-matches", "match-request", "weekly-report"]
)
def test_agent_port_always_refers_to_the_declared_summary(
    tmp_path: Path, example: str
) -> None:
    original = ROOT / "examples" / example / "graph.py"
    source = original.read_text()
    path = tmp_path / "graph.py"
    path.write_text(source.replace(".summary", ".port"))

    named = compile_graph(original)
    generic = compile_graph(path)

    assert ".summary" in source
    assert isinstance(named, CompiledGraph)
    assert isinstance(generic, CompiledGraph)
    assert child(generic.document, "graph", "nodes") == child(
        named.document, "graph", "nodes"
    )


@pytest.mark.parametrize(
    ("before", "after", "suggestion"),
    [
        (
            "from kora.graph import",
            "from kora import",
            "from kora.graph import graph, node",
        ),
        (f"[{INPUT}]", '{"data": PARAMS}', "Input(name, source)"),
        (RETRY, '{"max_attempts": 2}', "Retry(max_attempts=2, retry_on=[RetryOn."),
        (INPUT, '{"data": PARAMS}', "name, source"),
        ("[RetryOn.ARTIFACT_INVALID]", "RetryOn.TIMEOUT", "retry_on=[RetryOn.TIMEOUT]"),
    ],
)
def test_invalid_declarations_suggest_typed_arguments(
    tmp_path: Path, before: str, after: str, suggestion: str
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(SOURCE.read_text().replace(before, after, 1))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (finding,) = result.diagnostics.errors
    assert finding.hint is not None
    assert suggestion in finding.hint


@pytest.mark.parametrize("name", ["Budget", "Concurrency"])
def test_unsupported_policy_import_names_the_policy_and_valid_choices(
    tmp_path: Path, name: str
) -> None:
    source = tmp_path / "graph.py"
    source.write_text(
        SOURCE.read_text().replace("import Retry,", f"import {name}, Retry,")
    )

    result = compile_graph(source)

    assert isinstance(result, CompileFindings)
    issue = result.diagnostics.errors[0]
    assert issue.code == "DSL016"
    assert name in issue.message
    assert (
        issue.hint == "Supported imports from kora.policy: Retry, RetryOn, TriggerRule."
    )


def test_unknown_module_suggests_supported_modules(tmp_path: Path) -> None:
    source = tmp_path / "graph.py"
    source.write_text("from kora.policies import Budget\n" + SOURCE.read_text())

    result = compile_graph(source)

    assert isinstance(result, CompileFindings)
    issue = result.diagnostics.errors[0]
    assert issue.code == "DSL016"
    assert "Budget" in issue.message
    assert "kora.policies" in issue.message
    assert issue.hint is not None
    assert "kora.policy" in issue.hint
    assert "import graph, node" not in issue.hint
