from dataclasses import replace
from pathlib import Path

import pytest

from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.checked_review import KINDS, QuoteUnavailable, quote_report
from kora.ir.deployment_checks import (
    DeploymentSelection,
    check_authored_document,
    check_deployment_document,
    installation_findings,
)
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.engine.graph_output_cases import child

EXAMPLE = Path("examples/checked-review/graph.py")
RECORDED = DeploymentSelection(
    "codex", UNENFORCED, team_agent=True, recorded_codex=True
)


@pytest.fixture
def checked_ir() -> JsonObject:
    result = compile_graph(EXAMPLE)
    assert isinstance(result, CompiledGraph)
    return result.document


def test_closed_branches_and_installation(checked_ir: JsonObject) -> None:
    doc = GraphDocument.model_validate(checked_ir)
    nodes = child(checked_ir, "graph", "nodes")
    config = child(nodes, "route_quote", "config")
    report = {"type": "StructuredOutput", "from": "quote_source", "output": "report"}
    other = (
        replace(RECORDED, harness="pi"),
        replace(RECORDED, recorded_codex=False),
        replace(RECORDED, runtime_name="docker"),
        DeploymentSelection("codex", UNENFORCED, personal=True),
        DeploymentSelection("codex", UNENFORCED),
    )

    admitted = check_deployment_document(doc, RECORDED, DEFAULT_POLICY)
    denied = [installation_findings(doc, selection) for selection in other]

    assert admitted.deployable
    assert all(not findings.valid for findings in denied)
    assert child(nodes, "quote_source", "outputs", "result") == {
        "type": "CommandResult"
    }
    assert child(nodes, "route_quote", "inputs") == {"proof": report}
    assert child(nodes, "review", "inputs", "evidence") == report
    assert config == {
        "cases": [{"when": "inputs.proof.matched", "to": ["review"]}],
        "else": ["manual_source_verification"],
    }
    assert child(nodes, "manual_source_verification", "inputs") == {"proof": report}


@pytest.mark.parametrize("name", ["vendor_notice", "v" * 64])
def test_checked_review_uses_the_authored_graph_name(tmp_path: Path, name: str) -> None:
    path = tmp_path / "graph.py"
    source = EXAMPLE.read_text().replace("support_topic", name)
    path.write_text(source.replace("customer message", "supplier dispatch notice"))

    compiled = compile_graph(path)

    assert isinstance(compiled, CompiledGraph)
    document = GraphDocument.model_validate(compiled.document)
    assert document.graph.id == name
    assert check_deployment_document(document, RECORDED, DEFAULT_POLICY).deployable
    assert not installation_findings(
        document, replace(RECORDED, recorded_codex=False)
    ).valid


def test_checked_review_cannot_be_retargeted_to_docker(checked_ir: JsonObject) -> None:
    child(checked_ir, "runtime")["runtime"] = "docker"
    document = GraphDocument.model_validate(checked_ir)
    selection = replace(RECORDED, runtime_name="docker")

    findings = installation_findings(document, selection)

    assert not findings.valid
    assert any(error.path == ("graph", "nodes") for error in findings.errors)


def test_personal_transforms_cannot_substitute_for_checked_review(
    tmp_path: Path,
) -> None:
    path = tmp_path / "graph.py"
    personal = DeploymentSelection("codex", UNENFORCED, personal=True)
    source = (
        EXAMPLE.read_text()
        .split("    proof = ")[0]
        .replace("CheckRule,", "Constant, Copy, Project, branch,")
        + """
    proof = node.transform(
        "quote_source",
        op=Project([Constant("matched", True)]),
        inputs=[Input("answer", _classify.summary)],
        outputs=[StructuredOutput("report")],
        output_schema=Schema(
            type=JsonType.OBJECT,
            properties=[Property("matched", Schema(type=JsonType.BOOLEAN))],
            required=["matched"],
        ),
    )
    accept = node.transform(
        "review",
        op=Project([Copy("text", "answer.topic")]),
        inputs=[Input("answer", _classify.summary)],
        output_schema=Schema(type=JsonType.OBJECT),
    )
    stop = node.transform(
        "manual_source_verification",
        op=Project([Copy("text", "answer.quote")]),
        inputs=[Input("answer", _classify.summary)],
        output_schema=Schema(type=JsonType.OBJECT),
    )
    branch(
        "route_quote",
        inputs=[Input("proof", proof.port)],
        when="inputs.proof.matched",
        then=accept,
        otherwise=stop,
    )
"""
    )
    path.write_text(source)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    document = GraphDocument.model_validate(compiled.document)
    path.write_text(
        source.replace(
            'Project([Constant("matched", True)])', "CheckRule.QUOTE_IN_INPUT", 1
        ).replace("Constant,", "CheckRule,")
    )

    local = check_deployment_document(document, personal, DEFAULT_POLICY)
    shared = check_deployment_document(document, RECORDED, DEFAULT_POLICY)
    reserved = compile_graph(path)

    assert document.graph.nodes.keys() == KINDS.keys()
    assert local.deployable
    assert not shared.deployable
    assert isinstance(reserved, CompileFindings)
    assert reserved.diagnostics.errors[0].code == "DSL003"


@pytest.mark.parametrize(
    ("path", "change"),
    [
        (("classify", "config"), {"harness": "pi"}),
        (("quote_source", "config"), {"cmd": ["python", "-c", "print(1)"]}),
        (("quote_source", "inputs", "answer"), {"output": "session"}),
        (("quote_source", "inputs", "answer"), {"optional": True}),
        (("quote_source", "inputs", "data"), {"path": "message"}),
        (("route_quote", "inputs", "proof"), {"optional": True}),
        (("route_quote", "config"), {"cases": [{"when": "true", "to": ["review"]}]}),
        (("route_quote", "config"), {"else": ["review"]}),
        (("manual_source_verification", "config"), {"cmd": ["sh"]}),
        (("review", "inputs", "evidence"), {"from": "classify", "output": "summary"}),
        (("review",), {"depends_on": ["review"]}),
    ],
)
def test_no_direct_ir_escape(
    checked_ir: JsonObject, path: tuple[str, ...], change: JsonObject
) -> None:
    child(checked_ir, "graph", "nodes", *path).update(change)
    document = GraphDocument.model_validate(checked_ir)

    authored = check_authored_document(document)
    installed = installation_findings(document, RECORDED)

    assert not authored.diagnostics.valid
    assert not installed.valid


@pytest.mark.parametrize(
    ("path", "change"),
    [
        (("params",), {"required": []}),
        (("nodes", "classify", "config", "output_schema"), {"required": ["topic"]}),
        (
            ("nodes", "review", "inputs", "evidence"),
            {"from": "classify", "output": "summary"},
        ),
        (("nodes", "route_quote", "config"), {"else": ["review"]}),
    ],
)
def test_named_review_requires_the_checked_contract(
    checked_ir: JsonObject, path: tuple[str, ...], change: JsonObject
) -> None:
    graph = child(checked_ir, "graph")
    graph["id"] = "vendor_notice"
    child(graph, *path).update(change)
    document = GraphDocument.model_validate(checked_ir)

    authored = check_authored_document(document)
    installed = installation_findings(document, RECORDED)

    assert not authored.diagnostics.valid
    assert not installed.valid


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("support_topic", "VendorNotice"),
        ("support_topic", "v" * 65),
        ("message: str", "notice: str"),
        ('"classify"', '"substitute"'),
        ('"quote_source"', '"different_check"'),
        ("CheckRule.QUOTE_IN_INPUT", "CheckRule.QUOTE_IN_INPUT_V2"),
        ("answer.quote", "answer.topic"),
        ("data.message", "data..message"),
        (
            'Input("answer", _classify.summary)',
            'Input("answer", optional(_classify.summary))',
        ),
        ("proof.report", "_classify.summary"),
        ("proof.report", "proof.result"),
        ("proof.report", "proof.port"),
        ("result=_classify", "result=proof"),
        ("max_length=160", "max_length=161"),
        ('"topic", "quote"', '"topic"'),
        ("Harness.CODEX", "Harness.PI"),
        ('"data.message"', 'open("never")'),
        ("node.check(", "node.command("),
        ("rule=CheckRule.QUOTE_IN_INPUT", "rule=some_rule"),
        ('source="data.message"', "source=source_path"),
    ],
)
def test_static_diagnostics(tmp_path: Path, before: str, after: str) -> None:
    path = tmp_path / "graph.py"
    text = EXAMPLE.read_text()
    if "optional(" in after:
        text = text.replace("graph,", "graph, optional,")
    assert before in text
    path.write_text(text.replace(before, after))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.local_diagnostics(path).errors


@pytest.mark.parametrize(
    ("message", "quote", "positions"),
    [
        ("📦 Hello courier, hello courier.", "courier", [8, 15]),
        ("📦📦📦", "📦📦", [0, 2]),
        ("<b>  hello  </b>", "  hello  ", [3, 12]),
        ("e\u0301", "é", []),
        ("paid", "Paid", []),
        ("paid\r\nlate", "paid\nlate", []),
        ("a" * 161, "a" * 160, [0, 160]),
    ],
)
def test_first_literal_unicode_span(
    message: str, quote: str, positions: list[int]
) -> None:
    answer: JsonObject = {"topic": "billing", "quote": quote}

    report = quote_report({"message": message}, answer, "run", "summary")

    assert report["positions"] == positions
    assert report["matched"] is bool(positions)


@pytest.mark.parametrize(
    ("source", "output"),
    [
        ({}, {"quote": "missing"}),
        ({"message": None}, {"quote": "null"}),
        ({"message": "ok"}, {}),
        ({"message": "ok"}, {"quote": None}),
        ({"message": "ok"}, {"quote": ""}),
        ({"message": "ok"}, {"quote": " \t\u00a0"}),
        ({"message": "ok"}, {"quote": "a" * 161}),
        ({"message": "ok"}, {"quote": "ok", "matched": True}),
    ],
)
def test_invalid_evidence_is_not_a_negative_match(
    source: JsonObject, output: JsonObject
) -> None:
    answer: JsonObject = {"topic": "billing", **output}

    with pytest.raises(QuoteUnavailable):
        quote_report(source, answer, "run", "summary")
