from pathlib import Path

import pytest

from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import (
    DeploymentSelection,
    check_deployment_document,
    installation_findings,
)
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from kora.ir.standard_schema_policy import SchemaDomain
from kora.ir.standard_schema_validation import validate_standard_schema
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.cli.test_compile_command import compile_json, findings_from
from tests.engine.graph_output_cases import child
from tests.ir.standard_schema_cases import binding, source

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/weekly-report/graph.py"
PERSONAL = DeploymentSelection("codex", UNENFORCED, personal=True)


@pytest.fixture
def report_ir() -> JsonObject:
    compiled = compile_graph(EXAMPLE)
    assert isinstance(compiled, CompiledGraph)
    return compiled.document


@pytest.mark.asyncio
async def test_report_declines_a_custom_command_without_echoing_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "warehouse.py"
    path.write_text(
        EXAMPLE.read_text().replace(
            '["python", "-m", "kora.standalone.feedback_report"]',
            '["pytest", "private-shipment-check"]',
        )
    )

    result = await compile_json(path)

    assert result.code == 1
    assert not result.stdout
    (error,) = findings_from(result).errors
    assert error.code == "DSL016"
    assert "arbitrary commands" in error.message
    assert error.hint is not None
    assert "feedback_report" in error.hint
    assert "node.step" in error.hint
    assert b"private-shipment-check" not in result.stderr


def test_weekly_report_deploys_with_both_required_inputs(report_ir: JsonObject) -> None:
    graph = child(report_ir, "graph")
    agent = child(graph, "nodes", "triage")
    command = child(graph, "nodes", "rank")
    data = {"type": "StructuredOutput", "from": "$params"}
    document = GraphDocument.model_validate(report_ir)

    result = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)

    assert result.deployable
    assert (graph["id"], graph["namespace"]) == ("weekly_report", "default")
    params = child(graph, "params")
    assert params["type"] == "object"
    assert params["required"] == ["messages"]
    messages = child(params, "properties", "messages")
    assert messages["type"] == "array"
    assert "customer_id" in str(messages["description"])
    assert agent["inputs"] == {"data": data}
    assert agent["outputs"] == {
        "session": {"type": "AgentSession"},
        "summary": {"type": "StructuredOutput"},
    }
    assert command["inputs"] == {
        "data": data,
        "groups": {"type": "StructuredOutput", "from": "triage", "output": "summary"},
    }
    assert command["config"] == {
        "cmd": ["python", "-m", "kora.standalone.feedback_report"],
        "workspace": {"repo": "local"},
        "output_file": "report.json",
    }
    assert command["outputs"] == {
        "result": {"type": "CommandResult"},
        "report": {"type": "StructuredOutput"},
    }


def test_report_uses_declared_ids_in_either_ir_order(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    text = EXAMPLE.read_text().replace("classify", "assign")
    path.write_text(text.replace('"triage"', '"sort"').replace('"rank"', '"count"'))

    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    ir = compiled.document
    nodes = child(ir, "graph", "nodes")
    child(ir, "graph")["nodes"] = dict(reversed(nodes.items()))
    result = check_deployment_document(
        GraphDocument.model_validate(ir), PERSONAL, DEFAULT_POLICY
    )

    assert result.deployable
    assert child(nodes, "count", "inputs", "groups")["from"] == "sort"


@pytest.mark.parametrize(
    ("group", "expected"),
    [
        ({"topic": "delivery", "message_ids": ["M1", "M3"]}, "valid"),
        ({"topic": "billing", "message_ids": ["M2"]}, "valid"),
        ({"topic": "other", "message_ids": ["M2"]}, "invalid"),
        ({"topic": "billing", "message_ids": []}, "invalid"),
        ({"topic": "billing", "message_ids": ["M2"], "count": 1}, "invalid"),
    ],
)
def test_weekly_report_group_schema(
    report_ir: JsonObject, group: JsonObject, expected: str
) -> None:
    schema = child(report_ir, "graph", "nodes", "triage", "config", "output_schema")

    decision = validate_standard_schema(
        {"groups": [group]}, source(schema), SchemaDomain.OUTPUT, binding()
    )

    assert decision.outcome == expected


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"rank"', '"triage"'),
        ("_rank =", "classify ="),
        ('"python"', '"python", "-I"'),
        ('"python"', 'load("python")'),
        ("kora.standalone.feedback_report", "another.module"),
        ("classify.summary", "another.summary"),
        ("classify.summary", "classify.session"),
        ('Input("groups", classify.summary)', 'Input("data", PARAMS)'),
        ('StructuredOutput("report")', 'CommandResult("report")'),
        ("report.json", "../report.json"),
    ],
)
def test_report_source_rejects_substitution(tmp_path: Path, old: str, new: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(EXAMPLE.read_text().replace(old, new))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors
    if old == "classify.summary":
        (finding,) = result.diagnostics.errors
        assert finding.code == "DSL003"
        assert finding.message == (
            "Unknown producer. Use a node variable assigned before this step."
            if new == "another.summary"
            else "Invalid producer output. Use .summary for this input."
        )
        assert new not in finding.model_dump_json()


@pytest.mark.parametrize(
    ("path", "change"),
    [
        (("config",), {"cmd": ["python", "-m", "another.module"]}),
        (
            ("config",),
            {"cmd": ["python", "-m", "kora.standalone.feedback_report", "x"]},
        ),
        (("config",), {"workspace": {"repo": "other"}}),
        (("config",), {"output_file": "../report.json"}),
        (("config",), {"env": {"PATH": "other"}}),
        (("inputs", "groups"), {"output": "session"}),
        (("inputs", "groups"), {"from": "other"}),
        (("inputs", "groups"), {"optional": True}),
        (("inputs", "data"), {"optional": True}),
        (("inputs", "data"), {"path": "messages"}),
        (("outputs", "report"), {"type": "AgentSession"}),
        ((), {"trigger_rule": "all_done"}),
    ],
)
def test_direct_ir_cannot_change_the_report_command(
    report_ir: JsonObject, path: tuple[str, ...], change: JsonObject
) -> None:
    child(report_ir, "graph", "nodes", "rank", *path).update(change)
    document = GraphDocument.model_validate(report_ir)

    findings = installation_findings(document, PERSONAL)

    assert "IR028" in {error.code for error in findings.errors}


@pytest.mark.parametrize("topic", ["billing", "delivery", "returns"])
def test_compile_single_topic_report_model(tmp_path: Path, topic: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        f"""from typing import Literal

from pydantic import BaseModel

from kora.graph import PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node


class Group(BaseModel):
    topic: Literal["{topic}"]
    message_ids: list[str]


class Report(BaseModel):
    groups: list[Group]


@graph(namespace="default", runtime=Runtime.LOCAL)
def weekly_report() -> None:
    classify = node.agent(
        "triage",
        harness=Harness.CODEX,
        prompt="Group messages about {topic}.",
        inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary")],
        output_schema=Report,
    )
    _rank = node.command(
        "rank",
        cmd=["python", "-m", "kora.standalone.feedback_report"],
        inputs=[Input("data", PARAMS), Input("groups", classify.summary)],
        outputs=[StructuredOutput("report")],
        output_file="report.json",
    )
"""
    )

    compiled = compile_graph(path)

    assert isinstance(compiled, CompiledGraph)
    schema = child(
        compiled.document, "graph", "nodes", "triage", "config", "output_schema"
    )
    field = child(schema, "properties", "groups", "items", "properties", "topic")
    assert field == {"type": "string", "const": topic}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "constraint",
    [
        'enum=["billing", "bad latency"],',
        'const="../latency",',
        'const="billing", enum=["billing", "latency!"],',
        'const="billing", enum=["delivery"],',
        "",
    ],
)
async def test_compile_rejects_incompatible_feedback_topics(
    tmp_path: Path, constraint: str
) -> None:
    source = EXAMPLE.read_text()
    (tmp_path / "graph.py").write_text(source)
    path = tmp_path / "invalid.py"
    path.write_text(source.replace('enum=["delivery", "billing"],', constraint))

    result = await compile_json(path)

    assert result.code == 1
    assert result.stdout == b""
    (error,) = findings_from(result).errors
    assert error.code == "IR028"
    assert "feedback_report requires bounded topic identifiers" in error.message
    assert error.hint is not None
    assert "const" in error.hint
    assert "enum" in error.hint
    assert "128" in error.hint
    assert error.path == ("graph", "nodes", "triage", "config", "output_schema")
    assert error.location is not None
    assert error.location.file == "invalid.py"
    assert str(tmp_path).encode() not in result.stderr
    assert b"latency" not in result.stderr


@pytest.mark.parametrize(
    "topic",
    [
        {"type": "string"},
        {"const": "bad latency"},
        {"const": "a" * 129},
        {"type": "integer", "const": "damage"},
        {"const": False},
        {"enum": ["damage", 1]},
        {"enum": ["returns", ""]},
        {"enum": [f"topic{i}" for i in range(129)]},
        {"const": None},
        {"const": "billing", "enum": ["billing", "latency\n"]},
        {"const": "billing", "enum": ["delivery"]},
        {"const": "latency", "enum": ["delivery", "billing"]},
        {"const": "billing", "enum": None},
        {"enum": []},
        {"enum": ["billing", "billing"]},
        {"enum": ["billing", "../latency"]},
        {"enum": ["delivery", None]},
        {"enum": ["delivery", {"other": True}]},
    ],
)
def test_direct_ir_rejects_incompatible_feedback_topics(
    report_ir: JsonObject, topic: JsonObject
) -> None:
    schema = child(report_ir, "graph", "nodes", "triage", "config", "output_schema")
    child(schema, "properties", "groups", "items", "properties")["topic"] = topic
    document = GraphDocument.model_validate(report_ir)

    installed = installation_findings(document, PERSONAL)
    checked = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)

    assert not installed.valid
    assert not checked.deployable
    assert any(
        error.code == "IR028"
        and "feedback_report requires bounded topic identifiers" in error.message
        for error in checked.diagnostics.errors
    )


@pytest.mark.parametrize(
    "constraint",
    [
        {"enum": ["billing", "latency"]},
        {"const": "billing", "enum": ["billing", "latency"]},
        {"const": "latency"},
        {"const": "a" * 128},
        {"enum": [f"topic{i}" for i in range(128)]},
        {"enum": ["billing"]},
        {"enum": ["delivery"]},
        {"const": "billing"},
        {"const": "delivery"},
        {"const": "billing", "enum": ["delivery", "billing"]},
    ],
)
def test_report_allows_bounded_topic_identifiers(
    report_ir: JsonObject, constraint: JsonObject
) -> None:
    schema = child(report_ir, "graph", "nodes", "triage", "config", "output_schema")
    child(schema, "properties", "groups", "items", "properties")["topic"] = {
        "type": "string",
        **constraint,
    }
    document = GraphDocument.model_validate(report_ir)

    checked = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)

    assert checked.deployable


@pytest.mark.parametrize("topic", ["billing", "latency", "bad latency"])
def test_topic_constraint_applies_to_prefix_items(
    report_ir: JsonObject, topic: str
) -> None:
    schema = child(report_ir, "graph", "nodes", "triage", "config", "output_schema")
    groups = child(schema, "properties", "groups")
    groups["prefixItems"] = [
        {
            "type": "object",
            "required": ["topic"],
            "properties": {"topic": {"enum": [topic]}},
        }
    ]
    document = GraphDocument.model_validate(report_ir)

    checked = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)

    assert checked.deployable == (topic != "bad latency")


def test_feedback_bounds_distinct_topics_across_prefix_and_items(
    report_ir: JsonObject,
) -> None:
    schema = child(report_ir, "graph", "nodes", "triage", "config", "output_schema")
    groups = child(schema, "properties", "groups")
    groups["prefixItems"] = [
        {
            "type": "object",
            "required": ["topic"],
            "properties": {"topic": {"enum": [f"topic{i}" for i in range(127)]}},
        }
    ]
    document = GraphDocument.model_validate(report_ir)

    checked = check_deployment_document(document, PERSONAL, DEFAULT_POLICY)

    assert not checked.deployable
    assert "IR028" in {error.code for error in checked.diagnostics.errors}


def test_compile_warehouse_topics_for_personal_and_bound_local_team(
    tmp_path: Path,
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        EXAMPLE.read_text()
        .replace("delivery or billing", "warehouse, damage or returns")
        .replace('["delivery", "billing"]', '["warehouse", "damage", "returns"]')
        .replace("max_items=2", "max_items=3")
    )
    local = DeploymentSelection("codex", UNENFORCED, team_agent=True, local_team=True)
    remote = DeploymentSelection("codex", UNENFORCED, team_agent=True)

    result = compile_graph(path)
    assert isinstance(result, CompiledGraph)
    document = GraphDocument.model_validate(result.document)
    deployments = [
        check_deployment_document(document, profile, DEFAULT_POLICY)
        for profile in (PERSONAL, local, remote)
    ]

    assert [check.deployable for check in deployments] == [True, True, False]
