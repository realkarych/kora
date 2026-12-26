from pathlib import Path

import pytest

from kora.dsl import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from kora.ir.personal_dag import builtin_config
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.api.personal_dag_support import (
    HEADER,
)
from tests.engine.graph_output_cases import child


def test_dag_rejects_invalid_references_and_control_edges(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    first = (
        '    a = node.agent("a", harness="codex", prompt="first", '
        'inputs={"x":"$params"}, output_schema=Note)\n'
    )
    second = (
        '    b = node.agent("b", harness="codex", prompt="second", '
        'inputs={"x":a.summary}, output_schema=Note)\n'
    )
    command = (
        '    b = node.transform("b", op="merge", inputs={"x":a.summary}, '
        'spec={"mode":"union"}, output_schema=Ids)\n'
    )
    cases = [
        (second.replace("a.summary", "absent.summary"), "DSL003", "Unknown producer"),
        (second.replace("a.summary", "a.session"), "DSL003", "Unknown output"),
        (
            second.replace("a.summary", 'select(a.summary, "bad.key")'),
            "DSL003",
            "Unknown field",
        ),
        (
            second.replace("a.summary", 'select(a.summary, "text.child")'),
            "DSL003",
            "Expected an object",
        ),
        (
            second.replace("a.summary", 'select(a.summary, "a..b")'),
            "DSL003",
            "dotted object",
        ),
        (
            second.replace("a.summary", 'optional("$params")'),
            "DSL003",
            "cannot be optional",
        ),
        (
            second.replace("a.summary", "optional(a.summary)"),
            "IR028",
            "branch alternatives",
        ),
        (second.replace("b = ", "a = "), "DSL016", "distinct local name"),
        (second.replace('"b"', '"a"'), "DSL003", "distinct"),
        (
            second.replace("output_schema=", 'trigger_rule="all_done", output_schema='),
            "DSL016",
            "all_success",
        ),
        (command, "IR028", "Expected array"),
        (command.replace('"merge"', '"shell"'), "DSL003", "project, merge or compare"),
        (command.replace('"mode":', '"cmd":"echo", "mode":'), "DSL003", "Unsupported"),
    ]

    for body, code, expected in cases:
        path.write_text(HEADER + first + body)

        result = compile_graph(path)

        assert isinstance(result, CompileFindings), body
        finding = result.diagnostics.errors[0]
        assert finding.code == code, finding
        assert expected in finding.message
        assert finding.location is not None
        assert finding.location.line == len(HEADER.splitlines()) + 2

    cycle = first.replace('"$params"', "b.summary") + second
    oversized = "".join(f'    n{i} = branch("n{i}")\n' for i in range(33))
    for source, expected, line in (
        (HEADER + cycle, "cyclic dependency", len(HEADER.splitlines()) + 2),
        (HEADER + oversized, "at most 32", len(HEADER.splitlines()) + 33),
        ("import os\n" + HEADER + first, "supported unaliased", 1),
    ):
        path.write_text(source)

        result = compile_graph(path)

        assert isinstance(result, CompileFindings)
        finding = result.diagnostics.errors[0]
        assert expected in finding.message
        assert finding.location is not None
        assert finding.location.line == line


@pytest.mark.parametrize(
    ("branch_first", "node", "suffix", "line"),
    [
        (True, "draft", ("depends_on",), 1),
        (False, "gate", ("inputs", "note", "from"), 3),
    ],
)
def test_cycle_reports_the_edge_that_closes_the_branch_loop(
    tmp_path: Path, branch_first: bool, node: str, suffix: tuple[str, ...], line: int
) -> None:
    path = tmp_path / "graph.py"
    branch = (
        '    branch("gate", inputs={"note": draft.summary}, '
        'when="size(inputs.note.text) > 0", then=draft, otherwise=review)\n'
    )
    targets = (
        '    draft = node.agent("draft", harness="codex", prompt="draft", '
        'inputs={"data": "$params"}, output_schema=Note)\n'
        '    review = node.agent("review", harness="codex", prompt="review", '
        'inputs={"data": "$params"}, output_schema=Note)\n'
    )
    path.write_text(HEADER + (branch + targets if branch_first else targets + branch))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (error,) = result.diagnostics.errors
    assert error.code == "DSL003"
    assert error.message == "Remove the cyclic dependency."
    assert error.node == node
    assert error.path == ("graph", "nodes", node, *suffix)
    assert error.location is not None
    assert error.location.line == len(HEADER.splitlines()) + line


def test_feedback_report_does_not_hide_trailing_statements(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    source = (
        Path(__file__).resolve().parents[2] / "examples/weekly-report/graph.py"
    ).read_text()
    agent = (
        '    extra = node.agent("extra", harness="codex", prompt="extra", '
        'inputs={"invalid":absent.summary}, output_schema={"type":"object"})\n'
    )
    review = '    node.human_input("review", result=classify, question="Review?")\n'
    first = agent.replace("absent.summary", "classify.summary")
    second = agent.replace("extra", "verify").replace("absent.summary", "extra.summary")
    path.write_text(source + first + second)
    invalid = [
        (review + agent, "two-step Inbox", 1),
        (agent, "Unknown producer", 1),
        ('    n = node.agent("n")\n' * 31, "at most 32", 31),
    ]
    paths = [tmp_path / f"invalid{index}.py" for index in range(len(invalid))]
    for example, (suffix, _, _) in zip(paths, invalid, strict=True):
        example.write_text(source + suffix)

    complete = compile_graph(path)
    findings = [compile_graph(example) for example in paths]

    assert isinstance(complete, CompiledGraph)
    assert child(complete.document, "graph", "nodes").keys() == {
        "triage",
        "rank",
        "extra",
        "verify",
    }
    for compiled, (_, expected, offset) in zip(findings, invalid, strict=True):
        assert isinstance(compiled, CompileFindings)
        finding = compiled.diagnostics.errors[0]
        assert expected in finding.message
        assert finding.location is not None
        assert finding.location.line == len(source.splitlines()) + offset


def test_rejects_impossible_branch_dependencies_and_empty_routes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "graph.py"
    start = """
    seed = node.transform("seed", op="project", inputs={"p":"$params"},
        spec={"text":"p.text"}, output_schema=Note)
    branch("outer", inputs={"s":seed.output}, when="inputs.s.text == 'link'",
        then=link, otherwise=review)
    review = node.transform("review", op="project", inputs={"r":seed.output},
        spec={"text":"r.text"}, output_schema=Note)
    link = node.transform("link", op="project", inputs={"x":review.output},
        spec={"text":"x.text"}, output_schema=Note)
    """
    other = """
    branch("inner", inputs={"s":seed.output}, when="inputs.s.text == 'publish'",
        then=publish, otherwise=wait)
    publish = node.transform("publish", op="project", inputs={"s":seed.output},
        spec={"text":"s.text"}, output_schema=Note)
    wait = node.transform("wait", op="project", inputs={"s":review.output},
        spec={"text":"s.text"}, output_schema=Note)
    """
    empty = start.replace("review.output", "publish.output") + other
    for body, expected in ((start, "Mandatory inputs"), (empty, "completed data sink")):
        path.write_text(HEADER + body)

        compiled = compile_graph(path)

        assert isinstance(compiled, CompileFindings)
        finding = compiled.diagnostics.errors[0]
        assert finding.code == "IR028"
        assert expected in finding.message


def test_operation_type_checks_apply_to_source_and_direct_ir(tmp_path: Path) -> None:
    personal = DeploymentSelection("codex", UNENFORCED, personal=True)
    prefix = (
        HEADER
        + """
    rows = node.agent("rows", harness="codex", prompt="rows",
        inputs={"x":"$params"}, output_schema=Batch)
    score = node.agent("score", harness="codex", prompt="score",
        inputs={"x":"$params"}, output_schema=Score)
    """
    )
    array = 'select(rows.summary, "items")'
    rows = '{"a":' + array + ', "b":' + array + "}"
    scores = '{"a":score.summary,"b":score.summary}'
    prefix_array = (
        '{"type":"object","properties":{"values":{"type":"array",'
        '"prefixItems":[{"type":"string"}],"items":{"type":"integer"}}}}'
    )
    closed = prefix_array.replace('{"type":"integer"}', "False")
    cases: list[tuple[str, str, str, JsonObject, JsonObject]] = [
        (
            "project",
            rows,
            prefix_array,
            {"values": {"literal": ["good", 3]}},
            {"values": {"literal": [33, 3]}},
        ),
        (
            "project",
            rows,
            prefix_array,
            {"values": {"literal": ["good", 3]}},
            {"values": {"literal": ["good", "bad"]}},
        ),
        (
            "project",
            rows,
            closed,
            {"values": {"literal": ["good"]}},
            {"values": {"literal": ["good", 3]}},
        ),
        (
            "project",
            rows,
            "Note",
            {"text": {"literal": "valid"}},
            {"text": {"literal": 33}},
        ),
        (
            "project",
            rows,
            "Score",
            {"score": {"literal": 1}},
            {"score": {"literal": True}},
        ),
        (
            "project",
            rows,
            "Score",
            {"score": {"literal": 7}},
            {"score": {"literal": 7.5}},
        ),
        ("merge", rows, "Batch", {"mode": "concat"}, {"field": "unknown"}),
        ("merge", rows, "Batch", {"mode": "union"}, {"dedup_by": "typo_id"}),
        ("merge", rows, "Batch", {"mode": "union", "coverage": "b"}, {"id": "missing"}),
        ("compare", rows, "Comparison", {"mode": "sets"}, {"id": "absent"}),
        ("compare", scores, "Winner", {"mode": "winner"}, {"score": "typo"}),
    ]
    for key in ("group_count", "distinct_count"):
        cases.append(
            ("merge", rows, '{"type":"object"}', {"mode": "concat"}, {key: "missing"})
        )
    examples: list[tuple[Path, GraphDocument, int]] = []
    for index, (op, bindings, output, valid, changes) in enumerate(cases):
        path = tmp_path / f"graph{index}.py"
        declaration = (
            prefix.rstrip()
            + "\n"
            + (
                f'    result = node.transform("result", op="{op}", inputs={bindings},\n'
                f"        output_schema={output},\n"
            )
        )
        path.write_text(declaration + f"        spec={valid!r})\n")
        baseline = compile_graph(path)
        assert isinstance(baseline, CompiledGraph), baseline
        invalid = valid | changes
        path.write_text(declaration + f"        spec={invalid!r})\n")
        raw = baseline.document
        child(raw, "graph", "nodes", "result")["config"] = builtin_config(
            op, ["a", "b"], invalid
        )
        examples.append(
            (path, GraphDocument.model_validate(raw), len(declaration.splitlines()) + 1)
        )

    results = [
        (
            compile_graph(path),
            check_deployment_document(document, personal, DEFAULT_POLICY),
            line,
        )
        for path, document, line in examples
    ]

    for compiled, checked, line in results:
        assert isinstance(compiled, CompileFindings)
        finding = compiled.diagnostics.errors[0]
        assert finding.code == "IR028"
        assert finding.location is not None
        assert finding.location.line == line
        assert not checked.deployable
        assert any(
            error.message == finding.message for error in checked.diagnostics.errors
        )


def test_legacy_trigger_admission_stays_separate_from_personal_dags() -> None:
    examples = Path(__file__).resolve().parents[2] / "examples"
    personal = DeploymentSelection("codex", UNENFORCED, personal=True)
    team = DeploymentSelection("codex", UNENFORCED, team_agent=True)
    rules = (
        "all_success",
        "all_done",
        "none_failed",
        "one_success",
        "none_failed_min_one_success",
        "all_skipped",
        "one_failed",
    )
    documents: dict[tuple[str, str], GraphDocument] = {}
    for example in ("feedback", "weekly-report"):
        compiled = compile_graph(examples / example / "graph.py")
        assert isinstance(compiled, CompiledGraph)
        for rule in rules:
            raw = compiled.document
            child(raw, "graph", "nodes", "triage")["trigger_rule"] = rule
            documents[example, rule] = GraphDocument.model_validate(raw)

    local = {
        key: check_deployment_document(document, personal, DEFAULT_POLICY).deployable
        for key, document in documents.items()
    }
    shared = {
        key: check_deployment_document(document, team, DEFAULT_POLICY).deployable
        for key, document in documents.items()
    }

    assert local == dict.fromkeys(documents, True)
    assert shared == {key: key[0] == "feedback" for key in documents}
