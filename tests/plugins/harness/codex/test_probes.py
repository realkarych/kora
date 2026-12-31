import json
import sys
from pathlib import Path

import pytest

from kora.ir.agent_workspace import PersonalHarness
from kora.plugins.harness.codex.probes import probe_capabilities
from kora.protocols.personal_capabilities import CapabilityRequirements


def test_codex_reports_only_enabled_capabilities_without_executing(
    tmp_path: Path,
) -> None:
    home = tmp_path / ".codex"
    home.mkdir()
    env = {"HOME": str(tmp_path), "PATH": str(tmp_path)}
    (tmp_path / "ffprobe").symlink_to(sys.executable)
    (home / "config.toml").write_text(
        '[plugins."video-tool@local"]\nenabled = true\n'
        "[plugins.hidden]\nenabled = false\n"
        '[mcp_servers.local]\ncommand = "ffprobe"\nargs = ["private-canary"]\n'
        '[mcp_servers.hidden]\ncommand = "missing"\nenabled = false\n'
        '[mcp_servers.remote]\nurl = "https://example.org/private-canary"\n'
    )
    requirements = CapabilityRequirements(
        ("video-tool@local",), ("local", "remote"), ("ffprobe",)
    )

    report = probe_capabilities("codex", env, requirements)

    assert report.failure is None
    assert report.plugins == 1
    assert report.mcp_servers == 2
    assert report.media_tools == ("ffprobe",)
    assert "private-canary" not in repr(report)


@pytest.mark.parametrize(
    "setting",
    [
        "plugins.example = true",
        'plugins.example.enabled = "true"',
        'features.plugins = "false"',
        "mcp_servers.example.enabled = 1",
        'mcp_servers.example.required = "true"',
    ],
)
def test_malformed_codex_flags_do_not_report_readiness(
    tmp_path: Path, setting: str
) -> None:
    home = tmp_path / ".codex"
    home.mkdir()
    (home / "config.toml").write_text(
        f'{setting}\nmcp_servers.example.command = "private-canary"\n'
    )

    report = probe_capabilities("codex", {"HOME": str(tmp_path)})

    assert report.failure == "personal_capability_config_invalid"
    assert "private-canary" not in repr(report)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org:invalid",
        "https://example.org:65536",
        "https://invalid host/path",
    ],
)
def test_invalid_endpoint_cannot_satisfy_a_required_server(
    tmp_path: Path, url: str
) -> None:
    home = tmp_path / ".codex"
    home.mkdir()
    (home / "config.toml").write_text(f'[mcp_servers.example]\nurl = "{url}"\n')
    requirements = CapabilityRequirements(mcp_servers=("example",))

    report = probe_capabilities("codex", {"HOME": str(tmp_path)}, requirements)

    assert report.failure is not None
    assert url not in repr(report)


def test_enabled_plugin_does_not_satisfy_named_mcp_requirement(tmp_path: Path) -> None:
    home = tmp_path / ".codex"
    home.mkdir()
    (home / "config.toml").write_text('[plugins."sample@local"]\nenabled = true\n')
    requirements = CapabilityRequirements(("sample@local",), ("sample",))

    report = probe_capabilities("codex", {"HOME": str(tmp_path)}, requirements)

    assert report.plugins == 1
    assert report.mcp_servers == 0
    assert report.missing_mcp_servers == 1
    assert report.failure == "personal_capability_missing"


@pytest.mark.parametrize("setting", ["enabled = false", "disabled = true"])
def test_disabled_server_is_missing_only_when_explicitly_requested(
    tmp_path: Path, setting: str
) -> None:
    home = tmp_path / ".codex"
    home.mkdir()
    (home / "config.toml").write_text(
        f'[mcp_servers.hidden]\ncommand = "missing"\nrequired = true\n{setting}\n'
    )
    env = {"HOME": str(tmp_path), "PATH": str(tmp_path)}
    required = CapabilityRequirements(mcp_servers=("hidden",))

    report = probe_capabilities("codex", env)
    requested = probe_capabilities("codex", env, required)

    assert report.failure is None
    assert report.mcp_servers == requested.mcp_servers == 0
    assert requested.missing_mcp_servers == 1


@pytest.mark.parametrize("agent", ["claude", "pi"])
def test_personal_mcp_profile_detects_missing_dependencies(
    tmp_path: Path, agent: PersonalHarness
) -> None:
    profile = tmp_path / (".claude" if agent == "claude" else ".pi/agent")
    profile.mkdir(parents=True)
    env = {"HOME": str(tmp_path), "PATH": str(tmp_path)}
    (profile / "settings.json").write_text('{"enabledPlugins":{"available":true}}')
    servers = {
        "unavailable": {"command": "missing", "required": True},
        "disabled": {"command": sys.executable, "disabled": True},
    }
    (profile / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
    required = CapabilityRequirements(("absent",), ("disabled", "absent"), ("ffmpeg",))

    report = probe_capabilities(agent, env, required)

    assert report.failure == "personal_capability_missing"
    assert report.plugins == report.mcp_servers == 1
    assert report.missing_plugins == report.missing_media_tools == 1
    assert report.missing_mcp_servers == 3


@pytest.mark.parametrize("fault", ["malformed", "oversize", "symlink", "writable"])
def test_invalid_user_configuration_is_bounded_and_private(
    tmp_path: Path, fault: str
) -> None:
    home = tmp_path / ".codex"
    home.mkdir()
    config = home / "config.toml"
    if fault == "symlink":
        config.symlink_to(tmp_path / "private-canary")
    elif fault == "oversize":
        config.write_bytes(b" " * (2**20 + 1))
    elif fault == "writable":
        config.touch()
        config.chmod(0o622)
    else:
        config.write_text("private-canary = [")

    report = probe_capabilities("codex", {"HOME": str(tmp_path)})

    assert report.failure == "personal_capability_config_invalid"
    assert "private-canary" not in repr(report)


def test_codex_probe_rejects_reserved_codex_apps_server(tmp_path: Path) -> None:
    tool = tmp_path / "bin" / "apps-server"
    tool.parent.mkdir(mode=0o700)
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o700)
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir(mode=0o700)
    config.write_text(
        f'[mcp_servers.codex_apps]\ncommand = "{tool}"\nenabled = true\n',
        encoding="utf-8",
    )
    environment = {"HOME": str(tmp_path), "PATH": str(tool.parent)}

    report = probe_capabilities(
        "codex",
        environment,
        CapabilityRequirements(mcp_servers=("codex_apps",)),
    )

    assert not report.invalid_config
    assert report.mcp_servers == 0
    assert report.missing_mcp_servers == 1


def test_codex_probe_honors_narrowed_required_mcp_selection(tmp_path: Path) -> None:
    tool = tmp_path / "bin" / "video-tool"
    tool.parent.mkdir(mode=0o700)
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o700)
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir(mode=0o700)
    config.write_text(
        "[mcp_servers.codex_apps]\nenabled = true\nrequired = true\n"
        '[mcp_servers.broken]\ncommand = "missing"\nenabled = true\nrequired = true\n'
        f'[mcp_servers."video-understanding"]\ncommand = "{tool}"\nenabled = true\n',
        encoding="utf-8",
    )
    environment = {"HOME": str(tmp_path), "PATH": str(tool.parent)}

    narrowed = probe_capabilities(
        "codex",
        environment,
        CapabilityRequirements(mcp_servers=("video-understanding",)),
    )
    unrestricted = probe_capabilities("codex", environment)
    reserved = probe_capabilities(
        "codex",
        environment,
        CapabilityRequirements(mcp_servers=("codex_apps",)),
    )

    assert narrowed.failure is None
    assert narrowed.missing_mcp_servers == 0
    assert unrestricted.failure == "personal_capability_missing"
    assert unrestricted.missing_mcp_servers == 2
    assert reserved.failure == "personal_capability_missing"
    assert reserved.missing_mcp_servers == 1
