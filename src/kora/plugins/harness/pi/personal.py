import asyncio
import os
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path

from pydantic import MISSING

from kora.ir.agent_workspace import (
    DEFAULT_OPTIONS,
    HarnessOptions,
    pi_subscription_model,
)
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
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
from kora.plugins.harness.pi.personal_stream import read_pi_turn
from kora.plugins.harness.video import VideoInput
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
    settings: HarnessOptions = DEFAULT_OPTIONS,
) -> ProcessLaunch:
    if team and settings.model_fields_set:
        raise PersonalTurnError("invalid_team_settings")
    model = "kora-team/gpt-5.4" if team else settings.model
    if settings.tools is False:
        if not isinstance(model, str) or not pi_subscription_model(model):
            raise PersonalTurnError("invalid_tool_settings")
        model = "openai-codex/" + model
    effort = "low" if team else settings.effort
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
            *(("--model", model) if model is not MISSING else ()),
            *(("--thinking", effort) if effort is not MISSING else ()),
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


def mcp_config(home: Path, *, team: bool = False) -> Path | None:
    config = home / "mcp.json"
    try:
        check_profile_file(config, "pi_mcp_configuration", private=team)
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
    settings: HarnessOptions = DEFAULT_OPTIONS,
) -> ProcessLaunch:
    if settings.tools is False and (
        team
        or not workspace.permits_no_tools()
        or workspace.disabled_features
        or settings.disabled_features is not MISSING
    ):
        raise PersonalTurnError("invalid_tool_settings")
    mcp = mcp_config(home, team=team) if workspace.mcp else None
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
    if settings.tools is False:
        options.extend(("--no-tools", "--no-context-files"))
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
        settings=settings,
    )
    agent = root / "agent"
    config: JsonObject = {
        "images": {"autoResize": False},
        "retry": {"enabled": False},
        "compaction": {"enabled": False},
    }
    if not team:
        source = home / "settings.json"
        if settings.tools is not False and source.is_file():
            with source.open("rb") as stream:
                defaults = decode_strict_json(stream.read(65537), 65536, 16)
            if isinstance(defaults, dict):
                for key in ("defaultProvider", "defaultModel", "defaultThinkingLevel"):
                    value = defaults.get(key)
                    if isinstance(value, str):
                        config[key] = value
        if settings.temperature is not MISSING:
            config["temperature"] = settings.temperature
    (agent / "settings.json").write_bytes(canonical_bytes(config))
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
    restricted_model: str | None = None,
    images: int = 0,
    video: VideoInput | None = None,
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
            reader,
            sink,
            mcp=mcp,
            images=images,
            team=authorize is not None,
            restricted_model=restricted_model,
            video=video,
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
    options: HarnessOptions = DEFAULT_OPTIONS,
) -> SessionResult:
    async with personal_process(
        separate_stdin=True,
        executable=executable,
        profile=".pi/agent",
        build_launch=partial(pi_launch, settings=options),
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
                restricted_model=(
                    options.model
                    if options.tools is False and isinstance(options.model, str)
                    else None
                ),
                images=len(workspace.images),
                video=workspace.video,
            )
        except TimeoutError:
            raise_safe(PersonalTurnError("rpc_deadline"))
