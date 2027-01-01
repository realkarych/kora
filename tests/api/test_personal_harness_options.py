import base64
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from kora import harness
from kora.cli.demo import SOURCE
from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.agent_workspace import HarnessOptions, repository_request
from kora.ir.config import AgentConfig
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.plugins.harness.claude.personal import (
    claude_input,
    claude_launch,
    claude_mcp_config,
)
from kora.plugins.harness.claude.personal_stream import MODEL
from kora.plugins.harness.codex.personal import PersonalTurnError, personal_launch
from kora.plugins.harness.pi.personal import mcp_config, pi_launch
from kora.plugins.harness.workspace import AgentWorkspace
from kora.standalone.personal_repositories import PersonalRepositories
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.api.test_attempt_trace_git import git_workflow
from tests.engine.graph_output_cases import child
from tests.plugins.harness.pi.test_personal import profile
from tests.plugins.vcs.test_personal_worktree import SCREEN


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
        'disabled_features=["plugins", "plugins"]',
        'disabled_features=["--help"]',
        'disabled_features=list("plugins")',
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


def test_local_claude_sends_skill_and_staged_image(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    skill = root / "skills" / "review" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("Check the screenshot.")
    media = root / "media"
    media.mkdir()
    (media / "screen.png").write_bytes(SCREEN.read_bytes())
    projects = PersonalRepositories(skills_root=root / "skills", media_root=media)
    graph = root / "graph.py"
    graph.write_text(
        source('harness.Claude(), skills=["review/SKILL.md"], images=["screen.png"]')
    )
    compiled = compile_graph(graph)
    assert isinstance(compiled, CompiledGraph), compiled
    config = child(compiled.document, "graph", "nodes", "triage", "config")

    workspace = projects.attachments(config, {}, None, root)
    message = json.loads(claude_input("review", workspace))

    assert config["workspace"] == {"repo": "local"}
    assert repository_request(config) is None
    assert workspace.skills == (skill,)
    assert not workspace.images[0].is_relative_to(workspace.root)
    assert workspace.images[0] != media / "screen.png"
    _, instruction, image = message["message"]["content"]
    assert instruction["text"] == "Skill review/SKILL.md\nCheck the screenshot."
    assert image["source"]["media_type"] == "image/png"
    assert base64.b64decode(image["source"]["data"]) == SCREEN.read_bytes()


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


def test_disable_personal_codex_features_without_checkout(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source('harness.Codex(disabled_features=["plugins", "apps"])'))
    personal = DeploymentSelection("codex", UNENFORCED, personal=True)
    team = DeploymentSelection("codex", UNENFORCED, team_agent=True, local_team=True)

    result = compile_graph(path)
    assert isinstance(result, CompiledGraph), result
    graph = GraphDocument.model_validate(result.document)
    config = child(result.document, "graph", "nodes", "triage", "config")
    settings = HarnessOptions.model_validate(
        {"disabled_features": config["disabled_features"]}
    )

    assert settings.disabled_features == ("plugins", "apps")
    assert check_deployment_document(graph, personal, DEFAULT_POLICY).deployable
    assert not check_deployment_document(graph, team, DEFAULT_POLICY).deployable


@pytest.mark.parametrize("name", ["Codex", "Pi"])
@pytest.mark.parametrize("tools", [True, False])
def test_explicit_tool_setting_is_personal_only(
    tmp_path: Path, name: str, tools: bool
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source(f'harness.{name}(model="test-model", tools={tools})'))
    personal = DeploymentSelection(name.lower(), UNENFORCED, personal=True)
    team = DeploymentSelection(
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
        check_deployment_document(graph, selection, DEFAULT_POLICY)
        for selection in (personal, team, docker)
    ]

    assert config["tools"] is tools
    assert "disabled_features" not in config
    assert [check.deployable for check in checks] == [True, False, False]


@pytest.mark.parametrize(
    "request_source",
    [
        "Pi(tools=False)",
        'Pi(model="other/model", tools=False)',
        'Pi(model="model:low", tools=False)',
        'Pi(model="test-model", tools=False), mcp=True',
        "Codex(tools=False), mcp=True",
        'Codex(tools=False), skills=["demo/SKILL.md"]',
        'Codex(tools=False), repo="project", rev="master"',
        'Codex(tools=False), media=["local.mp4"]',
        "Codex(tools=0)",
        'Codex(tools="False")',
        "Claude(tools=False)",
    ],
)
def test_refuse_incompatible_tool_settings(tmp_path: Path, request_source: str) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source("harness." + request_source))

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)


@pytest.mark.parametrize(
    ("name", "options"),
    [
        ("Claude", ""),
        ("Pi", 'model="other/model"'),
        ("Codex", ""),
    ],
)
def test_deployment_rechecks_tools_on_supplied_ir(
    tmp_path: Path, name: str, options: str
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source(f"harness.{name}({options})"))
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    document = compiled.document
    config = child(document, "graph", "nodes", "triage", "config")
    config["tools"] = False
    if name == "Codex":
        config["mcp"] = True
    graph = GraphDocument.model_validate(document)
    personal = DeploymentSelection(name.lower(), UNENFORCED, personal=True)

    check = check_deployment_document(graph, personal, DEFAULT_POLICY)

    assert not check.deployable


def test_codex_feature_names_do_not_implicitly_restrict_tools(tmp_path: Path) -> None:
    path = tmp_path / "graph.py"
    path.write_text(source('harness.Codex(disabled_features=["tools", "plugins"])'))

    result = compile_graph(path)
    assert isinstance(result, CompiledGraph)
    config = child(result.document, "graph", "nodes", "triage", "config")

    assert "tools" not in config
    assert config["disabled_features"] == ["tools", "plugins"]


@pytest.mark.parametrize("workspace", [True, False])
def test_tool_free_step_cannot_inherit_a_change(
    tmp_path: Path, workspace: bool
) -> None:
    path = tmp_path / "graph.py"
    program = (
        git_workflow("codex", "master")
        .replace(
            "from kora.graph import",
            "from kora.harness import Codex\nfrom kora.graph import",
        )
        .replace(
            '"review", harness=Harness.CODEX', '"review", harness=Codex(tools=False)'
        )
    )
    if not workspace:
        program = program.replace("workspace=step.change, ", "")
    path.write_text(program)

    result = compile_graph(path)

    assert isinstance(result, CompileFindings)
    assert "without a Git workspace" in result.diagnostics.errors[0].message


@pytest.mark.parametrize("tools", [True, False])
def test_tool_setting_controls_personal_launch(tmp_path: Path, tools: bool) -> None:
    home = profile(tmp_path)
    workspace = AgentWorkspace.scratch(tmp_path / "workspace", "/bin")
    binary = tmp_path / "wrapper"
    settings = HarnessOptions(model="test-model", tools=tools)

    codex = personal_launch(binary, home, tmp_path, workspace, settings=settings)
    pi = pi_launch(binary, home, tmp_path, workspace, settings=settings)

    policy = "live" if tools else "disabled"
    sandbox = "workspace-write" if tools else "read-only"
    model = "test-model" if tools else "openai-codex/test-model"
    assert f'web_search="{policy}"' in codex.argv
    assert f'sandbox_mode="{sandbox}"' in codex.argv
    assert pi.argv[pi.argv.index("--model") + 1] == model
    assert "--no-extensions" in pi.argv
    assert "--no-mcp" in pi.argv
    assert ("--no-tools" in pi.argv) is not tools
    assert ("--no-context-files" in pi.argv) is not tools
