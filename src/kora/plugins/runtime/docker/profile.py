import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.codex.chatgpt import DISABLED_FEATURES
from kora.plugins.harness.codex.launch_configuration import (
    BUILTIN_EXECUTOR,
    PROVIDER_KEY,
    SQLITE_HOME,
    CodexLaunchProfile,
    valid_path,
)

MODEL = "gpt-5.4"
PROVIDER_URL = "http://127.0.0.1:8081/v1"
WORKSPACE = Path("/work")
CODEX_HOME = WORKSPACE / "codex"
CODEX_PROFILE = CodexLaunchProfile(MODEL, PROVIDER_URL, "read-only")
PI_AGENT = WORKSPACE / "agent"
PI_PROVIDER = "kora-team"
PI_KEY = "KORA_PI_API_KEY"

_CODEX_OPTIONS = (
    'approval_policy="on-request"',
    'shell_environment_policy.inherit="none"',
    'history.persistence="none"',
    "include_environment_context=false",
    "include_apps_instructions=false",
    "skills.include_instructions=false",
    "skills.bundled.enabled=false",
    "notify=[]",
)
_PI_ARGUMENTS = (
    "--offline",
    "--mode",
    "json",
    "--print",
    "--model",
    f"{PI_PROVIDER}/{MODEL}",
    "--no-session",
    "--no-approve",
    "--no-tools",
    "--no-mcp",
    "--no-extensions",
    "--no-skills",
    "--no-context-files",
    "--no-prompt-templates",
    "--no-themes",
    "--system-prompt",
    "Use only supplied text. Return one JSON object matching the provided schema. "
    "No Markdown. Use no tools.",
)


@dataclass(frozen=True, slots=True, repr=False)
class DockerTeamLaunch:
    argv: tuple[str, ...]
    env: dict[str, str]
    directories: tuple[str, ...]
    files: dict[str, bytes]
    cwd: str = str(WORKSPACE)


def team_launch(harness: Literal["codex", "pi"], executable: str) -> DockerTeamLaunch:
    """Build a fresh tool-free launch inside a qualified candidate image."""
    path = Path(executable)
    if (
        not valid_path(path)
        or path.is_relative_to(WORKSPACE)
        or str(path) != executable
    ):
        raise ValueError("invalid_harness_executable")
    home = str(WORKSPACE / "home")
    temporary = str(WORKSPACE / "tmp")
    env = {"HOME": home, "TMPDIR": temporary, "PATH": "/usr/bin:/bin"}
    if harness == "codex":
        return DockerTeamLaunch(
            argv=(
                executable,
                "app-server",
                "--listen",
                "stdio://",
                "--strict-config",
                *(arg for option in _CODEX_OPTIONS for arg in ("-c", option)),
                *(arg for name in DISABLED_FEATURES for arg in ("--disable", name)),
            ),
            env={
                **env,
                "CODEX_HOME": str(CODEX_HOME),
                SQLITE_HOME: str(WORKSPACE),
                "SHELL": "/bin/bash",
                BUILTIN_EXECUTOR: "none",
                PROVIDER_KEY: secrets.token_urlsafe(32),
            },
            directories=(home, temporary, str(CODEX_HOME)),
            files={
                str(CODEX_HOME / "config.toml"): CODEX_PROFILE.app_server_config(
                    WORKSPACE
                ).encode()
            },
        )
    if harness != "pi":
        raise ValueError("invalid_team_harness")
    models = canonical_bytes(
        {
            "providers": {
                PI_PROVIDER: {
                    "api": "openai-responses",
                    "baseUrl": PROVIDER_URL,
                    "apiKey": f"${PI_KEY}",
                    "models": [{"id": MODEL}],
                }
            }
        }
    )
    return DockerTeamLaunch(
        argv=(executable, *_PI_ARGUMENTS),
        env={
            **env,
            "PI_CODING_AGENT_DIR": str(PI_AGENT),
            PI_KEY: secrets.token_urlsafe(32),
        },
        directories=(home, temporary, str(PI_AGENT)),
        files={
            str(PI_AGENT / "models.json"): models,
            str(PI_AGENT / "auth.json"): b"{}",
            str(PI_AGENT / "models-store.json"): b"{}",
        },
    )
