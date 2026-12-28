from pathlib import Path

import pytest

from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.engine.graph_output_cases import child

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/compare-matches/graph.py"
PERSONAL = DeploymentSelection("codex", UNENFORCED, personal=True)


def test_comparison_uses_explicit_inputs_and_requires_personal_execution(
    tmp_path: Path,
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        EXAMPLE.read_text()
        .replace('Input("left", by_cause.summary)', 'Input("right", by_cause.summary)')
        .replace(
            'Input("right", by_symptom.summary)', 'Input("left", by_symptom.summary)'
        )
        .replace('"compare"', '"combine"')
    )

    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    raw = compiled.document
    nodes = child(raw, "graph", "nodes")
    child(raw, "graph")["nodes"] = dict(reversed(nodes.items()))
    document = GraphDocument.model_validate(raw)
    personal = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)
    other = [
        check_deployment_document(document, profile, DEFAULT_POLICY)
        for profile in (
            DeploymentSelection("codex", UNENFORCED, team_agent=True),
            DeploymentSelection("codex", UNENFORCED),
        )
    ]

    assert personal.deployable
    assert all(not result.deployable for result in other)
    assert set(nodes) == {"combine", "cause", "symptom"}
    data = {"type": "StructuredOutput", "from": "$params"}
    for name in ("cause", "symptom"):
        assert child(nodes, name, "inputs") == {"data": data}
        assert "depends_on" not in child(nodes, name)
    assert child(nodes, "combine", "inputs") == {
        "data": data,
        "left": {"type": "StructuredOutput", "from": "symptom", "output": "summary"},
        "right": {"type": "StructuredOutput", "from": "cause", "output": "summary"},
    }


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("by_symptom.summary", "by_cause.summary"),
        ("by_symptom.summary", "by_symptom.session"),
        ("by_symptom.summary", "unknown.summary"),
        ("by_symptom =", "by_cause ="),
        ("_compare =", "by_cause ="),
        ('"symptom"', '"cause"'),
        ('"compare"', '"cause"'),
        ('"right"', '"left"'),
        ('"left"', '"other"'),
        ("Harness.CODEX", "Harness.UNKNOWN"),
        ('"kora.standalone.feedback_report"', '"untrusted"'),
        ("output_schema=Matches", "output_schema=NumericMatches"),
    ],
)
def test_comparison_requires_two_distinct_typed_answers(
    tmp_path: Path, old: str, new: str
) -> None:
    path = tmp_path / "graph.py"
    source = EXAMPLE.read_text()
    if new == "output_schema=NumericMatches":
        source = source.replace(
            "class Matches(BaseModel):",
            "class NumericMatches(BaseModel):\n    ids: list[int]\n\n\n"
            "class Matches(BaseModel):",
        )
    assert old in source
    path.write_text(source.replace(old, new, 1))

    compiled = compile_graph(path)

    assert isinstance(compiled, CompileFindings)
    assert compiled.diagnostics.errors


@pytest.mark.parametrize(
    ("path", "change"),
    [
        (("cause",), {"depends_on": ["symptom"]}),
        (("symptom",), {"retry": {"max_attempts": 2}}),
        (("cause",), {"attempt_invariant": True}),
        (("symptom", "config"), {"tool_policy": {"allow": ["*"]}}),
        (("cause", "config"), {"harness": "claude"}),
        (("symptom", "config"), {"prompt": "a" * 65536}),
        (("symptom", "config"), {"prompt": "{{ hidden }}"}),
        (("cause", "config"), {"output_schema": {"type": "object"}}),
        (("symptom", "inputs", "data"), {"from": "cause", "output": "summary"}),
        (("compare",), {"trigger_rule": "one_success"}),
        (("compare", "inputs", "right"), {"from": "cause"}),
        (("compare", "inputs", "left"), {"optional": True}),
        (("compare", "inputs", "left"), {"type": "AgentSession", "output": "session"}),
        (("compare", "inputs", "data"), {"path": "items"}),
        (
            ("compare", "inputs"),
            {"extra": {"type": "StructuredOutput", "from": "$params"}},
        ),
        (("compare", "config"), {"cmd": ["python", "-c", "pass"]}),
        (("compare", "config"), {"output_file": "other.json"}),
    ],
)
def test_direct_ir_cannot_extend_the_personal_comparison(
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
