from hashlib import sha256
from pathlib import Path

import pytest

from kora.dsl import CompiledGraph, CompileFindings, compile_graph
from kora.engine.retry import NEVER_RETRY_CLASSES
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.api.personal_wave2_support import LOOP, RETRY
from tests.engine.graph_output_cases import child

SINGLE = (
    RETRY.split("    split =")[0]
    + """
    b = node.agent("b", harness="codex", prompt="b", inputs={"data":"$params"},
        output_schema=Note, retry={"max_attempts": 2})
"""
)
POLICY = '{"max_attempts": 2}'
PERSONAL = DeploymentSelection("codex", UNENFORCED, personal=True)
TEAM = DeploymentSelection("codex", UNENFORCED, team_agent=True)


@pytest.mark.parametrize("value", ["0", "4", "True", "1.5", '"2"', "-1"])
@pytest.mark.parametrize("loop", [True, False])
def test_attempt_bounds(tmp_path: Path, value: str, loop: bool) -> None:
    text, token = (LOOP, "max_attempts=2") if loop else (RETRY, POLICY)
    path = tmp_path / "graph.py"
    path.write_text(text.replace(token, token.replace("2", value)))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    finding = result.diagnostics.errors[0]
    assert finding.code == "DSL003"
    assert "1 to 3" in finding.message
    assert finding.location is not None
    assert finding.location.line == text.split(token)[0].count("\n") + 1


@pytest.mark.parametrize(
    "policy",
    [
        {},
        {"max_attempts": 2, "predicate": "true"},
        {"max_attempts": 2, "strategy": "resume"},
        {"max_attempts": 2, "retry_on": "timeout"},
        {"max_attempts": 2, "retry_on": ["timeout", "timeout"]},
        *(
            {"max_attempts": 2, "retry_on": [value]}
            for value in [
                *sorted(item.value for item in NEVER_RETRY_CLASSES),
                "transient_error",
                "provider_limited",
                "infrastructure",
            ]
        ),
    ],
)
def test_unsupported_retries(tmp_path: Path, policy: JsonObject) -> None:
    path = tmp_path / "graph.py"
    path.write_text(SINGLE.replace(POLICY, repr(policy)))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    finding = result.diagnostics.errors[0]
    assert finding.code == "DSL003"
    assert finding.location is not None
    assert finding.location.line == len(SINGLE.splitlines())


@pytest.mark.parametrize(
    "source",
    [
        LOOP.replace('return {"result": accept.output}', "return {}"),
        LOOP.replace(
            'return {"result": accept.output}', 'return {"result": draft.summary}'
        ),
        LOOP.replace('return {"result": accept.output}', "pass"),
        LOOP.replace(
            "draft = node.agent(",
            'child = node.subgraph("child", body=refine_body, max_attempts=2)\n'
            "    draft = node.agent(",
        ),
        LOOP.replace("seed.summary", "check.summary"),
        LOOP.replace(
            "output_schema=Check,", "output_schema=Check, attempt_invariant=True,"
        ),
        LOOP.replace("attempt_invariant=True", "attempt_invariant=False"),
        LOOP.replace("node.transform(", "node.check("),
        LOOP.replace('otherwise="$fail_attempt"', "otherwise=draft"),
        LOOP.replace("refined.result", "refined.missing"),
        LOOP.replace("    seed =", "    import os\n    seed ="),
        RETRY.replace("otherwise=review", 'otherwise="$fail_attempt"'),
        SINGLE.replace("retry=", "attempt_invariant=True, retry="),
    ],
)
def test_invalid_body_or_scope(tmp_path: Path, source: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source)

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors


@pytest.mark.parametrize(
    "source", [SINGLE, RETRY, LOOP, LOOP.replace("max_attempts=2", "max_attempts=1")]
)
def test_personal_only(tmp_path: Path, source: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    document = GraphDocument.model_validate(compiled.document)

    local = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)
    team = check_deployment_document(document, TEAM, DEFAULT_POLICY)

    assert local.deployable
    assert not team.deployable


@pytest.mark.parametrize(
    "policy",
    [
        {"max_attempts": 4},
        {"max_attempts": 2, "strategy": "resume"},
        *(
            {"max_attempts": 2, "retry_on": [item.value]}
            for item in sorted(NEVER_RETRY_CLASSES)
        ),
    ],
)
def test_direct_ir_rechecks_node_policy(tmp_path: Path, policy: JsonObject) -> None:
    path = tmp_path / "graph.py"
    path.write_text(SINGLE)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    raw = compiled.document
    child(raw, "graph", "nodes", "b")["retry"] = policy
    document = GraphDocument.model_validate(raw)

    local = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)
    team = check_deployment_document(document, TEAM, DEFAULT_POLICY)

    assert not local.deployable
    assert not team.deployable


@pytest.mark.parametrize(
    "policy",
    [
        {"max_attempts": 4, "retry_on": ["attempt_failed"]},
        {"max_attempts": 2, "retry_on": ["timeout"]},
        {"max_attempts": 2, "retry_on": ["attempt_failed"], "strategy": "resume"},
    ],
)
def test_direct_ir_rechecks_body_policy(tmp_path: Path, policy: JsonObject) -> None:
    path = tmp_path / "graph.py"
    path.write_text(LOOP)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    raw = compiled.document
    child(raw, "graph", "subgraphs", "refine_body")["retry"] = policy
    document = GraphDocument.model_validate(raw)

    local = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)
    team = check_deployment_document(document, TEAM, DEFAULT_POLICY)

    assert not local.deployable
    assert not team.deployable


def test_native_body_and_expanded_node_bound(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(LOOP)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    raw = compiled.document
    body = child(raw, "graph", "subgraphs", "refine_body")
    steps = child(body, "nodes")
    for index in range(11):
        steps[f"extra{index}"] = child(steps, "draft")
    document = GraphDocument.model_validate(raw)

    result = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)

    assert body["retry"] == {"max_attempts": 2, "retry_on": ["attempt_failed"]}
    assert child(steps, "seed")["attempt_invariant"] is True
    assert child(steps, "gate", "config")["else"] == ["$fail_attempt"]
    assert child(body, "outputs", "result") == {
        "from": "accept",
        "output": "output",
        "type": "StructuredOutput",
    }
    assert child(raw, "graph", "nodes", "refine")["kind"] == "subgraph"
    assert not result.deployable
    assert any("32 nodes" in error.message for error in result.diagnostics.errors)
    assert all(
        "Additional attempts" not in error.message
        for error in result.diagnostics.errors
    )


def test_examples_compile_identically_to_wave_one() -> None:
    root = Path(__file__).resolve().parents[2] / "examples"
    expected = {
        "ci-triage": (
            "6c753493509878401f3546fb9242753b4b031bb99f32c6eb673e38468a4fb803"
        ),
        "compare-matches": (
            "6b1ab0b4438dac8ef93c144fcfba39b856437e199acfb9c7a1646921c02e9cae"
        ),
        "feedback": (
            "3554355da9959f522a7d0cff0e3a6733b7db26c91d65c90a7838486de522d424"
        ),
        "live-claude-local-git": (
            "2ea7a4cb410212951590f32a8c67d27fd805297fbaafa39705519e7cd491c67d"
        ),
        "match-request": (
            "2bdd9a4003bc625c721dfc4c4bbdf34aa092a5c956cb36a31e7ae525e52e488d"
        ),
        "review": ("a65e0777bfef6d9971e396c0145e2104815d3a89b360297347de3dbaf8d255da"),
        "sql_orders": (
            "e08010705eae0f4e40c7698e54875d33e5aa39ff715f2870c18b3b9c2d544b98"
        ),
        "support-topic": (
            "19bbdeebac151a9de1ee1e128137c059e21d0efc68ad4f3ebd1f38d7ba21dad8"
        ),
        "walking-skeleton": (
            "9e0545d1339780a114a5c9d815dcd542806e9c0fdf6e098d0625a5379bf0c22b"
        ),
        "weekly-report": (
            "489297fb79dbe30b135ab84a17fb89a890a3aecb237b8bcbb923e4c961aca8c1"
        ),
    }

    compiled = {name: compile_graph(root / name / "graph.py") for name in expected}

    for name, graph in compiled.items():
        assert isinstance(graph, CompiledGraph)
        assert sha256(graph.text.encode()).hexdigest() == expected[name]
