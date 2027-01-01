import asyncio
import base64
import os
import pwd
import stat
from collections.abc import Awaitable, Callable
from functools import partial
from hashlib import sha256
from pathlib import Path

from pydantic import MISSING

from kora.ir.agent_workspace import DEFAULT_OPTIONS, MAX_PERSONAL_TURNS, HarnessOptions
from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import canonical_bytes
from kora.observability.errors import raise_safe
from kora.plugins.harness.claude.personal_stream import MODEL, read_claude_turn
from kora.plugins.harness.codex.personal import (
    PersonalClosure,
    PersonalTurnError,
    TurnStage,
    personal_process,
    verify_binary,
)
from kora.plugins.harness.codex.personal_closure import CodexClosure
from kora.plugins.harness.codex.personal_result import CodexUsageSink, PersonalUsageSink
from kora.plugins.harness.coding_media import MAX_IMAGE_BYTES, SKILL_BYTES, check_image
from kora.plugins.harness.personal_cli import check_profile_file, run_gated_cli
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.harness import SessionResult
from kora.protocols.lifetime import (
    EnvironmentVariable,
    ProcessDomain,
    ProcessLaunch,
    new_operation_id,
)
from kora.runner.processes import GatedProcess

DARWIN_ARM64 = "5262ce9de86243fed0d21edc39b271555d56780d0112e2b194439fe1c6662d37"


def verify_claude(source: Path, target: Path | None = None) -> None:
    verify_binary(source, target, 267956720, DARWIN_ARM64)


def verified_claude_copy(source: Path, root: Path) -> Path:
    target = root / "claude"
    verify_claude(source, target)
    return target


def claude_mcp_config(home: Path, *, team: bool = False) -> Path:
    config = home / "mcp.json"
    check_profile_file(config, "claude_mcp_configuration", private=team)
    return config


def claude_launch(
    executable: Path,
    home: Path,
    root: Path,
    workspace: AgentWorkspace,
    *,
    output_schema: JsonObject,
    read_only: bool = False,
    max_turns: int = MAX_PERSONAL_TURNS,
    team: bool = False,
    options: HarnessOptions = DEFAULT_OPTIONS,
) -> ProcessLaunch:
    if read_only and (workspace.mcp or workspace.skills or workspace.images):
        raise PersonalTurnError("invalid_read_only_workspace")
    native_schema = {
        key: value for key, value in output_schema.items() if key != "$schema"
    }
    if team and options.model_fields_set:
        raise PersonalTurnError("invalid_team_settings")
    model = MODEL if team else options.model
    settings: JsonObject = {"disableAllHooks": True}
    if options.temperature is not MISSING:
        settings["temperature"] = options.temperature
    mcp = (
        ("--mcp-config", str(claude_mcp_config(home, team=team)))
        if workspace.mcp
        else ()
    )
    environment = {
        "HOME": str(home.parent),
        "TMPDIR": str(root),
        "PATH": workspace.search_path,
        "SHELL": "/bin/bash",
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_MAX_RETRIES": "0",
        "DISABLE_AUTOUPDATER": "1",
    }
    if not team:
        try:
            environment["USER"] = pwd.getpwuid(os.getuid()).pw_name
        except KeyError:
            raise PersonalTurnError("claude_login_required") from None
    return ProcessLaunch(
        executable=str(executable),
        argv=(
            str(executable),
            "--print",
            "--verbose",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--json-schema",
            canonical_bytes(native_schema).decode(),
            *(("--model", model) if model is not MISSING else ()),
            *(("--effort", options.effort) if options.effort is not MISSING else ()),
            "--max-turns",
            str(max_turns),
            "--permission-mode",
            "dontAsk" if read_only else "bypassPermissions",
            *(("--tools", "") if read_only else ()),
            "--permission-prompts",
            "none",
            "--setting-sources",
            "" if team else "user",
            "--settings",
            canonical_bytes(settings).decode(),
            "--no-session-persistence",
            "--no-chrome",
            "--disable-slash-commands",
            "--strict-mcp-config",
            *mcp,
        ),
        environment=tuple(
            EnvironmentVariable(name=name, value=value)
            for name, value in environment.items()
        ),
        working_directory_resource_id=new_operation_id(),
        stdin=None,
        stdout=None,
        stderr=None,
        domain=ProcessDomain.DETACHED,
    )


def _read_file(root: Path, path: Path, remaining: int) -> bytes:
    if ".." in path.relative_to(root).parts or path.resolve(strict=True) != path:
        raise PersonalTurnError("invalid_attachment")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= remaining:
            raise PersonalTurnError("invalid_attachment")
        data = stream.read(remaining + 1)
        if len(data) != info.st_size:
            raise PersonalTurnError("invalid_attachment")
        return data


def claude_input(prompt: str, workspace: AgentWorkspace) -> bytes:
    content: list[JsonValue] = [{"type": "text", "text": prompt}]
    try:
        remaining = SKILL_BYTES
        skills_root = workspace.skills_root or workspace.root
        for path in workspace.skills:
            name = path.relative_to(skills_root)
            data = _read_file(skills_root, path, remaining)
            remaining -= len(data)
            text = data.decode()
            if not text.strip() or "\0" in text:
                raise PersonalTurnError("invalid_attachment")
            content.append({"type": "text", "text": f"Skill {name}\n{text}"})
        remaining = MAX_IMAGE_BYTES
        images_root = workspace.images_root or workspace.root
        video = workspace.video
        if video is not None and (
            video.mode != "frames"
            or not video.hashes
            or len(video.hashes) != len(workspace.images)
        ):
            raise PersonalTurnError("invalid_attachment")
        for index, path in enumerate(workspace.images):
            name = path.relative_to(images_root)
            data = _read_file(images_root, path, remaining)
            if video is not None and sha256(data).digest() != video.hashes[index]:
                raise PersonalTurnError("invalid_attachment")
            remaining -= len(data)
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": check_image(str(name), data),
                        "data": base64.b64encode(data).decode("ascii"),
                    },
                }
            )
    except (OSError, ValueError, PersonalTurnError):
        stage = TurnStage.MEDIA_DELIVERY if workspace.video else TurnStage.TURN_FAILED
        raise_safe(PersonalTurnError("invalid_attachment", stage=stage))
    return (
        canonical_bytes(
            {
                "type": "user",
                "session_id": "",
                "parent_tool_use_id": None,
                "message": {"role": "user", "content": content},
            }
        )
        + b"\n"
    )


async def run_gated_claude_turn(
    gate: GatedProcess,
    *,
    workspace: AgentWorkspace,
    prompt: str,
    output_schema: JsonObject,
    sink: CodexUsageSink,
    deadline: float,
    stop: asyncio.Event,
    read_only: bool = False,
    closure: CodexClosure | None = None,
    authorize: Callable[[], Awaitable[None]] | None = None,
) -> SessionResult:
    return await run_gated_cli(
        gate,
        payload=lambda: claude_input(prompt, workspace),
        sent=workspace.video.confirm if workspace.video else None,
        read=lambda reader: read_claude_turn(
            reader,
            sink,
            output_schema,
            workspace,
            team=authorize is not None,
            read_only=read_only,
        ),
        authorize=authorize,
        deadline=deadline,
        stop=stop,
        closure=closure,
    )


async def run_claude_turn(
    *,
    executable: Path,
    prompt: str,
    output_schema: JsonObject,
    sink: PersonalUsageSink,
    deadline: float,
    stop: asyncio.Event,
    read_only: bool = False,
    closure: PersonalClosure | None = None,
    worktree: AgentWorkspace | None = None,
    search_path: str = os.defpath,
    options: HarnessOptions = DEFAULT_OPTIONS,
) -> SessionResult:
    if read_only and worktree is not None:
        raise PersonalTurnError("invalid_read_only_workspace")
    async with personal_process(
        separate_stdin=True,
        executable=executable,
        profile=".claude",
        build_launch=partial(
            claude_launch,
            output_schema=output_schema,
            read_only=read_only,
            options=options,
        ),
        deadline=deadline,
        stop=stop,
        closure=closure,
        worktree=worktree,
        search_path=search_path,
    ) as (gate, _, _, workspace):
        try:
            return await run_gated_claude_turn(
                gate,
                workspace=workspace,
                prompt=prompt,
                output_schema=output_schema,
                sink=sink,
                read_only=read_only,
                deadline=deadline,
                stop=stop,
                closure=closure,
            )
        except TimeoutError:
            raise_safe(PersonalTurnError("rpc_deadline"))
