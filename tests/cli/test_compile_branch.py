from pathlib import Path

import pytest

from kora.dsl import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.engine.graph_output_cases import child

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/match-request/graph.py"
PERSONAL = DeploymentSelection("codex", UNENFORCED, personal_codex=True)


def test_reordered_report_branch_keeps_the_declared_targets_and_data_edges(
    tmp_path: Path,
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        EXAMPLE.read_text()
        .replace('"link"', '"publish"')
        .replace("then=link, else_=review", "then=review, else_=link")
        .replace('"find"', '"producer"')
    )

    first = compile_graph(path)
    second = compile_graph(path)
    assert isinstance(first, CompiledGraph)
    assert isinstance(second, CompiledGraph)
    raw = first.document
    nodes = child(raw, "graph", "nodes")
    child(raw, "graph")["nodes"] = dict(reversed(nodes.items()))
    document = GraphDocument.model_validate(raw)
    personal = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)
    team = check_deployment_document(
        document,
        DeploymentSelection("codex", UNENFORCED, team_codex=True),
        DEFAULT_POLICY,
    )

    assert first.text == second.text
    assert personal.deployable
    assert not team.deployable
    assert child(nodes, "decide", "config") == {
        "cases": [{"when": "size(inputs.choice.ids) == 1", "to": ["review"]}],
        "else": ["publish"],
    }
    summary = {"from": "producer", "type": "StructuredOutput", "output": "summary"}
    assert child(nodes, "decide", "inputs", "choice") == summary
    for name, binding in (("review", "suggestions"), ("publish", "matches")):
        assert child(nodes, name)["depends_on"] == ["decide"]
        assert child(nodes, name, "inputs", binding) == summary


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("then=link", "then=missing"),
        ("else_=review", "else_=link"),
        ("choice=match.summary", "choice=match.session"),
        ("size(inputs.choice.ids) == 1", "inputs.choice.ids"),
        ("size(inputs.choice.ids) == 1", "inputs.choice.missing == 1"),
        (
            '"kora.standalone.feedback_report"',
            '"kora.standalone.feedback_report","--extra"',
        ),
        ('"decide"', '"link"'),
        ('"items": {"type": "string"}', '"items": {"type": "integer"}'),
    ],
)
def test_branch_requires_checked_boolean_and_bound_targets(
    tmp_path: Path, old: str, new: str
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(EXAMPLE.read_text().replace(old, new))

    compiled = compile_graph(path)

    assert isinstance(compiled, CompileFindings)
    assert compiled.diagnostics.errors


@pytest.mark.parametrize(
    ("path", "change"),
    [
        (("decide", "inputs", "choice"), {"output": "session", "type": "AgentSession"}),
        (("decide", "inputs", "choice"), {"from": "link"}),
        (("decide", "inputs", "choice"), {"optional": True}),
        (("decide", "config"), {"else": ["link"]}),
        (("link",), {"depends_on": []}),
        (("review",), {"trigger_rule": "one_success"}),
        (("review", "config"), {"cmd": ["python", "-c", "pass"]}),
        (("review", "config"), {"env": {"PATH": "other"}}),
        (("link", "inputs", "matches"), {"type": "AgentSession"}),
        (("link", "inputs", "matches"), {"from": "review", "output": "report"}),
    ],
)
def test_direct_ir_cannot_bypass_the_branch_or_change_the_command(
    path: tuple[str, ...], change: JsonObject
) -> None:
    compiled = compile_graph(EXAMPLE)
    assert isinstance(compiled, CompiledGraph)
    raw = compiled.document
    child(raw, "graph", "nodes", *path).update(change)
    document = GraphDocument.model_validate(raw)

    checked = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)

    assert not checked.deployable
    assert checked.diagnostics.errors


def test_branch_requires_terminal_targets_and_a_final_branch(tmp_path: Path) -> None:
    incomplete = tmp_path / "incomplete.py"
    extended = tmp_path / "extended.py"
    inserted = tmp_path / "inserted.py"
    source = EXAMPLE.read_text()
    function_line = source[: source.index("def match_request")].count("\n") + 1
    prefix, branch = source.split("    branch(", 1)
    statement = "    link >> review\n"
    incomplete.write_text(prefix)
    extended.write_text(source + statement)
    inserted.write_text(prefix + statement + "    branch(" + branch)

    missing = compile_graph(incomplete)
    extra = compile_graph(extended)
    before = compile_graph(inserted)

    assert isinstance(missing, CompileFindings)
    (required,) = missing.diagnostics.errors
    assert required.code == "DSL016"
    assert required.location is not None
    assert required.location.line == function_line
    assert "final branch(...)" in required.message
    assert isinstance(extra, CompileFindings)
    (trailing,) = extra.diagnostics.errors
    assert trailing.code == "DSL016"
    assert trailing.location is not None
    assert trailing.location.line == len(source.splitlines()) + 1
    assert "after branch(...)" in trailing.message
    assert "terminal steps" in trailing.message
    assert isinstance(before, CompileFindings)
    (unexpected,) = before.diagnostics.errors
    assert unexpected.code == "DSL016"
    assert unexpected.location is not None
    assert unexpected.location.line == len(prefix.splitlines()) + 1
    assert "before branch(...)" in unexpected.message
