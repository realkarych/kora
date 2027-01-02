from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import MISSING

from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.diagnostics import Diagnostic, SourceLocation
from kora.ir.document import GraphDocument
from kora.ir.vcs_ref_json import canonical_bytes

BATCH = """from pydantic import BaseModel
from kora.graph import (
    FAIL_ATTEMPT, PARAMS, Copy, Export, Harness, Input, Project, Runtime,
    StructuredOutput, branch, graph, node, select, subgraph,
)
from kora.policy import Retry, TriggerRule

class Note(BaseModel):
    text: str

class Check(BaseModel):
    ok: bool

@subgraph
def review():
    draft = node.agent("draft", harness=Harness.CODEX, prompt="Draft",
        inputs=[Input("data", PARAMS)], output_schema=Note, attempt_invariant=True)
    check = node.agent("check", harness=Harness.CODEX, prompt="Check",
        inputs=[Input("note", draft.summary)], output_schema=Check)
    branch("decide", inputs=[Input("check", check.summary)], when="inputs.check.ok",
        then=accept, otherwise=FAIL_ATTEMPT)
    accept = node.transform("accept", inputs=[Input("x", draft.summary)],
        op=Project([Copy("text", "x.text")]), output_schema=Note)
    return Export("approved", accept.output)

@subgraph
def annotate():
    step = node.agent("note", harness=Harness.CODEX, prompt="Annotate",
        inputs=[Input("item", PARAMS)], retry=Retry(max_attempts=2),
        outputs=[StructuredOutput("annotation")], output_schema=Note)
    return Export("result", step.port)

@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow():
    final = node.agent("finish", harness=Harness.CODEX, prompt="Finish",
        inputs=[Input("draft", checked.port), Input("top", best.output),
            Input("indices", select(notes.output, "indices"))],
        trigger_rule=TriggerRule.ALL_SUCCESS, output_schema=Note)
    checked = node.subgraph("checked", body=review, max_attempts=3)
    fresh = node.state_filter("unseen", items=select(PARAMS, "items"), state_key="seen")
    notes = node.fan_out("notes", items=select(fresh.output, "items"), body=annotate,
        max_items=2, max_parallel=2, skip_failures=True, include_indices=True,
        state_key="seen", commit_on="run_success")
    best = node.rank("best", items=select(notes.output, "items"), limit=1)
"""

WORKSPACE = """from pydantic import BaseModel
from kora.graph import (
    PARAMS, Harness, Input, Runtime, StructuredOutput, VcsRef, graph, node,
)

class Status(BaseModel):
    ok: bool

class Receipt(BaseModel):
    destination: str
    dry_run: bool
    status: str
    intent_digest: str

@graph(namespace="default", runtime=Runtime.LOCAL)
def repair():
    edit = node.agent("edit", harness=Harness.CODEX, prompt="Edit",
        repo="site", rev="HEAD", inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary"), VcsRef("change")], output_schema=Status)
    verify = node.command("verify", profile="tests", workspace=edit.change,
        outputs=[StructuredOutput("checks")])
    release = node.publish("release", inputs=[Input("reports", verify.result)],
        destination="confluence:reports", output_schema=Receipt)
"""


@pytest.mark.parametrize(
    ("source", "node_lines", "canonical_digest", "rendered_digest"),
    [
        (
            BATCH,
            [
                ("finish", 35),
                ("checked", 39),
                ("unseen", None),
                ("notes__batch", None),
                ("notes__item0", 28),
                ("notes__item1", 28),
                ("notes", None),
                ("best", None),
            ],
            "e8bbfcbf193d676c3d0586d98399a2798345f77c8c00dd88727557bbc9d098b9",
            "7c5d395ff39c6f5dcd205ea501aa1d639cc900c2038464d79cd4c130ea22f19f",
        ),
        (
            WORKSPACE,
            [("edit", 17), ("verify", 20), ("release", 22)],
            "405770e506f25c36928b1e63d4f27454863a153ebbcae76265461d505f07f7ff",
            "4552c9117290f62f7fc5c5e67e63ebe3c129f5ddbc0d45d0e05b5b639336ce18",
        ),
    ],
    ids=["mapped-and-retried", "workspace-and-publication"],
)
def test_preserve_canonical_ir_and_source_order(
    tmp_path: Path,
    source: str,
    node_lines: list[tuple[str, int | None]],
    canonical_digest: str,
    rendered_digest: str,
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source)

    result = compile_graph(path)

    assert isinstance(result, CompiledGraph), result
    document = result.document
    graph = GraphDocument.model_validate(document).graph
    assert [
        (name, None if node.source is MISSING else node.source.line)
        for name, node in graph.nodes.items()
    ] == node_lines
    assert sha256(canonical_bytes(document)).hexdigest() == canonical_digest
    assert sha256(result.text.encode()).hexdigest() == rendered_digest


@pytest.mark.parametrize(
    ("source", "code", "line", "message"),
    [
        (
            BATCH.replace("fresh.output", "best.output"),
            "DSL003",
            41,
            "Unknown producer. Use a declared node variable.",
        ),
        (
            BATCH.replace('"unseen"', '"notes__item0"'),
            "DSL016",
            41,
            "Generated fan out names must be distinct.",
        ),
        (
            BATCH.replace('"best"', '"notes__item0"'),
            "DSL003",
            44,
            "Node IDs must be distinct.",
        ),
        (
            BATCH.replace("body=annotate", "body=review"),
            "DSL016",
            41,
            "Use one distinct @subgraph body per fan out.",
        ),
        (
            BATCH.replace("checked.port", "unknown.port").replace(
                "max_items=2", "max_items=65"
            ),
            "DSL016",
            41,
            "Check the bounded list operation.",
        ),
    ],
    ids=[
        "list-reference-must-precede-use",
        "generated-id-already-declared",
        "declared-id-already-generated",
        "body-already-used",
        "expansion-before-deferred-binding",
    ],
)
def test_declaration_errors_in_source_order(
    tmp_path: Path, source: str, code: str, line: int, message: str
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source)

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors == (
        Diagnostic(
            code=code,
            message=message,
            location=SourceLocation(file="<source>", line=line),
        ),
    )


def test_nested_cycle_points_to_the_closing_edge(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(BATCH.replace("check.summary", "accept.output"))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors == (
        Diagnostic(
            code="DSL003",
            message="Remove the cyclic dependency.",
            location=SourceLocation(file="<source>", line=20),
            node="accept",
            path=("graph", "subgraphs", "review", "nodes", "accept", "depends_on"),
            hint="Check the dependency of accept on decide.",
        ),
    )


def test_fan_out_does_not_execute_options(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    path = tmp_path / "graph.py"
    path.write_text(BATCH.replace("max_items=2", f'max_items=open("{marker}", "w")'))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert result.diagnostics.errors == (
        Diagnostic(
            code="DSL016",
            message="Use a literal Python string for this value.",
            location=SourceLocation(file="<source>", line=42),
        ),
    )
    assert not marker.exists()
