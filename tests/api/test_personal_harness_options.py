import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from kora import harness
from kora.cli.demo import SOURCE
from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.agent_workspace import HarnessOptions
from kora.ir.config import AgentConfig
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.plugins.harness.claude.personal import claude_launch, claude_mcp_config
from kora.plugins.harness.claude.personal_stream import MODEL
from kora.plugins.harness.codex.personal import PersonalTurnError, personal_launch
from kora.plugins.harness.pi.personal import mcp_config, pi_launch
from kora.plugins.harness.workspace import AgentWorkspace
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.engine.graph_output_cases import child
from tests.plugins.harness.pi.test_personal import profile


def source(value: str) -> str:
    return (
        SOURCE.read_text()
        .replace("Harness, ", "")
        .replace(
            "from kora.graph import", "from kora import harness\nfrom kora.graph import"
        )
        .replace("Harness.CODEX", value)
    )


@pytest.mark.parametrize("name", ["Codex", "Claude", "Pi"])
def test_settings_reach_personal_ir_and_are_refused_on_team(
    tmp_path: Path, name: str
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(
        source(
            f"harness.{name}(model=harness.GPT_5_4, "
            "effort=harness.XHIGH, temperature=0.25)"
        )
    )
    personal = DeploymentSelection(name.lower(), UNENFORCED, personal=True)
    local = DeploymentSelection(
        name.lower(), UNENFORCED, team_agent=True, local_team=True
    )
    docker = DeploymentSelection(
        name.lower(), UNENFORCED, team_agent=True, runtime_name="docker"
    )

    result = compile_graph(path)
    assert isinstance(result, CompiledGraph), result
    graph = GraphDocument.model_validate(result.document)
    config = child(result.document, "graph", "nodes", "triage", "config")
    checks = [
        check_deployment_document(graph, mode, DEFAULT_POLICY)
        for mode in (personal, local, docker)
    ]

    assert config["harness"] == name.lower()
    assert config["model"] == harness.GPT_5_4
    assert config["effort"] == "xhigh"
    assert config["temperature"] == 0.25
    assert [check.deployable for check in checks] == [True, False, False]


@pytest.mark.parametrize(
    "options",
    [
        'effort="max"',
        "temperature=True",
        "temperature=2.01",
        'model="--help"',
        "model=str(1)",
        'other="x"',
        "effort=harness.UNKNOWN",
    ],
)
def test_harness_options_are_static_and_bounded(tmp_path: Path, options: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source(f"harness.Codex({options})"))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)


@pytest.mark.parametrize("invalid", [True, -1, 2.1, "1", float("nan"), float("inf")])
def test_wire_temperature_is_strict_and_finite(invalid: object) -> None:
    config = {
        "harness": "claude",
        "workspace": {"repo": "local"},
        "prompt": "go",
        "temperature": invalid,
    }

    with pytest.raises(ValidationError) as error:
        AgentConfig.model_validate(config)

    assert error.value.errors()[0]["loc"][0] == "temperature"


def test_launchers_forward_explicit_settings_and_keep_team_pins(tmp_path: Path) -> None:
    home = profile(tmp_path)
    workspace = AgentWorkspace.scratch(tmp_path / "workspace", "/bin")
    binary = tmp_path / "wrapper"
    settings = HarnessOptions(model="custom", effort="high", temperature=0)
    (home / "settings.json").write_text('{"defaultModel":"custom","hooks":["unsafe"]}')

    codex = personal_launch(binary, home, tmp_path, workspace, settings=settings)
    claude = claude_launch(
        binary, home, tmp_path, workspace, output_schema={}, options=settings
    )
    pi = pi_launch(binary, home, tmp_path, workspace, settings=settings)
    pinned = claude_launch(
        binary, home, tmp_path, workspace, output_schema={}, team=True
    )
    team = tmp_path / "team"
    team.mkdir()
    pinned_pi = pi_launch(binary, home, team, workspace, team=True)
    with pytest.raises(PersonalTurnError):
        claude_launch(
            binary,
            home,
            tmp_path,
            workspace,
            output_schema={},
            team=True,
            options=settings,
        )
    with pytest.raises(PersonalTurnError):
        pi_launch(binary, home, team, workspace, team=True, settings=settings)
    with pytest.raises(PersonalTurnError):
        personal_launch(binary, home, team, workspace, team=True, settings=settings)

    assert {
        'model="custom"',
        'model_reasoning_effort="high"',
        "temperature=0.0",
    } <= set(codex.argv)
    assert claude.argv[claude.argv.index("--model") + 1] == "custom"
    assert claude.argv[claude.argv.index("--effort") + 1] == "high"
    assert json.loads(claude.argv[claude.argv.index("--settings") + 1]) == {
        "disableAllHooks": True,
        "temperature": 0,
    }
    assert pi.argv[pi.argv.index("--model") + 1] == "custom"
    assert pi.argv[pi.argv.index("--thinking") + 1] == "high"
    config = json.loads((tmp_path / "agent/settings.json").read_text())
    assert config["temperature"] == 0
    assert config["defaultModel"] == "custom"
    assert "hooks" not in config
    assert pinned.argv[pinned.argv.index("--model") + 1] == MODEL
    assert pinned.argv[pinned.argv.index("--setting-sources") + 1] == ""
    assert pinned_pi.argv[pinned_pi.argv.index("--model") + 1] == "kora-team/gpt-5.4"
    assert pinned_pi.argv[pinned_pi.argv.index("--thinking") + 1] == "low"
    assert "temperature" not in json.loads((team / "agent/settings.json").read_text())


def test_only_personal_mcp_allows_readable_configuration(tmp_path: Path) -> None:
    path = tmp_path / "mcp.json"
    path.write_text("{}")
    path.chmod(0o644)

    claude = claude_mcp_config(tmp_path)
    pi = mcp_config(tmp_path)
    with pytest.raises(PersonalTurnError, match="claude_mcp_configuration"):
        claude_mcp_config(tmp_path, team=True)
    with pytest.raises(PersonalTurnError, match="pi_mcp_configuration"):
        mcp_config(tmp_path, team=True)

    assert claude == pi == path
    assert path.stat().st_mode & 0o777 == 0o644
