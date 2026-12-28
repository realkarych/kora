import json
from dataclasses import replace
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.diagnostics import Diagnostic, SourceLocation
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.errors import ApiErrorEnvelope, ValidationDetails
from tests.api.deployment_cases import DEFAULT_POLICY, deployment_token, preparer
from tests.api.personal_wave2_support import LOOP
from tests.api.support import api_capture, application, deployment_services
from tests.cli.process import kora
from tests.client.support import (
    CREDENTIAL,
    Reader,
    Writer,
    peer,
    read_request,
    reply,
    running_app,
)
from tests.engine.graph_output_cases import child
from tests.mcp.session import start

__all__ = ["api_capture", "preparer"]

TRIAGE = """from kora.graph import (
    PARAMS, Coalesce, Constant, Copy, Harness, Input, Project, Runtime,
    graph, node, select,
)
from pydantic import BaseModel

class Request(BaseModel):
    title: str

class Decision(BaseModel):
    queue: str
    urgent: bool

@graph(namespace="example", runtime=Runtime.LOCAL, params=Request)
def triage():
    first = node.agent(
        "classify", harness=Harness.CODEX, prompt="private-marker",
        inputs=[Input("title", select(PARAMS, "title"))],
        output_schema=Decision,
    )
    second = node.transform(
        "route",
        inputs=[Input("decision", first.summary)],
        op=Project([
            Copy("queue", "decision.queue"),
            Copy("urgent", "decision.urgent"),
        ]),
        output_schema=Decision,
    )
"""

AUDIT = """from kora.graph import (
    PARAMS, Coalesce, Constant, Copy, Input, Project, Runtime,
    branch, graph, node, optional,
)
from kora.policy import TriggerRule
from pydantic import BaseModel

class Decision(BaseModel):
    action: str

@graph(namespace="example", runtime=Runtime.LOCAL)
def router():
    seed = node.transform("seed", inputs=[Input("data", PARAMS)],
        op=Project([Copy("action", "data.action")]), output_schema=Decision)
    link = node.transform("link", inputs=[Input("x", seed.output)],
        op=Project([Constant("action", "link")]), output_schema=Decision)
    review = node.transform("review", inputs=[Input("x", seed.output)],
        op=Project([Constant("action", "review")]), output_schema=Decision)
    branch("choose", inputs=[Input("s", seed.output)], when="inputs.s.action == 'link'",
        then=link, otherwise=review)
    audit = node.transform("audit",
        inputs=[Input("a", optional(link.output)), Input("b", optional(review.output))],
        op=Project([Coalesce("action", ["a.action", "b.action"])]),
        output_schema=Decision,
    )
"""


def line_of(source: str, fragment: str) -> int:
    return source.count("\n", 0, source.index(fragment)) + 1


def deployed_errors(document: JsonObject) -> tuple[Diagnostic, ...]:
    checked = check_deployment_document(
        GraphDocument.model_validate(document),
        DeploymentSelection("codex", UNENFORCED, personal=True),
        DEFAULT_POLICY,
    )
    return checked.diagnostics.errors


@pytest.mark.parametrize(
    ("field", "value", "projection", "code"),
    [
        (
            "queue",
            "decision.private_marker",
            'Copy("queue", "decision.private_marker")',
            "IR028",
        ),
        ("urgent", "decision.queue", 'Copy("urgent", "decision.queue")', "IR028"),
        (
            "urgent",
            {"literal": "private-marker"},
            'Constant("urgent", "private-marker")',
            "IR028",
        ),
        (
            "queue",
            "unknown_port.private_marker",
            'Copy("queue", "unknown_port.private_marker")',
            "DSL003",
        ),
        (
            "urgent",
            "decision..private_marker",
            'Copy("urgent", "decision..private_marker")',
            "DSL003",
        ),
        (
            "urgent",
            {"coalesce": ["decision.urgent", "decision.queue"]},
            'Coalesce("urgent", ["decision.urgent", "decision.queue"])',
            "DSL003",
        ),
    ],
)
def test_project_refusal_locates_only_the_declared_field(
    tmp_path: Path, field: str, value: JsonObject | str, projection: str, code: str
) -> None:
    source = tmp_path / "triage.py"
    source.write_text(TRIAGE)
    valid = compile_graph(source)
    assert isinstance(valid, CompiledGraph)
    document = valid.document
    config = child(document, "graph", "nodes", "route", "config")
    spec: JsonObject = {"queue": "decision.queue", "urgent": "decision.urgent"}
    spec[field] = value
    config["cmd"] = [
        "kora-builtin",
        "project",
        canonical_bytes({"ports": ["decision"], "spec": spec}).decode(),
    ]
    invalid = TRIAGE.replace(f'Copy("{field}", "decision.{field}")', projection)
    source.write_text(invalid)

    result = compile_graph(source)
    deployed = deployed_errors(document)

    assert isinstance(result, CompileFindings)
    (finding,) = result.local_diagnostics(source).errors
    assert finding.code == code
    assert finding.node == "route"
    assert finding.location == SourceLocation(
        file="triage.py", line=line_of(invalid, projection)
    )
    assert finding.path == ("graph", "nodes", "route", "config", "cmd", 2)
    assert finding.hint
    assert f"Project field {field}" in finding.hint
    (issue,) = (item for item in deployed if item.node == "route")
    assert issue.code == "IR028"
    assert (issue.path, issue.hint, issue.message) == (
        finding.path,
        finding.hint,
        finding.message,
    )
    assert issue.location == SourceLocation(
        file="<source>", line=line_of(TRIAGE, "second =")
    )
    for error in (finding, *deployed):
        assert "private" not in error.model_dump_json()
        assert "decision.queue" not in error.model_dump_json()


@pytest.mark.parametrize(
    ("ports", "extra_fields", "message"),
    [
        (["decision", "decision"], 0, "Declare distinct input ports."),
        (["decision"], 128, "Declare 1 to 128 project fields."),
    ],
)
def test_project_limits_take_precedence_over_invalid_fields(
    tmp_path: Path, ports: list[str], extra_fields: int, message: str
) -> None:
    source = tmp_path / "triage.py"
    source.write_text(TRIAGE)
    valid = compile_graph(source)
    assert isinstance(valid, CompiledGraph)
    document = valid.document
    spec: JsonObject = {"urgent": "decision..private_marker"}
    spec.update({f"field{i}": "decision.queue" for i in range(extra_fields)})
    child(document, "graph", "nodes", "route", "config")["cmd"] = [
        "kora-builtin",
        "project",
        canonical_bytes({"ports": list(ports), "spec": spec}).decode(),
    ]

    errors = deployed_errors(document)

    (issue,) = (item for item in errors if item.node == "route")
    assert issue.code == "IR028"
    assert issue.message == message
    assert issue.path == ("graph", "nodes", "route")
    assert "Project field urgent" not in issue.model_dump_json()
    assert "private_marker" not in issue.model_dump_json()


@pytest.mark.parametrize("key", ["unknown_marker", "private-marker", "x" * 257])
def test_project_does_not_echo_unknown_keys(tmp_path: Path, key: str) -> None:
    source = tmp_path / "triage.py"
    invalid = TRIAGE.replace('Copy("urgent",', f"Copy({key!r},")
    source.write_text(invalid)

    result = compile_graph(source)

    assert isinstance(result, CompileFindings)
    (finding,) = result.diagnostics.errors
    assert finding.location
    assert finding.location.line == line_of(invalid, repr(key))
    assert finding.node == "route"
    assert "marker" not in finding.model_dump_json()
    assert key not in finding.model_dump_json()


def test_escaped_key_is_still_refused_before_node_resolution(tmp_path: Path) -> None:
    source = tmp_path / "triage.py"
    invalid = TRIAGE.replace('Copy("urgent",', r'Copy("private\nmarker",')
    source.write_text(invalid)

    result = compile_graph(source)

    assert isinstance(result, CompileFindings)
    (finding,) = result.diagnostics.errors
    assert finding.code == "DSL016"
    assert finding.node is None
    assert finding.location
    assert finding.location.line == line_of(invalid, r"private\nmarker")
    assert "marker" not in finding.model_dump_json()


def test_personal_control_edge_and_cycle_identify_the_dependency(
    tmp_path: Path,
) -> None:
    edge = tmp_path / "edge.py"
    edge.write_text(TRIAGE + "    second >> first\n")
    cycle = tmp_path / "cycle.py"
    cycle.write_text(TRIAGE.replace('select(PARAMS, "title")', "second.output"))

    order = compile_graph(edge)
    loop = compile_graph(cycle)

    assert isinstance(order, CompileFindings)
    (extra,) = order.diagnostics.errors
    assert extra.code == "DSL016"
    assert extra.location
    assert extra.location.line == len(TRIAGE.splitlines()) + 1
    assert ">>" in extra.message
    assert extra.hint
    assert "input" in extra.hint
    assert isinstance(loop, CompileFindings)
    (binding,) = loop.diagnostics.errors
    assert binding.code == "DSL003"
    assert binding.node == "route"
    assert binding.path == ("graph", "nodes", "route", "inputs", "decision", "from")
    assert binding.location
    assert binding.location.line == line_of(TRIAGE, "first.summary")
    assert binding.hint
    assert "classify" in binding.hint


def test_missing_join_rule_names_both_supported_repairs(tmp_path: Path) -> None:
    source = tmp_path / "router.py"
    source.write_text(AUDIT)
    rules = ("TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS", "TriggerRule.ONE_SUCCESS")
    fixed: list[Path] = []
    for rule in rules:
        path = tmp_path / f"{rule}.py"
        path.write_text(AUDIT.replace('"audit",', f'"audit", trigger_rule={rule},'))
        fixed.append(path)

    result = compile_graph(source)
    repairs = [compile_graph(path) for path in fixed]

    assert isinstance(result, CompileFindings)
    (issue,) = result.diagnostics.errors
    assert issue.node == "audit"
    assert issue.code == "IR028"
    assert issue.path == ("graph", "nodes", "audit", "trigger_rule")
    assert issue.location
    assert issue.location.line == line_of(AUDIT, "audit =")
    assert issue.hint
    assert "trigger_rule" in issue.hint
    for rule, repaired in zip(rules, repairs, strict=True):
        assert rule in issue.hint
        assert isinstance(repaired, CompiledGraph)
        assert not deployed_errors(repaired.document)


@pytest.mark.asyncio
async def test_run_harness_refusal_reports_the_python_node_and_repair(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> None:
    token = await deployment_token(database)
    services = deployment_services(database, preparer, "pi")
    personal = replace(services, selection=replace(services.selection, personal=True))
    app = application(database, api_capture, personal)
    source = tmp_path / "private-name.py"
    source.write_text(TRIAGE)
    args = [
        "run",
        str(source),
        "--param",
        'title="private-value"',
        "--idempotency-key",
        "harness-refusal",
    ]

    async with running_app(app) as origin:
        env = {"KORA_URL": origin, "KORA_TOKEN": token}
        plain = await kora(args, env)
        machine = await kora([*args, "--json"], env)

    assert (plain.code, plain.stdout, machine.code, machine.stderr) == (1, b"", 1, b"")
    details = ApiErrorEnvelope.model_validate_json(machine.stdout).error.details
    assert isinstance(details, ValidationDetails)
    (finding,) = (item for item in details.errors if item.code == "IR018")
    assert finding.node == "classify"
    assert finding.location is not None
    assert finding.location == SourceLocation(
        file="<source>", line=line_of(TRIAGE, "first =")
    )
    assert finding.hint
    assert b"IR018" in plain.stderr
    assert b"graph.nodes.classify.config.harness" in plain.stderr
    assert f"line {finding.location.line}".encode() in plain.stderr
    assert finding.hint.encode() in plain.stderr
    assert b"private" not in plain.stderr + machine.stdout


@pytest.mark.asyncio
async def test_cli_and_mcp_use_the_submitted_yaml_lines_for_validation(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> None:
    token = await deployment_token(database)
    services = deployment_services(database, preparer, "codex")
    personal = replace(services, selection=replace(services.selection, personal=True))
    app = application(database, api_capture, personal)
    source = tmp_path / "triage.py"
    source.write_text(TRIAGE)
    valid = compile_graph(source)
    assert isinstance(valid, CompiledGraph)
    document = valid.document
    route = child(document, "graph", "nodes", "route")
    route["source"] = {"file": "private-dir/original.py", "line": 9001}
    selection = tmp_path / "private-selection.yaml"
    document_text = json.dumps(document, indent=2)
    invalid_selection = document_text.replace(
        '"path": "title"', '"path": "private_field"'
    )
    selection.write_text(invalid_selection)
    cycle = tmp_path / "private-cycle.yaml"
    circular = "---\n" + document_text.replace(
        '"from": "$params"', '"from": "route"'
    ).replace('"path": "title"', '"output": "output"')
    cycle.write_text(circular)
    child(route, "inputs", "decision")["from"] = "private_producer"
    producer = tmp_path / "private-producer.yml"
    binding = "---\n" + json.dumps(document, indent=2)
    producer.write_text(binding)
    child(route, "inputs", "decision")["from"] = "classify"
    projection = tmp_path / "private-projection.yaml"
    mapping = "---\n" + json.dumps(document, indent=2).replace(
        "decision.urgent", "decision.private_field"
    )
    projection.write_text(mapping)
    source.write_text(TRIAGE.replace("decision.urgent", "decision.private_field"))
    cases = [
        (
            producer,
            "IR002",
            "route",
            ("inputs", "decision", "from"),
            line_of(binding, "private_producer"),
        ),
        (
            projection,
            "IR028",
            "route",
            ("config", "cmd", 2),
            line_of(mapping, "decision.private_field"),
        ),
        (
            selection,
            "IR028",
            "classify",
            ("inputs", "title", "path"),
            line_of(invalid_selection, "private_field"),
        ),
        (
            cycle,
            "IR028",
            "classify",
            ("inputs", "title", "from"),
            line_of(circular, '"from": "route"'),
        ),
    ]

    async with running_app(app) as origin:
        env = {"KORA_URL": origin, "KORA_TOKEN": token}
        session = await start({"KORA_URL": origin, "KORA_MCP_TOKEN": token})
        try:
            plain = [await kora(["deploy", str(path)], env) for path, *_ in cases]
            machine = [
                await kora(["deploy", str(path), "--json"], env) for path, *_ in cases
            ]
            mcp = [await session.call(path) for path, *_ in cases]
            cli_compile = await kora(["compile", str(source), "--format", "json"], env)
            mcp_compile = await session.compile(source)
        finally:
            code, stderr = await session.close()

    assert code == 0
    assert (cli_compile.code, cli_compile.stdout) == (1, b"")
    assert mcp_compile["isError"] is True
    assert mcp_compile["structuredContent"] == json.loads(cli_compile.stderr)
    assert "private_field" not in str(mcp_compile)
    for (path, expected, node, suffix, line), human, cli, response in zip(
        cases, plain, machine, mcp, strict=True
    ):
        assert (human.code, human.stdout, cli.code, cli.stderr) == (1, b"", 1, b"")
        assert response["isError"] is True
        actual = ApiErrorEnvelope.model_validate_json(cli.stdout).error
        other = ApiErrorEnvelope.model_validate(response["structuredContent"]).error
        assert actual.code == other.code == "API003"
        assert isinstance(actual.details, ValidationDetails)
        assert actual.details == other.details
        (finding,) = (
            item
            for item in actual.details.errors
            if item.code == expected and item.node == node
        )
        assert finding.path == ("graph", "nodes", node, *suffix)
        assert finding.location == SourceLocation(file="<yaml>", line=line)
        assert f"YAML line {line}".encode() in human.stderr
        assert f"graph.nodes.{node}".encode() in human.stderr
        assert b"9001" not in human.stderr
        if expected == "IR002":
            assert b"inputs.decision.from" in human.stderr
            (binding_issue,) = (
                item
                for item in actual.details.errors
                if item.code == "IR028" and item.node == node
            )
            assert binding_issue.path == finding.path
            assert binding_issue.location == finding.location
        elif path == projection:
            assert b"Project field urgent" in human.stderr
        elif path == selection:
            assert b"inputs.title.path" in human.stderr
        else:
            assert b"inputs.title.from" in human.stderr
            assert b"graph.nodes.route" in human.stderr
            assert human.stderr.count(b"IR001") == 2
        assert b"use an installation" not in human.stderr
        assert (
            b"private" not in human.stderr + cli.stdout + json.dumps(response).encode()
        )
    assert b"private-dir" not in stderr


def test_nested_projection_points_to_body_without_using_wrapper_source(
    tmp_path: Path,
) -> None:
    source = tmp_path / "loop.py"
    source.write_text(LOOP)
    valid = compile_graph(source)
    assert isinstance(valid, CompiledGraph)
    document = valid.document
    prefix = ("graph", "subgraphs", "refine_body", "nodes", "accept")
    step = child(document, *prefix)
    step["source"] = {"file": "/private/source.py", "line": 42}
    child(step, "config")["cmd"] = [
        "kora-builtin",
        "project",
        '{"ports":["note"],"spec":{"text":"note.private_marker"}}',
    ]
    source.write_text(LOOP.replace("note.text", "note.private_marker"))

    result = compile_graph(source)
    errors = deployed_errors(document)

    assert isinstance(result, CompileFindings)
    (finding,) = result.diagnostics.errors
    (issue,) = (item for item in errors if item.node == "accept")
    assert finding.path == issue.path == (*prefix, "config", "cmd", 2)
    assert finding.location == SourceLocation(
        file="<source>", line=line_of(LOOP, "note.text")
    )
    assert issue.location is None
    assert "private" not in issue.model_dump_json()


@pytest.mark.asyncio
async def test_stage_uses_local_yaml_marks_and_refuses_untrusted_context(
    tmp_path: Path,
) -> None:
    path = tmp_path / "private.yaml"
    text = """graph:
  namespace: example
  id: triage
  nodes:
    classify:
      config:
        harness: codex
"""
    path.write_text(text)
    finding = {
        "code": "IR018",
        "message": "Unavailable harness.",
        "path": ["graph", "nodes", "classify", "config", "harness"],
        "location": {"file": "private-location", "line": 54321},
        "node": "classify",
        "hint": "private-hint",
    }
    errors = [
        finding,
        {**finding, "node": "private_node", "path": ["graph", "nodes", "private_node"]},
        {
            **finding,
            "path": ["graph", "nodes", "classify", "inputs", "private_binding", "from"],
        },
        {**finding, "path": ["graph", "nodes", "classify", "private_path"]},
    ]
    refusal = {
        "error": {
            "code": "API003",
            "message": "Request validation failed.",
            "location": None,
            "retryable": False,
            "request_id": "req_test",
            "details": {
                "errors": errors,
                "warnings": [],
                "errors_omitted": 0,
                "warnings_omitted": 0,
            },
        }
    }

    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        path.write_text("\n\n\n" + text)
        reply(
            writer, json.dumps(refusal).encode(), b"HTTP/1.1 422 Unprocessable Entity"
        )

    args = ["stage-candidate", str(path), "--expected-revision", "1"]
    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
        plain = await kora(args, env)
        errors.append(
            {**finding, "location": {"file": "private-location", "line": True}}
        )
        malformed = await kora([*args, "--json"], env)

    assert (plain.code, plain.stdout) == (1, b"")
    assert b"graph.nodes.classify.config.harness (YAML line 7)" in plain.stderr
    assert b"54321" not in plain.stderr
    assert b"private" not in plain.stderr + malformed.stdout + malformed.stderr
    assert (malformed.code, malformed.stderr) == (1, b"")
    assert json.loads(malformed.stdout)["error"]["code"] == "CLT003"
