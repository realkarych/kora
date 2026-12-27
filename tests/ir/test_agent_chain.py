from pathlib import Path

import pytest

from kora.dsl.compiler import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import (
    DeploymentSelection,
    check_authored_document,
    check_deployment_document,
)
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.engine.graph_output_cases import child

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/ci-triage/graph.py"
PERSONAL = DeploymentSelection("codex", UNENFORCED, personal=True)


def compiled() -> JsonObject:
    result = compile_graph(EXAMPLE)
    assert isinstance(result, CompiledGraph)
    return result.document


def test_static_summary_reference_is_an_order_independent_typed_edge(
    tmp_path: Path,
) -> None:
    source = tmp_path / "example.py"
    source.write_text(
        EXAMPLE.read_text()
        .replace("ci_triage", "another_job")
        .replace('"triage"', '"produce"')
        .replace('"check_evidence"', '"consume"')
        .replace("first", "author")
        .replace(
            'Input("data", PARAMS), Input("draft", author.summary)',
            'Input("draft", author.summary), Input("data", PARAMS)',
        )
    )

    result = compile_graph(source)

    assert 'Input("draft", author.summary), Input("data", PARAMS)' in source.read_text()
    assert isinstance(result, CompiledGraph)
    raw = result.document
    nodes = child(raw, "graph", "nodes")
    assert "depends_on" not in child(nodes, "consume")
    assert child(nodes, "consume", "inputs") == {
        "data": {"type": "StructuredOutput", "from": "$params"},
        "draft": {"type": "StructuredOutput", "from": "produce", "output": "summary"},
    }
    nodes["produce"] = nodes.pop("produce")
    document = GraphDocument.model_validate(raw)
    assert check_deployment_document(document, PERSONAL, DEFAULT_POLICY).deployable
    for installation in (
        DeploymentSelection("codex", UNENFORCED),
        DeploymentSelection("codex", UNENFORCED, team_agent=True),
    ):
        rejected = check_deployment_document(document, installation, DEFAULT_POLICY)
        assert not rejected.deployable
        assert "IR028" in {error.code for error in rejected.diagnostics.errors}


@pytest.mark.parametrize(
    "binding",
    [
        'Input("data", PARAMS), Input("data", PARAMS)',
        'Input("draft", first.decision)',
        'Input("data", PARAMS.log), Input("draft", first.summary)',
        'Input("data", PARAMS), Input("draft", first.session)',
        'Input("data", PARAMS), Input("draft", first.summary.cause)',
        'Input("data", PARAMS), Input("draft", other.summary)',
        'Input("data", PARAMS), Input("draft", _review.summary)',
        'Input("data", PARAMS), Input("draft", "first.summary")',
        'Input("data", PARAMS), Input("draft", first.summary), '
        'Input("draft", first.summary)',
        'Input("data", PARAMS), Input("draft", first.summary), '
        'Input("tool", first.session)',
    ],
)
def test_compiler_rejects_other_input_bindings(tmp_path: Path, binding: str) -> None:
    source = tmp_path / "example.py"
    original = EXAMPLE.read_text()
    inputs = 'Input("data", PARAMS), Input("draft", first.summary)'
    assert inputs in original
    source.write_text(original.replace(inputs, binding))

    result = compile_graph(source)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors[0].code == "DSL003"


def test_static_compiler_does_not_execute_an_input_expression(tmp_path: Path) -> None:
    source = tmp_path / "example.py"
    marker = tmp_path / "marker"
    source.write_text(
        EXAMPLE.read_text().replace("first.summary", f"open({str(marker)!r}, 'w')")
    )

    result = compile_graph(source)

    assert isinstance(result, CompileFindings)
    assert not marker.exists()


@pytest.mark.parametrize(
    ("path", "changes"),
    [
        (("inputs", "data"), {"path": "log.missing"}),
        (("inputs", "draft"), {"from": "unknown"}),
        (("inputs", "draft"), {"from": "check_evidence"}),
        (("inputs", "draft"), {"optional": True}),
        (("inputs", "draft"), {"path": "unknown"}),
        (("inputs", "draft"), {"output": "session", "type": "AgentSession"}),
        (("inputs", "draft"), {"type": "AgentSession"}),
        (("config",), {"harness": "unknown"}),
        (("config",), {"prompt": "Evaluate {{ draft }}"}),
        (("config",), {"trust_repo_config": True}),
        (("config",), {"tool_policy": {"allow": ["*"]}}),
        (("config",), {"workspace": {"repo": "elsewhere"}}),
        ((), {"trigger_rule": "all_done"}),
        ((), {"depends_on": ["triage"]}),
    ],
)
def test_submitted_ir_cannot_weaken_the_required_data_dependency(
    path: tuple[str, ...],
    changes: JsonObject,
) -> None:
    raw = compiled()
    child(raw, "graph", "nodes", "check_evidence", *path).update(changes)
    document = GraphDocument.model_validate(raw)

    authored = check_authored_document(document)
    deployed = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)

    assert not authored.diagnostics.valid
    assert not deployed.deployable


@pytest.mark.parametrize(
    "name",
    ["feedback", "ci-triage", "weekly-report", "match-request", "compare-matches"],
)
@pytest.mark.parametrize("harness", ["pi", "claude"])
def test_personal_harness_uses_the_same_graph_shapes_with_an_exact_selection(
    name: str, harness: str, tmp_path: Path
) -> None:
    original = EXAMPLE.parents[1] / name / "graph.py"
    source = tmp_path / "graph.py"
    source.write_text(
        original.read_text().replace("Harness.CODEX", f"Harness.{harness.upper()}")
    )
    installation = DeploymentSelection(harness, UNENFORCED, personal=True)

    result = compile_graph(source)

    assert isinstance(result, CompiledGraph)
    document = GraphDocument.model_validate(result.document)
    assert check_deployment_document(document, installation, DEFAULT_POLICY).deployable
    assert not check_deployment_document(document, PERSONAL, DEFAULT_POLICY).deployable
    team = DeploymentSelection(harness, UNENFORCED, team_agent=True)
    assert check_deployment_document(document, team, DEFAULT_POLICY).deployable == (
        harness == "pi" and name == "feedback"
    )


def test_mixed_claude_chain_requires_one_selected_harness(tmp_path: Path) -> None:
    source = tmp_path / "graph.py"
    source.write_text(EXAMPLE.read_text().replace("Harness.CODEX", "Harness.CLAUDE", 1))

    compiled_graph = compile_graph(source)

    assert isinstance(compiled_graph, CompiledGraph)
    document = GraphDocument.model_validate(compiled_graph.document)
    for harness in ("codex", "claude"):
        selected = DeploymentSelection(harness, UNENFORCED, personal=True)
        rejected = check_deployment_document(document, selected, DEFAULT_POLICY)
        assert not rejected.deployable
        assert "IR018" in {error.code for error in rejected.diagnostics.errors}
