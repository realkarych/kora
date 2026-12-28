import asyncio
import json
from pathlib import Path

import pytest

from kora.graph import CompiledGraph, Harness, compile_graph
from kora.plugins.harness.claude.personal import claude_launch, run_gated_claude_turn
from kora.plugins.harness.claude.personal_stream import (
    CLAUDE_VERSION,
    MODEL,
    ClaudeUsageSink,
)
from kora.plugins.harness.codex.personal import PersonalTurnError
from kora.plugins.harness.workspace import AgentWorkspace
from tests.engine.graph_output_cases import child
from tests.plugins.harness.claude.live_claude import (
    PROMPT,
    SCHEMA,
    checked_report,
    main,
)
from tests.plugins.harness.claude.personal_peer import claude_peer
from tests.plugins.harness.codex import live_coding, live_graph, live_report
from tests.plugins.harness.codex.live_chatgpt import EXPECTED


@pytest.mark.parametrize(
    ("args", "harness", "variable"),
    [
        ([], Harness.CODEX, "KORA_PERSONAL_CODEX"),
        (["--pi"], Harness.PI, "KORA_PERSONAL_PI"),
        (["--claude"], Harness.CLAUDE, "KORA_PERSONAL_CLAUDE"),
    ],
)
def test_service_selects_only_the_requested_executable(
    tmp_path: Path, args: list[str], harness: Harness, variable: str
) -> None:
    executable = tmp_path / "fixture"
    state = tmp_path / "new"

    settings = live_graph.parse_settings([*args, str(executable), str(state)])
    env = settings.service_environment()

    assert settings.directory == state.resolve()
    assert settings.harness is harness
    assert {key: value for key, value in env.items() if key.startswith("KORA_")} == {
        variable: str(executable)
    }
    assert not state.exists()


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--claude", "binary"],
        ["--unknown", "state"],
        ["--pi", "--claude", "binary", "state"],
        ["--claude", "--pi", "state"],
    ],
)
def test_bad_arguments_cannot_select_a_live_profile(args: list[str]) -> None:
    with pytest.raises(SystemExit, match="EXECUTABLE"):
        live_graph.parse_settings(args)


@pytest.mark.parametrize(
    ("example", "node"),
    [
        (live_graph.GRAPH, "triage"),
        (live_report.GRAPH, "triage"),
        (live_coding.ROOT / "examples/local-coding/graph.py", "change"),
    ],
)
def test_live_examples_compile_for_claude(
    tmp_path: Path, example: Path, node: str
) -> None:
    settings = live_graph.parse_settings(["--claude", "fixture", str(tmp_path)])
    graph = tmp_path / "graph.py"
    graph.write_text(settings.source(example))

    compiled = compile_graph(graph)

    assert isinstance(compiled, CompiledGraph)
    config = child(compiled.document, "graph", "nodes", node, "config")
    assert config["harness"] == "claude"


def test_standalone_check_requires_an_explicit_path(
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = main([])
    output = capsys.readouterr()

    assert result == 2
    assert output.out == ""
    assert "pinned macOS Claude" in output.err


def test_read_only_launch_excludes_tools_and_mcp(tmp_path: Path) -> None:
    workspace = AgentWorkspace.scratch(tmp_path / "scratch", "/bin")

    launch = claude_launch(
        tmp_path / "fixture",
        tmp_path / ".claude",
        tmp_path,
        workspace,
        output_schema=SCHEMA,
        read_only=True,
    )

    assert launch.argv[launch.argv.index("--tools") + 1] == ""
    assert launch.argv[launch.argv.index("--permission-mode") + 1] == "dontAsk"
    assert "bypassPermissions" not in launch.argv
    assert "--strict-mcp-config" in launch.argv
    assert "--mcp-config" not in launch.argv
    assert "--no-session-persistence" in launch.argv
    assert json.loads(launch.argv[launch.argv.index("--json-schema") + 1]) == SCHEMA


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["extra_tool", "complete", "mcp"])
async def test_read_only_check_refuses_an_unexpected_profile(
    tmp_path: Path, mode: str
) -> None:
    root = tmp_path.resolve()
    workspace = AgentWorkspace.scratch(root / "scratch", "/bin")
    gate = claude_peer(
        root,
        workspace,
        prompt=PROMPT,
        schema=SCHEMA,
        answer=json.dumps(EXPECTED),
        mode=mode,
    )

    with pytest.raises(PersonalTurnError, match="claude_invalid_stream"):
        await run_gated_claude_turn(
            gate,
            workspace=workspace,
            prompt=PROMPT,
            output_schema=SCHEMA,
            sink=ClaudeUsageSink(),
            stop=asyncio.Event(),
            read_only=True,
            deadline=asyncio.get_running_loop().time() + 10,
        )

    assert gate.closed
    assert gate.returncode is not None


@pytest.mark.asyncio
async def test_read_only_report_checks_classification_and_usage(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    workspace = AgentWorkspace.scratch(root / "scratch", "/bin")
    sink = ClaudeUsageSink()
    gate = claude_peer(
        root,
        workspace,
        prompt=PROMPT,
        schema=SCHEMA,
        answer=json.dumps(EXPECTED),
        mode="read_only",
    )

    turn = await run_gated_claude_turn(
        gate,
        workspace=workspace,
        prompt=PROMPT,
        output_schema=SCHEMA,
        sink=sink,
        stop=asyncio.Event(),
        read_only=True,
        deadline=asyncio.get_running_loop().time() + 10,
    )
    report = checked_report(turn, sink)

    assert gate.closed
    assert gate.returncode == 0
    assert report == {
        "claude": CLAUDE_VERSION,
        "model": MODEL,
        "billing_class": "subscription",
        "tokens": {
            "native_input": 50,
            "cache_read": 20,
            "cache_write": 30,
            "output": 10,
            "reasoning": 2,
        },
        "messages": EXPECTED,
        "distinct_customers": {"delivery": 2, "billing": 1},
    }
    assert live_graph.valid_usage(turn.usage[0], Harness.CLAUDE)
    assert not live_graph.valid_usage(turn.usage[0], Harness.PI)
    assert not live_graph.valid_usage(turn.usage[0], Harness.CODEX)
    assert turn.output is not None
    wrong = turn.output.model_copy(update={"value": {**EXPECTED, "M2": "delivery"}})
    with pytest.raises(PersonalTurnError, match="classification_failed"):
        checked_report(turn.model_copy(update={"output": wrong}), sink)
    with pytest.raises(PersonalTurnError, match="usage_unconfirmed"):
        checked_report(turn, ClaudeUsageSink())
