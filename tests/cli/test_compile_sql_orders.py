import json
import tokenize
from copy import deepcopy
from io import StringIO
from pathlib import Path

import jsonschema
import pytest

from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir import validate_first_slice_configuration
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.engine.graph_output_cases import child

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples/sql_orders/graph.py"
WALKING_SKELETON = ROOT / "examples/walking-skeleton/graph.py"
IR_SCHEMA = ROOT / "knowledge/specs/ir.schema.json"


def test_compile_sql_orders_graph_matches_ir_and_pydantic_schemas(
    tmp_path: Path,
) -> None:
    schema = json.loads(IR_SCHEMA.read_text())
    source = EXAMPLE.read_text()
    gate = "Bind gate to the selector variable without an attribute."
    workspace = "workspace=join_patch.change"
    mismatch = "Bind workspace and change to the same candidate's .change output."
    cases = (
        ('Input("gate", winner)', 'Input("gate", winner.result)', gate),
        ('Input("gate", winner)', 'Input("gate", winner.winner)', gate),
        ('Input("gate", winner)', 'Input("gate", unknown.result)', "Unknown producer."),
        (workspace, "workspace=filter_patch.change", mismatch),
        (workspace, "workspace=unknown.change", "Unknown producer."),
    )
    variants: list[Path] = []
    for index, (old, new, _) in enumerate(cases):
        path = tmp_path / f"variant_{index}.py"
        path.write_text(source.replace(old, new, 1))
        variants.append(path)

    compiled = compile_graph(EXAMPLE)
    results = [compile_graph(path) for path in variants]

    assert isinstance(compiled, CompiledGraph)
    document = compiled.document
    graph = child(document, "graph")
    nodes = child(graph, "nodes")
    runtime = child(document, "runtime")
    jsonschema.validate(document, schema)
    assert graph["params"] == {
        "additionalProperties": False,
        "properties": {
            "day": {"maxLength": 10, "minLength": 10, "type": "string"},
            "min_savings_pct": {
                "default": 20,
                "maximum": 99,
                "minimum": 1,
                "type": "integer",
            },
        },
        "required": ["day"],
        "type": "object",
    }
    assert set(nodes) == {
        "cand_join",
        "cand_filter",
        "bench_join",
        "bench_filter",
        "select_winner",
        "approve",
    }
    for agent_id in ("cand_join", "cand_filter"):
        agent = child(nodes, agent_id)
        assert "depends_on" not in agent
        assert child(agent, "inputs") == {
            "data": {"type": "StructuredOutput", "from": "$params"}
        }
        assert child(agent, "outputs") == {
            "session": {"type": "AgentSession"},
            "change": {"type": "VcsRef"},
            "summary": {"type": "StructuredOutput"},
        }
        config = child(agent, "config")
        assert config["trust_repo_config"] is False
        assert config["output_schema"] == {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "additionalProperties": False,
            "properties": {
                "rationale": {"minLength": 1, "type": "string"},
                "strategy": {"minLength": 1, "type": "string"},
            },
            "required": ["rationale", "strategy"],
            "type": "object",
        }
    for bench_id, agent_id in (
        ("bench_join", "cand_join"),
        ("bench_filter", "cand_filter"),
    ):
        bench = child(nodes, bench_id)
        assert bench["depends_on"] == [agent_id]
        assert child(bench, "config", "workspace") == {
            "repo": "sql-orders",
            "from_ref": "inputs.change",
        }
        assert child(bench, "config", "cmd") == [
            "python",
            "-I",
            "examples/sql_orders/compare.py",
            "--json",
        ]
        assert child(bench, "config", "output_file") == "report.json"
    selector = child(nodes, "select_winner")
    assert child(selector, "config", "workspace") == {
        "repo": "sql-orders",
        "rev": "main",
    }
    assert child(selector, "config", "cmd") == [
        "python",
        "-I",
        "examples/sql_orders/compare.py",
        "--select",
    ]
    assert child(selector, "config", "output_file") == "winner.json"
    approval = child(nodes, "approve")
    assert child(approval, "config") == {
        "channel": "vcs",
        "on_expiry": "fail",
        "timeout": "1h",
        "binds": {
            "vcs_ref": "inputs.winner.change",
            "gate_digests": ["inputs.gate", "inputs.left_gate", "inputs.right_gate"],
        },
    }
    assert runtime == {
        "runtime": "local",
        "vcs": "git",
        "approval_channels": {"vcs": {"provider": "github", "draft": True}},
    }
    for (old, _, message), result in zip(cases, results, strict=True):
        assert isinstance(result, CompileFindings)
        (finding,) = result.diagnostics.errors
        assert finding.code == "DSL003"
        assert finding.message.startswith(message)
        assert finding.location is not None
        assert finding.location.line == source[: source.index(old)].count("\n") + 1


@pytest.mark.parametrize(
    "selection",
    [
        DeploymentSelection("claude", UNENFORCED),
        DeploymentSelection("codex", UNENFORCED, personal=True),
        DeploymentSelection("codex", UNENFORCED, team_agent=True),
    ],
)
def test_deployment_profiles_still_refuse_bound_vcs_approval(
    selection: DeploymentSelection,
) -> None:
    compiled = compile_graph(EXAMPLE)
    assert isinstance(compiled, CompiledGraph)
    document = GraphDocument.model_validate(compiled.document)

    checked = check_deployment_document(document, selection, DEFAULT_POLICY)

    assert not checked.deployable
    assert checked.diagnostics.errors


@pytest.mark.parametrize(
    ("old", "new", "code"),
    [
        ("draft=True", "draft=False", "DSL016"),
        ("channel=ApprovalChannel.VCS", "channel=ApprovalChannel.CLI", "DSL016"),
        ("trust_repo_config=False", "trust_repo_config=True", "DSL016"),
        (
            '"inputs.right_gate",',
            "",
            "DSL003",
        ),
        (
            '"cand_filter"',
            '"cand_join"',
            "DSL002",
        ),
        (
            "ApprovalTarget.WINNER_CHANGE",
            "ApprovalTarget.CHANGE",
            "DSL003",
        ),
        (
            'Input("right_report", bench_filter.report),',
            "",
            "DSL003",
        ),
        (
            "        output_schema=PatchSummary,\n",
            "",
            "DSL016",
        ),
        (
            'output_file="winner.json"',
            'output_file=""',
            "DSL016",
        ),
        (
            "    StructuredOutput,",
            "    StructuredOutput as Out,",
            "DSL016",
        ),
        (
            "from kora.graph import (",
            "from kora.graph import StructuredOutput, VcsRef\nfrom kora.graph import (",
            "DSL016",
        ),
    ],
)
def test_compile_sql_orders_refuses_invalid_variants(
    tmp_path: Path, old: str, new: str, code: str
) -> None:
    path = tmp_path / "graph.py"
    source = EXAMPLE.read_text()
    assert old in source
    path.write_text(source.replace(old, new, 1))

    compiled = compile_graph(path)

    assert isinstance(compiled, CompileFindings)
    assert [error.code for error in compiled.diagnostics.errors] == [code]


@pytest.mark.parametrize(
    ("step", "bindings"),
    [
        ("bench_join = node.command(", "change=join_patch.change"),
        (
            "winner = node.command(",
            "left_change=join_patch.change, right_change=filter_patch.change, "
            "left_report=bench_join.report, right_report=bench_filter.report, "
            "left_gate=bench_join, right_gate=bench_filter",
        ),
        (
            "approval(",
            "winner=winner.winner, gate=winner, "
            "left_change=join_patch.change, right_change=filter_patch.change, "
            "left_gate=bench_join, right_gate=bench_filter",
        ),
    ],
)
def test_sql_orders_refuses_inputs_in_a_second_call(
    tmp_path: Path, step: str, bindings: str
) -> None:
    path = tmp_path / "graph.py"
    source = EXAMPLE.read_text()
    start = source.index(step)
    inputs = source.index("        inputs=", start)
    _, suffix = source[inputs:].split("\n    )", 1)
    path.write_text(source[:inputs] + f"    )({bindings})" + suffix)

    compiled = compile_graph(path)

    assert isinstance(compiled, CompileFindings)
    (finding,) = compiled.diagnostics.errors
    assert finding.code == "DSL016"
    assert finding.location is not None
    assert finding.location.line == source[:start].count("\n") + 1


@pytest.mark.parametrize("example", [WALKING_SKELETON, EXAMPLE])
def test_python_graphs_share_the_1024_token_limit(
    tmp_path: Path, example: Path
) -> None:
    source = example.read_text()
    ignored = {tokenize.COMMENT, tokenize.NL, tokenize.ENDMARKER}
    tokens = tokenize.generate_tokens(StringIO(source).readline)
    count = sum(token.type not in ignored for token in tokens)
    prompt = '"Replace the materialized' if example == EXAMPLE else '"Summarize the'
    assert prompt in source
    within = tmp_path / "within.py"
    over = tmp_path / "over.py"
    for path, limit in ((within, 1024), (over, 1025)):
        padding = '"" ' * (limit - count)
        path.write_text(source.replace(prompt, padding + prompt, 1))

    allowed = compile_graph(within)
    refused = compile_graph(over)

    assert isinstance(allowed, CompiledGraph)
    assert isinstance(refused, CompileFindings)
    (error,) = refused.diagnostics.errors
    assert error.code == "DSL016"
    assert "1025 tokens" in error.message
    assert "1024-token limit" in error.message
    assert error.hint is not None
    assert "BaseModel" in error.hint
    if example == EXAMPLE:
        assert "Trim unused" in error.hint


@pytest.mark.parametrize(
    ("section", "path", "change"),
    [
        ("runtime", ("approval_channels", "vcs"), {"draft": False}),
        ("runtime", ("approval_channels",), {}),
        ("nodes", ("cand_join",), {"depends_on": ["cand_filter"]}),
        ("nodes", ("cand_filter", "config"), {"trust_repo_config": True}),
        (
            "nodes",
            ("select_winner", "config", "workspace"),
            {"repo": "sql-orders", "from_ref": "inputs.left_change"},
        ),
        (
            "nodes",
            ("approve", "config", "binds"),
            {"vcs_ref": "inputs.winner.change", "gate_digests": ["inputs.gate"]},
        ),
        ("nodes", ("cand_join",), {"trigger_rule": "all_done"}),
        ("nodes", ("bench_join",), {"trigger_rule": "all_done"}),
        ("nodes", ("select_winner",), {"trigger_rule": "all_done"}),
        ("nodes", ("approve",), {"trigger_rule": "all_done"}),
        ("nodes", ("bench_join", "config"), {"success_exit_codes": [0, 1]}),
        ("nodes", ("select_winner", "config"), {"success_exit_codes": [0, 1]}),
        ("nodes", ("bench_join", "config"), {"output_file": "   "}),
        ("nodes", ("select_winner", "config"), {"output_file": ""}),
        (
            "nodes",
            ("select_winner", "config"),
            {"workspace": {"repo": "other-repo", "rev": "main"}},
        ),
        (
            "nodes",
            ("select_winner", "config"),
            {"workspace": {"repo": "sql-orders"}},
        ),
        (
            "nodes",
            ("cand_join", "config"),
            {"workspace": {"repo": "sql-orders"}},
        ),
        (
            "nodes",
            ("cand_join", "outputs"),
            {
                "session": {"type": "AgentSession"},
                "change": {"type": "VcsRef"},
            },
        ),
    ],
)
def test_direct_ir_enforces_candidate_selection_invariants(
    section: str, path: tuple[str, ...], change: JsonObject
) -> None:
    compiled = compile_graph(EXAMPLE)
    assert isinstance(compiled, CompiledGraph)
    raw = deepcopy(compiled.document)
    target = (
        child(raw, "runtime", *path)
        if section == "runtime"
        else child(raw, "graph", "nodes", *path)
    )
    if (not change and path == ("approval_channels",)) or path[-1] in (
        "workspace",
        "outputs",
    ):
        target.clear()
    target.update(change)
    document = GraphDocument.model_validate(raw)

    checked = validate_first_slice_configuration(document)

    assert not checked.authored_configuration_supported
    assert checked.diagnostics.errors
