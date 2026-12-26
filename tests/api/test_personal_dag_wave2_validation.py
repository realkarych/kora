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
            "ec4b9b4fc1ed0b8db233b7d9788bb45400d6d684f4573c072fd30eb158ffb1ea"
        ),
        "compare-matches": (
            "479b18108f368ecd4f6a229e268c7bbea123f7bdc5e05248213a6aa8c1a7d9f3"
        ),
        "feedback": (
            "8a2eb419b8a2c48e1f76d9eb8fa5358acab88962ce1d848e56cf7ce965c15df7"
        ),
        "live-claude-local-git": (
            "8f84d25d67a7eb6be79d12bd62438cac9b02886b6ddb4ed859a13236886288af"
        ),
        "match-request": (
            "5a61e372505aac5b366201e6df00e7028bcff415f27ed8dc5149a0c61c57d030"
        ),
        "review": ("479c4721a278a2cee283bbb4dac3f8c57ff21920524c3052858b1ed25e5f2075"),
        "sql_orders": (
            "da079e4d1d18cf54bb2078662a85b72bf3bd24d4f966d02768f942f2131ed921"
        ),
        "support-topic": (
            "9e7d828a23c1cd378ef12689ed3db3de7be5b792005dc2644b008a8018d2d855"
        ),
        "walking-skeleton": (
            "0e82791df87a928d82dbf440945142fa661d4d4ea27b2f79f6a42bde3aa007ce"
        ),
        "weekly-report": (
            "35a3d84173999803164335c5ee1dfa705810f8d4de70ce628e90087780871f81"
        ),
    }

    compiled = {name: compile_graph(root / name / "graph.py") for name in expected}

    for name, graph in compiled.items():
        assert isinstance(graph, CompiledGraph)
        assert sha256(graph.text.encode()).hexdigest() == expected[name]
