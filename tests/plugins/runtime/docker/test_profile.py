from pathlib import Path
from typing import Literal

import pytest

from kora.plugins.harness.codex.launch_configuration import (
    PROVIDER_KEY,
    CodexLaunchProfile,
)
from kora.plugins.runtime.docker.profile import team_launch
from kora.plugins.runtime.local.team_codex import MARKER, isolated_launch
from kora.plugins.runtime.local.team_pi import (
    PROVIDER_KEY as PI_KEY,
)
from kora.plugins.runtime.local.team_pi import agent_ready, isolated_pi_launch
from tests.api.support import storage_dir

__all__ = ["storage_dir"]


@pytest.mark.parametrize("harness", ["codex", "pi"])
def test_container_launch_matches_installed_tool_free_profile(
    harness: Literal["codex", "pi"], storage_dir: Path
) -> None:
    binary = Path("/opt/bin") / harness
    key = PROVIDER_KEY if harness == "codex" else PI_KEY
    data = Path("/work")
    launch = team_launch(harness, str(binary))
    secret = launch.env[key]

    if harness == "codex":
        native = isolated_launch(binary, data, 8081, secret, "marker")
        profile = CodexLaunchProfile("gpt-5.4", "http://127.0.0.1:8081/v1", "read-only")
        files = {"/work/codex/config.toml": profile.app_server_config(data).encode()}
    else:
        native = isolated_pi_launch(binary, storage_dir, 8081, secret, "marker")
        files = {
            "/work/agent/models.json": (storage_dir / "agent/models.json").read_bytes(),
            "/work/agent/auth.json": b"{}",
            "/work/agent/models-store.json": b"{}",
        }
    env = {
        row.name: row.value.replace(str(storage_dir), str(data))
        for row in native.environment
        if row.name != MARKER
    }

    assert launch.argv == native.argv[7:]
    assert launch.cwd == "/work"
    assert launch.env == env
    assert launch.files == files
    assert launch.directories == (
        "/work/home",
        "/work/tmp",
        "/work/codex" if harness == "codex" else "/work/agent",
    )
    assert secret
    assert secret != team_launch(harness, str(binary)).env[key]
    assert secret not in repr(launch)
    assert secret not in repr(launch.argv)
    assert secret not in repr(launch.files)


def test_pi_launch_has_only_empty_local_stores_and_loopback_model(
    storage_dir: Path,
) -> None:
    launch = team_launch("pi", "/opt/pi")
    agent = storage_dir / "agent"
    agent.mkdir(mode=0o700)

    for path, data in launch.files.items():
        file = agent / Path(path).name
        file.write_bytes(data)
        file.chmod(0o600)

    assert agent_ready(agent, 8081)


@pytest.mark.parametrize(
    "binary",
    ["codex", "/work/bin/codex", "/bin/../codex", "/bin//codex", "/", "/bin/pi\n"],
)
def test_invalid_binary_path_is_refused(binary: str) -> None:
    with pytest.raises(ValueError, match="invalid_harness_executable"):
        team_launch("codex", binary)


def test_claude_uses_a_fresh_loopback_key_and_only_structured_output() -> None:
    path = "/opt/kora/claude"

    first = team_launch("claude", path, schema={"type": "object"})
    second = team_launch("claude", path, schema={"type": "object"})

    assert first.directories == ("/work/home", "/work/tmp", "/work/home/.claude")
    assert first.files == {}
    assert first.env["HOME"] == "/work/home"
    assert first.env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8081"
    assert first.env["DISABLE_AUTOUPDATER"] == "1"
    key = first.env["ANTHROPIC_API_KEY"]
    assert key
    assert key != second.env["ANTHROPIC_API_KEY"]
    assert key not in repr(first) + repr(first.argv)
    argv = first.argv
    assert argv[0] == path
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5"
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert argv[argv.index("--json-schema") + 1] == '{"type":"object"}'
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--max-turns") + 1] == "1"
    assert "--strict-mcp-config" in argv
    assert "--mcp-config" not in argv
