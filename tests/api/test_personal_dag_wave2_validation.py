from hashlib import sha256
from pathlib import Path

import pytest

from kora.engine.retry import NEVER_RETRY_CLASSES
from kora.graph import CompiledGraph, CompileFindings, compile_graph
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
    b = node.agent("b", harness=Harness.CODEX, prompt="b",
        inputs=[Input("data", PARAMS)], output_schema=Note, retry=Retry(max_attempts=2))
"""
)
POLICY = "Retry(max_attempts=2)"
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
    ("policy", "message"),
    [
        ("Retry()", "Retry requires max_attempts"),
        ("Retry(2)", "explicit arguments for Retry"),
        ('Retry(max_attempts=2, predicate="true")', "Unsupported field for Retry"),
        ('Retry(max_attempts=2, strategy="resume")', "Unsupported field for Retry"),
        (
            "Retry(max_attempts=2, retry_on=RetryOn.TIMEOUT)",
            "list of retryable error classes",
        ),
        (
            "Retry(max_attempts=2, retry_on=[RetryOn.TIMEOUT, RetryOn.TIMEOUT])",
            "distinct retryable error classes",
        ),
        ("Retry(max_attempts=2, retry_on=[Harness.PI])", "RetryOn"),
        ('Retry(max_attempts=2, retry_on=["timeout"])', "RetryOn"),
        *(
            (
                f"Retry(max_attempts=2, retry_on=[RetryOn.{value.upper()}])",
                "RetryOn",
            )
            for value in [
                *sorted(item.value for item in NEVER_RETRY_CLASSES),
                "transient_error",
                "provider_limited",
                "infrastructure",
            ]
        ),
    ],
)
def test_unsupported_retries(tmp_path: Path, policy: str, message: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(SINGLE.replace(POLICY, policy))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    finding = result.diagnostics.errors[0]
    assert finding.code == "DSL003"
    assert message in finding.message
    assert finding.location is not None
    assert finding.location.line == len(SINGLE.splitlines())


@pytest.mark.parametrize(
    "source",
    [
        LOOP.replace('return Export("result", accept.output)', "return Export()"),
        LOOP.replace(
            'return Export("result", accept.output)',
            'return Export("result", draft.summary)',
        ),
        LOOP.replace('return Export("result", accept.output)', "pass"),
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
        LOOP.replace("otherwise=FAIL_ATTEMPT", "otherwise=draft"),
        LOOP.replace("refined.result", "refined.missing"),
        LOOP.replace("    seed =", "    import os\n    seed ="),
        RETRY.replace("otherwise=review", "otherwise=FAIL_ATTEMPT"),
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


def test_retry_budget_counts_one_declared_fan_out(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    definitions = LOOP.split("@graph(")[0].replace(
        "branch, graph,", "branch, graph, select,"
    )
    path.write_text(
        definitions
        + """@subgraph
def annotate():
    note = node.agent("note", harness=Harness.CODEX, prompt="annotate",
        inputs=[Input("item", PARAMS)], output_schema=Note)
    return Export("result", note.summary)


@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow():
    refined = node.subgraph("refine", body=refine_body, max_attempts=2)
    notes = node.fan_out("notes", items=select(PARAMS, "items"),
        body=annotate, max_items=64)
    publish = node.agent("publish", harness=Harness.CODEX, prompt="publish",
        inputs=[Input("note", refined.result), Input("notes", notes.output)],
        output_schema=Note)
"""
    )
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    document = GraphDocument.model_validate(compiled.document)

    result = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)

    assert result.deployable, result.diagnostics.errors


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
            "a93fa153a45b93eb25c2b0d21754b782f9ea734cf71746cdac051cbff7e70b38"
        ),
        "compare-matches": (
            "bc818041e5680bfe17bdd6c848f410dfb77c67350611dd29fe2e4c575fc2d091"
        ),
        "feedback": (
            "c303a4eae86fdb5c96f4b08aea23c7d20f9171ec1579f9a060311370e349cb41"
        ),
        "live-claude-local-git": (
            "53d89d957dafdf8fe01f75b71e9de83e9b0390bb8a455bf2fa8e7db144ebe6c1"
        ),
        "match-request": (
            "e5a7a1cd285a6342dc6e92424ad426841979edcf634349a6551f7fbb1d723212"
        ),
        "review": ("2ab0be22b325edf75f8c49176cffa127e51965837f0b4fac6534fb94cd5ac193"),
        "sql_orders": (
            "0196dc4e8a48a33f92c4f3ae4193011bfa41411f8336cc36edc5c36f92324157"
        ),
        "support-topic": (
            "fbc1cb5b7095994573c7048ed83575f67969a791fb57da40863a830a65375b6d"
        ),
        "walking-skeleton": (
            "de2334ffbe175db6237b261a1cdb7d59fe573e9dfa5124c01a9aca801d77887f"
        ),
        "weekly-report": (
            "f5f1e1c8bf5d9a6b0b85235658df45bceb373229d4a48056bced126869b6bd01"
        ),
    }

    compiled = {name: compile_graph(root / name / "graph.py") for name in expected}

    for name, graph in compiled.items():
        assert isinstance(graph, CompiledGraph)
        assert sha256(graph.text.encode()).hexdigest() == expected[name]
