import asyncio
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject, JsonValue
from kora.models.errors import ApiErrorEnvelope, ValidationDetails
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from tests.api.deployment_cases import DEFAULT_POLICY, preparer, write_graph
from tests.api.personal_mcp import tool, tools
from tests.api.personal_wave2_support import LOOP
from tests.api.support import api_capture, storage_dir
from tests.api.test_report_scenario import recorded_service
from tests.cli.process import kora
from tests.client.support import running_app
from tests.engine.graph_output_cases import child

__all__ = ["api_capture", "preparer", "storage_dir"]

PERSONAL = DeploymentSelection("codex", UNENFORCED, personal=True)
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
NULLABLE = """from kora.graph import (
    PARAMS, Copy, Input, Project, Runtime, graph, node, select,
)
from pydantic import BaseModel
from typing import Optional


class Column(BaseModel):
    value: Optional[str] = None


class Params(BaseModel):
    column: Column


class Report(BaseModel):
    value: TYPE


@graph(namespace="default", runtime=Runtime.LOCAL, params=Params)
def nullable():
    project = node.transform(
        "project", inputs=[Input("v", select(PARAMS, "column.value"))],
        op=Project([Copy("value", "v")]), output_schema=Report,
    )
"""


@pytest.mark.parametrize(
    ("target", "allowed"),
    [("int", False), ("str", True), ("Optional[str]", True), ("Optional[int]", True)],
)
def test_nullable_projection_checks_overlap_at_both_boundaries(
    tmp_path: Path, target: str, allowed: bool
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(NULLABLE.replace("TYPE", "str"))
    baseline = compile_graph(path)
    assert isinstance(baseline, CompiledGraph)
    raw = baseline.document
    properties = child(
        raw, "graph", "nodes", "project", "outputs", "output", "schema", "properties"
    )
    kind = "integer" if "int" in target else "string"
    properties["value"] = (
        {"anyOf": [{"type": kind}, {"type": "null"}]}
        if target.startswith("Optional")
        else {"type": kind}
    )
    path.write_text(NULLABLE.replace("TYPE", target))

    compiled = compile_graph(path)
    checked = check_deployment_document(
        GraphDocument.model_validate(raw), PERSONAL, DEFAULT_POLICY
    )

    assert checked.deployable is allowed
    if allowed:
        assert isinstance(compiled, CompiledGraph)
    else:
        assert isinstance(compiled, CompileFindings)
        (error,) = compiled.diagnostics.errors
        assert error.code == "IR028"
        assert "Projected field type" in error.message
        assert any(
            item.message == error.message and item.node == "project"
            for item in checked.diagnostics.errors
        )


@pytest.mark.parametrize(("source", "target"), [("float", "int"), ("int", "float")])
def test_nullable_numeric_projection_accepts_shared_integers(
    tmp_path: Path, source: str, target: str
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        NULLABLE.replace("Optional[str]", f"Optional[{source}]").replace("TYPE", target)
    )

    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    checked = check_deployment_document(
        GraphDocument.model_validate(compiled.document), PERSONAL, DEFAULT_POLICY
    )

    assert checked.deployable


@pytest.mark.parametrize("attempts", [1, 2])
def test_fixed_report_retry_points_to_keyword_and_ir_field(
    tmp_path: Path, attempts: int
) -> None:
    example = EXAMPLES / "weekly-report/graph.py"
    baseline = compile_graph(example)
    assert isinstance(baseline, CompiledGraph)
    raw = baseline.document
    policy: JsonObject = {"max_attempts": attempts}
    child(raw, "graph", "nodes", "rank")["retry"] = policy
    path = tmp_path / "graph.py"
    source = (
        example.read_text()
        .replace(
            "from kora.graph import",
            "from kora.policy import Retry\nfrom kora.graph import",
            1,
        )
        .replace("cmd=[", f"retry=Retry(max_attempts={attempts}),\n        cmd=[")
    )
    path.write_text(source)

    compiled = compile_graph(path)
    checked = check_deployment_document(
        GraphDocument.model_validate(raw), PERSONAL, DEFAULT_POLICY
    )

    assert isinstance(compiled, CompileFindings)
    (error,) = compiled.diagnostics.errors
    assert error.code == "DSL011"
    assert error.location is not None
    assert error.location.line == source.split("retry=")[0].count("\n") + 1
    assert "feedback_report" in error.message
    assert "retry" in error.message
    assert error.hint is not None
    assert "op=" in error.hint
    assert not checked.deployable
    (refusal,) = [item for item in checked.diagnostics.errors if item.node == "rank"]
    assert refusal.code == "IR028"
    assert refusal.path == ("graph", "nodes", "rank", "retry")
    assert refusal.message == error.message
    assert refusal.hint == error.hint


@pytest.mark.parametrize("attempts", [2, 3])
def test_invariant_error_leaves_valid_step_and_body_retries_alone(
    tmp_path: Path, attempts: int
) -> None:
    source = LOOP.replace("max_attempts=2", f"max_attempts={attempts}").replace(
        'prompt="draft",', 'prompt="draft", retry=Retry(max_attempts=2),'
    )
    path = tmp_path / "graph.py"
    path.write_text(source)
    baseline = compile_graph(path)
    assert isinstance(baseline, CompiledGraph)
    path.write_text(
        source.replace(
            "output_schema=Check,", "output_schema=Check, attempt_invariant=True,"
        )
    )

    compiled = compile_graph(path)

    assert isinstance(compiled, CompileFindings)
    (error,) = compiled.diagnostics.errors
    assert error.code == "IR028"
    assert "invariant" in error.message


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tool_policy", {"allow": ["private_marker"]}),
        ("tool_policy", {"deny": ["*"]}),
        ("permission_mode", "bypass"),
        ("sandbox", "full_access"),
        ("network_policy", {"egress": ["private_marker"]}),
    ],
)
def test_personal_policy_refusal_names_only_the_field(
    field: str, value: JsonValue
) -> None:
    baseline = compile_graph(EXAMPLES / "feedback/graph.py")
    assert isinstance(baseline, CompiledGraph)
    raw = baseline.document
    child(raw, "graph", "nodes", "triage", "config")[field] = value

    checked = check_deployment_document(
        GraphDocument.model_validate(raw), PERSONAL, DEFAULT_POLICY
    )

    assert not checked.deployable
    findings = [item for item in checked.diagnostics.errors if item.code == "IR028"]
    if field == "network_policy":
        assert len(findings) == 2
        assert any(
            item.message == "The runtime does not enforce network policy."
            and item.path == ("graph", "nodes", "triage", "config", field)
            for item in findings
        )
    else:
        assert len(findings) == 1
    (error,) = [
        item for item in findings if "Personal agents do not support" in item.message
    ]
    assert error.node == "triage"
    assert error.path == ("graph", "nodes", "triage", "config", field)
    assert field in error.message
    assert "private_marker" not in repr(checked)


@pytest.mark.asyncio
async def test_cli_and_mcp_preserve_personal_deployment_diagnostics(
    storage_dir: Path,
    tmp_path: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    database = Database(settings, observe_sqlite_serving=True)
    turns: list[str] = []
    service = recorded_service(
        storage_dir, database, clock, api_capture, [], turns, asyncio.Queue()
    )
    report = compile_graph(EXAMPLES / "weekly-report/graph.py")
    agent = compile_graph(EXAMPLES / "feedback/graph.py")
    assert isinstance(report, CompiledGraph)
    assert isinstance(agent, CompiledGraph)
    report_ir = report.document
    agent_ir = agent.document
    child(report_ir, "graph", "nodes", "rank")["retry"] = {"max_attempts": 2}
    marker = "private_policy_marker"
    child(agent_ir, "graph", "nodes", "triage", "config")["tool_policy"] = {
        "deny": [marker]
    }
    cases = (
        (write_graph(tmp_path, "report.json", report_ir), ("rank", "retry")),
        (
            write_graph(tmp_path, "agent.json", agent_ir),
            ("triage", "config", "tool_policy"),
        ),
    )

    try:
        async with (
            running_app(service.application(preparer)) as origin,
            tools(origin, issued, "authoring", marker) as author,
        ):
            await service.recover()
            environment = {"KORA_URL": origin, "KORA_TOKEN": issued.cli_credential}
            for path, suffix in cases:
                cli = await kora(["deploy", str(path), "--json"], environment)
                reply = await tool(
                    author, "kora_deploy", {"path": str(path)}, error="API003"
                )

                error = ApiErrorEnvelope.model_validate_json(cli.stdout).error
                findings = ValidationDetails.model_validate(
                    child(reply, "error", "details")
                )
                assert cli.code == 1
                assert error.code == "API003"
                assert error.details == findings
                assert any(
                    item.path == ("graph", "nodes", *suffix) and item.code == "IR028"
                    for item in findings.errors
                )
                assert marker.encode() not in cli.stdout + cli.stderr
    finally:
        await database.close_sqlite_serving()
    api_capture.finish()
    assert marker.encode() not in api_capture.reader.data
    assert not turns
