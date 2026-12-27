import asyncio
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.observability.errors import raise_safe
from kora.plugins.harness.codex.personal import (
    PersonalClosure,
    PersonalTurnError,
    personal_process,
    verify_binary,
)
from kora.plugins.harness.codex.personal_closure import CodexClosure
from kora.plugins.harness.codex.personal_result import CodexUsageSink, PersonalUsageSink
from kora.plugins.harness.personal_cli import check_profile_file, run_gated_cli
from kora.plugins.harness.pi.personal_stream import MODEL, read_pi_turn
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.harness import SessionResult
from kora.protocols.lifetime import (
    EnvironmentVariable,
    ProcessDomain,
    ProcessLaunch,
    new_operation_id,
)
from kora.runner.processes import GatedProcess

DARWIN_ARM64 = "853d4f2c3669741e9f801e2ab2946746123df5991ec258e2d4bb3ec65c41dfde"


class PiUsageSink(PersonalUsageSink):
    message = "pi-chatgpt-turn"


def verified_pi_copy(source: Path, root: Path) -> Path:
    target = root / "pi"
    verify_pi(source, target)
    return target


def verify_pi(source: Path, target: Path | None = None) -> None:
    verify_binary(source, target, 103773026, DARWIN_ARM64)


def profile_launch(
    executable: Path,
    home: Path,
    root: Path,
    *,
    options: tuple[str, ...],
    search_path: str,
    team: bool = False,
) -> ProcessLaunch:
    auth = home / "auth.json"
    if not team:
        check_profile_file(auth, "chatgpt_login_required")
    agent = root / "agent"
    agent.mkdir(mode=0o700)
    if not team:
        (agent / "auth.json").symlink_to(auth)
    return ProcessLaunch(
        executable=str(executable),
        argv=(
            str(executable),
            "--offline",
            "--print",
            "--mode",
            "json",
            "--model",
            "kora-team/gpt-5.4" if team else f"openai-codex/{MODEL}",
            "--thinking",
            "low",
            "--no-session",
            *options,
        ),
        environment=(
            EnvironmentVariable(name="HOME", value=str(root)),
            EnvironmentVariable(name="TMPDIR", value=str(root)),
            EnvironmentVariable(name="PATH", value=search_path),
            EnvironmentVariable(name="PI_CODING_AGENT_DIR", value=str(agent)),
        ),
        working_directory_resource_id=new_operation_id(),
        stdin=None,
        stdout=None,
        stderr=None,
        domain=ProcessDomain.DETACHED,
    )


def mcp_config(home: Path) -> Path | None:
    config = home / "mcp.json"
    try:
        check_profile_file(config, "pi_mcp_configuration")
    except FileNotFoundError:
        return None
    return config


def pi_launch(
    executable: Path,
    home: Path,
    root: Path,
    workspace: AgentWorkspace,
    *,
    team: bool = False,
) -> ProcessLaunch:
    mcp = mcp_config(home) if workspace.mcp else None
    options = [
        "--no-approve",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--append-system-prompt",
        "Complete the requested work. Your final answer must be exactly one JSON "
        "object matching the provided output schema. No Markdown or code fences.",
    ]
    if workspace.mcp:
        for extension in ("mcp", "codemode", "tool-search"):
            options.extend(("--extension", f"builtin:{extension}"))
    else:
        options.append("--no-mcp")
    for skill in workspace.skills:
        options.extend(("--skill", str(skill)))
    options.append("--")
    options.extend(f"@{image}" for image in workspace.images)
    launch = profile_launch(
        executable,
        home,
        root,
        options=tuple(options),
        search_path=workspace.search_path,
        team=team,
    )
    agent = root / "agent"
    (agent / "settings.json").write_bytes(
        canonical_bytes(
            {
                "images": {"autoResize": False},
                "retry": {"enabled": False},
                "compaction": {"enabled": False},
            }
        )
    )
    if mcp is not None:
        (agent / "mcp.json").symlink_to(mcp)
    return launch


async def run_gated_pi_turn(
    gate: GatedProcess,
    *,
    prompt: str,
    output_schema: JsonObject,
    sink: CodexUsageSink,
    deadline: float,
    stop: asyncio.Event,
    closure: CodexClosure | None = None,
    authorize: Callable[[], Awaitable[None]] | None = None,
    mcp: bool = False,
    images: int = 0,
) -> SessionResult:
    return await run_gated_cli(
        gate,
        payload=lambda: (
            b"Output JSON schema\n"
            + canonical_bytes(output_schema)
            + b"\n\n"
            + prompt.encode()
        ),
        read=lambda reader: read_pi_turn(
            reader, sink, mcp=mcp, images=images, team=authorize is not None
        ),
        authorize=authorize,
        deadline=deadline,
        stop=stop,
        closure=closure,
    )


async def run_pi_turn(
    *,
    executable: Path,
    prompt: str,
    output_schema: JsonObject,
    sink: PersonalUsageSink,
    deadline: float,
    stop: asyncio.Event,
    closure: PersonalClosure | None = None,
    worktree: AgentWorkspace | None = None,
    search_path: str = os.defpath,
) -> SessionResult:
    async with personal_process(
        separate_stdin=True,
        executable=executable,
        profile=".pi/agent",
        copy=verified_pi_copy,
        build_launch=pi_launch,
        deadline=deadline,
        stop=stop,
        closure=closure,
        worktree=worktree,
        search_path=search_path,
    ) as (gate, _, _, workspace):
        try:
            return await run_gated_pi_turn(
                gate,
                prompt=prompt,
                output_schema=output_schema,
                sink=sink,
                deadline=deadline,
                stop=stop,
                closure=closure,
                mcp=workspace.mcp,
                images=len(workspace.images),
            )
        except TimeoutError:
            raise_safe(PersonalTurnError("rpc_deadline"))
