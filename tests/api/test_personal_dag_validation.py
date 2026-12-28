from pathlib import Path

import pytest

from kora.graph import CompiledGraph, CompileFindings, compile_graph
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
        '    a = node.agent("a", harness=Harness.CODEX, prompt="first", '
        'inputs=[Input("x", PARAMS)], output_schema=Note)\n'
    )
    second = (
        '    b = node.agent("b", harness=Harness.CODEX, prompt="second", '
        'inputs=[Input("x", a.summary)], output_schema=Note)\n'
    )
    command = (
        '    b = node.transform("b", inputs=[Input("x", a.summary)], '
        "op=Merge(mode=MergeMode.UNION), output_schema=Ids)\n"
    )
    cases = [
        (
            second.replace('Input("x",', 'Input("1bad",'),
            "DSL016",
            "Identifiers must be",
        ),
        (
            second.replace('Input("x",', 'Input("x", PARAMS), Input("x",'),
            "DSL003",
            "Declare each input once",
        ),
        (
            second.replace("a.summary", "a.summary, PARAMS"),
            "DSL003",
            "explicit arguments for Input",
        ),
        (
            second.replace('Input("x", a.summary)', 'StructuredOutput("x")'),
            "DSL003",
            "Use Input(",
        ),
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
            second.replace("a.summary", "optional(PARAMS)"),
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
            second.replace(
                "output_schema=", "trigger_rule=TriggerRule.ALL_DONE, output_schema="
            ),
            "DSL016",
            "TriggerRule",
        ),
        (
            command.replace("MergeMode.UNION", "MergeMode.UNKNOWN"),
            "DSL003",
            "MergeMode",
        ),
        (
            command.replace("MergeMode.UNION", "Harness.CODEX"),
            "DSL003",
            "MergeMode",
        ),
        (command, "IR028", "Expected array"),
        (
            command.replace(
                "Merge(mode=MergeMode.UNION)", "Shell(mode=MergeMode.UNION)"
            ),
            "DSL003",
            "Project, Merge, CompareSets, PickWinner",
        ),
        (command.replace("Merge(", 'Merge(cmd="echo", '), "DSL003", "Unsupported"),
    ]

    for body, code, expected in cases:
        path.write_text(HEADER + first + body)

        result = compile_graph(path)

        assert isinstance(result, CompileFindings), body
        finding = result.diagnostics.errors[0]
        assert finding.code == code, finding
        assert expected in finding.message
        if expected == "TriggerRule":
            assert finding.hint
            assert "TriggerRule.ALL_SUCCESS" in finding.hint
        if expected == "MergeMode":
            assert finding.hint
            assert "MergeMode.UNION" in finding.hint
        assert finding.location is not None
        assert finding.location.line == len(HEADER.splitlines()) + 2

    cycle = first.replace("PARAMS", "b.summary") + second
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
        '    branch("gate", inputs=[Input("note", draft.summary)], '
        'when="size(inputs.note.text) > 0", then=draft, otherwise=review)\n'
    )
    targets = (
        '    draft = node.agent("draft", harness=Harness.CODEX, prompt="draft", '
        'inputs=[Input("data", PARAMS)], output_schema=Note)\n'
        '    review = node.agent("review", harness=Harness.CODEX, prompt="review", '
        'inputs=[Input("data", PARAMS)], output_schema=Note)\n'
    )
    path.write_text(HEADER + (branch + targets if branch_first else targets + branch))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    (error,) = result.diagnostics.errors
    assert error.code == "DSL003"
    assert error.path == ("graph", "nodes", node, *suffix)
    assert error.location is not None
    assert error.location.line == len(HEADER.splitlines()) + line


def test_feedback_report_does_not_hide_trailing_statements(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    source = (
        Path(__file__).resolve().parents[2] / "examples/weekly-report/graph.py"
    ).read_text()
    agent = (
        '    extra = node.agent("extra", harness=Harness.CODEX, prompt="extra", '
        'inputs=[Input("invalid", absent.summary)], '
        "output_schema=Schema(type=JsonType.OBJECT))\n"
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
    seed = node.transform("seed", inputs=[Input("p", PARAMS)],
        op=Project([Copy("text", "p.text")]), output_schema=Note)
    branch("outer", inputs=[Input("s", seed.output)], when="inputs.s.text == 'link'",
        then=link, otherwise=review)
    review = node.transform("review", inputs=[Input("r", seed.output)],
        op=Project([Copy("text", "r.text")]), output_schema=Note)
    link = node.transform("link", inputs=[Input("x", review.output)],
        op=Project([Copy("text", "x.text")]), output_schema=Note)
    """
    other = """
    branch("inner", inputs=[Input("s", seed.output)], when="inputs.s.text == 'publish'",
        then=publish, otherwise=wait)
    publish = node.transform("publish", inputs=[Input("s", seed.output)],
        op=Project([Copy("text", "s.text")]), output_schema=Note)
    wait = node.transform("wait", inputs=[Input("s", review.output)],
        op=Project([Copy("text", "s.text")]), output_schema=Note)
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
    rows = node.agent("rows", harness=Harness.CODEX, prompt="rows",
        inputs=[Input("x", PARAMS)], output_schema=Batch)
    score = node.agent("score", harness=Harness.CODEX, prompt="score",
        inputs=[Input("x", PARAMS)], output_schema=Score)
    """
    )
    array = 'select(rows.summary, "items")'
    rows = f'[Input("a", {array}), Input("b", {array})]'
    scores = '[Input("a", score.summary), Input("b", score.summary)]'
    prefix_array = (
        'Schema(type=JsonType.OBJECT, properties=[Property("values", '
        "Schema(type=JsonType.ARRAY, prefix_items=[Schema(type=JsonType.STRING)], "
        "items=Schema(type=JsonType.INTEGER)))])"
    )
    closed = prefix_array.replace("Schema(type=JsonType.INTEGER)", "False")
    cases: list[tuple[str, str, str, str, str, JsonObject]] = [
        (
            "project",
            rows,
            prefix_array,
            'Project([Constant("values", ["good", 3])])',
            'Project([Constant("values", [33, 3])])',
            {"values": {"literal": [33, 3]}},
        ),
        (
            "project",
            rows,
            prefix_array,
            'Project([Constant("values", ["good", 3])])',
            'Project([Constant("values", ["good", "bad"])])',
            {"values": {"literal": ["good", "bad"]}},
        ),
        (
            "project",
            rows,
            closed,
            'Project([Constant("values", ["good"])])',
            'Project([Constant("values", ["good", 3])])',
            {"values": {"literal": ["good", 3]}},
        ),
        (
            "project",
            rows,
            "Note",
            'Project([Constant("text", "valid")])',
            'Project([Constant("text", 33)])',
            {"text": {"literal": 33}},
        ),
        (
            "project",
            rows,
            "Score",
            'Project([Constant("score", 1)])',
            'Project([Constant("score", True)])',
            {"score": {"literal": True}},
        ),
        (
            "project",
            rows,
            "Score",
            'Project([Constant("score", 7)])',
            'Project([Constant("score", 7.5)])',
            {"score": {"literal": 7.5}},
        ),
        (
            "merge",
            rows,
            "Batch",
            "Merge(mode=MergeMode.CONCAT)",
            'Merge(mode=MergeMode.CONCAT, field="unknown")',
            {"mode": "concat", "field": "unknown"},
        ),
        (
            "merge",
            rows,
            "Batch",
            "Merge(mode=MergeMode.UNION)",
            'Merge(mode=MergeMode.UNION, dedup_by="typo_id")',
            {"mode": "union", "dedup_by": "typo_id"},
        ),
        (
            "merge",
            rows,
            "Batch",
            'Merge(mode=MergeMode.UNION, coverage="b")',
            'Merge(mode=MergeMode.UNION, coverage="b", id="missing")',
            {"mode": "union", "coverage": "b", "id": "missing"},
        ),
        (
            "compare",
            rows,
            "Comparison",
            "CompareSets()",
            'CompareSets(id="absent")',
            {"mode": "sets", "id": "absent"},
        ),
        (
            "compare",
            scores,
            "Winner",
            "PickWinner()",
            'PickWinner(score="typo")',
            {"mode": "winner", "score": "typo"},
        ),
    ]
    for key in ("group_count", "distinct_count"):
        cases.append(
            (
                "merge",
                rows,
                "Schema(type=JsonType.OBJECT)",
                "Merge(mode=MergeMode.CONCAT)",
                f'Merge(mode=MergeMode.CONCAT, {key}="missing")',
                {"mode": "concat", key: "missing"},
            )
        )
    examples: list[tuple[Path, GraphDocument, int]] = []
    for index, (op, bindings, output, valid, invalid, spec) in enumerate(cases):
        path = tmp_path / f"graph{index}.py"
        declaration = (
            prefix.rstrip()
            + "\n"
            + f'    result = node.transform("result", inputs={bindings},\n'
            + f"        output_schema={output},\n"
        )
        path.write_text(declaration + f"        op={valid})\n")
        baseline = compile_graph(path)
        assert isinstance(baseline, CompiledGraph), baseline
        path.write_text(declaration + f"        op={invalid})\n")
        raw = baseline.document
        child(raw, "graph", "nodes", "result")["config"] = builtin_config(
            op, ["a", "b"], spec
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
