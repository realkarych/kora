import asyncio
import hashlib
import json
import math
import os
import shutil
import signal
import stat
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from enum import Enum
from functools import partial
from itertools import count
from pathlib import Path
from typing import TypeVar

from pydantic import MISSING, ValidationError

from kora.ir.agent_workspace import DEFAULT_OPTIONS, HarnessOptions
from kora.ir.json import JsonObject
from kora.plugins.harness.codex.app_server_errors import NativeErrorRefused
from kora.plugins.harness.codex.app_server_messages import (
    MessageFailure,
    MessageRefused,
)
from kora.plugins.harness.codex.app_server_output import OutputFailure, OutputRefused
from kora.plugins.harness.codex.app_server_rpc import AppServerRpc, RpcError, RpcFailure
from kora.plugins.harness.codex.app_server_session import SessionFailure, SessionRefused
from kora.plugins.harness.codex.app_server_startup import StartupError
from kora.plugins.harness.codex.app_server_tools import ToolFailure, ToolRefused
from kora.plugins.harness.codex.app_server_turn import TurnError, TurnFailure
from kora.plugins.harness.codex.app_server_usage import UsageError
from kora.plugins.harness.codex.chatgpt import (
    PERSONAL_ENABLED,
    TEAM_DISABLED,
    ChatGPTRefused,
    ChatGPTTurn,
    FrameDeliveryRefused,
    NativeItemRefused,
    restricted_features,
    run_chatgpt_turn,
    shell_environment,
)
from kora.plugins.harness.codex.chatgpt_errors import ChatGPTFailure
from kora.plugins.harness.codex.launch_configuration import (
    MODEL_PROVIDER,
    CodexLaunchProfile,
)
from kora.plugins.harness.codex.native_video import VideoRefused
from kora.plugins.harness.codex.personal_closure import CodexClosure, PersonalClosure
from kora.plugins.harness.codex.usage_events import (
    UsageEventFailure,
    UsageEventRefused,
    UsageStamp,
)
from kora.plugins.harness.media_staging import InvalidMedia, stage_media
from kora.plugins.harness.workspace import AgentWorkspace, checked_features
from kora.protocols.harness import EventSink
from kora.protocols.lifetime import (
    EnvironmentVariable,
    ProcessDomain,
    ProcessLaunch,
    new_operation_id,
)
from kora.protocols.time import SystemClock
from kora.runner.channels import ChannelError, ChannelFailure
from kora.runner.filesystem import FilesystemError
from kora.runner.processes import GatedProcess, ProcessError, start_gated

DARWIN_ARM64 = "dff4bebb18d09865a49a8175b4872cbeebeef752e60cdce0d061fa94ad5ab7bf"
CODEX_HOST_NAME = "codex-code-mode-host"
CODEX_HOST_BYTES = 59678976
CODEX_HOST_SHA256 = "688664cd7a94fd10e14f5620356fef2114141ddd419e0da50c7d6aacffd332cf"
FRAME_BYTES = 2**21
TURN_FAILURES = (
    ChatGPTRefused,
    NativeErrorRefused,
    MessageRefused,
    OutputRefused,
    RpcError,
    SessionRefused,
    StartupError,
    ToolRefused,
    TurnError,
    UsageError,
    UsageEventRefused,
)
T = TypeVar("T")


class TurnStage(Enum):
    STREAM_INCOMPLETE = "stream_incomplete"
    ITEM_INVALID = "protocol_item_invalid"
    RESPONSE_INVALID = "protocol_response_invalid"
    MEDIA_INPUT = "media_input_unavailable"
    MEDIA_DELIVERY = "media_delivery_unconfirmed"
    MEDIA_PROVIDER = "media_provider_unavailable"
    TURN_FAILED = "turn_failed"


class PersonalTurnError(Exception):
    def __init__(
        self,
        reason: str,
        *,
        stage: TurnStage = TurnStage.TURN_FAILED,
        codex_refusal: ChatGPTFailure | None = None,
    ) -> None:
        self.stage = stage
        self.codex_refusal = codex_refusal
        super().__init__(reason)


def _codex_stage(error: Exception, *, isolated: bool) -> TurnStage:
    match error:
        case VideoRefused():
            return TurnStage.MEDIA_PROVIDER
        case FrameDeliveryRefused():
            return TurnStage.MEDIA_DELIVERY
        case TurnError(
            reason=TurnFailure.STOP_BEFORE_START | TurnFailure.STOP_DURING_VALIDATION
        ):
            return TurnStage.TURN_FAILED
        case (
            ChatGPTRefused()
            | NativeErrorRefused()
            | MessageRefused()
            | OutputRefused(reason=OutputFailure.IDENTITY_MISMATCH)
            | SessionRefused(reason=SessionFailure.PENDING_MESSAGE_LIMIT)
            | ToolRefused()
            | TurnError()
            | UsageError()
            | UsageEventRefused(reason=UsageEventFailure.INVALID_OBSERVATION)
            | RpcError(
                reason=RpcFailure.FRAME_LIMIT
                | RpcFailure.MESSAGE_LIMIT
                | RpcFailure.INVALID_FRAME
                | RpcFailure.UNEXPECTED_REPLY
                | RpcFailure.OBSERVER_REFUSED
                | RpcFailure.SERVER_REQUEST
                | RpcFailure.REMOTE_ERROR
            )
        ) if isolated:
            return TurnStage.MEDIA_PROVIDER
        case (
            NativeItemRefused()
            | ToolRefused(reason=ToolFailure.INVALID_OBSERVATION)
            | MessageRefused(reason=MessageFailure.INVALID_MESSAGE)
        ):
            return TurnStage.ITEM_INVALID
        case RpcError(reason=RpcFailure.DISCONNECTED | RpcFailure.TRUNCATED):
            return TurnStage.STREAM_INCOMPLETE
        case (
            RpcError(reason=RpcFailure.INVALID_FRAME)
            | TurnError(reason=TurnFailure.INVALID_COMPLETION)
        ):
            return TurnStage.RESPONSE_INVALID
        case _:
            return TurnStage.TURN_FAILED


class _ShutdownUnconfirmed(PersonalTurnError):
    pass


def verified_copy(source: Path, root: Path) -> Path:
    target = root / "codex"
    verify_codex(source, target)
    return target


def verify_codex(source: Path, target: Path | None = None) -> None:
    verify_binary(source, target, 298985840, DARWIN_ARM64)


def verify_binary(
    source: Path, target: Path | None, expected_size: int, expected_digest: str
) -> None:
    digest = hashlib.sha256()
    fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with (
        os.fdopen(fd, "rb") as binary,
        target.open("xb") if target is not None else nullcontext() as copied,
    ):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != expected_size:
            raise PersonalTurnError("binary_mismatch")
        remaining = expected_size
        while remaining:
            data = binary.read(min(remaining, 1 << 20))
            if not data:
                raise PersonalTurnError("binary_mismatch")
            digest.update(data)
            if copied is not None:
                copied.write(data)
            remaining -= len(data)
        if binary.read(1) or digest.hexdigest() != expected_digest:
            raise PersonalTurnError("binary_mismatch")
    if target is not None:
        target.chmod(0o500)


def _disabled(settings: HarnessOptions, workspace: AgentWorkspace) -> tuple[str, ...]:
    if "disabled_features" not in settings.model_fields_set:
        return workspace.disabled_features
    names: object = settings.model_dump(include={"disabled_features"}).get(
        "disabled_features"
    )
    try:
        configured = checked_features(names)
    except ValueError:
        raise PersonalTurnError("invalid_disabled_features") from None
    if workspace.disabled_features and configured != workspace.disabled_features:
        raise PersonalTurnError("conflicting_disabled_features")
    return configured


def personal_launch(
    executable: Path,
    home: Path,
    root: Path,
    workspace: AgentWorkspace,
    *,
    team: bool = False,
    settings: HarnessOptions = DEFAULT_OPTIONS,
) -> ProcessLaunch:
    if team and (
        settings.model_fields_set
        or workspace.disabled_features
        or workspace.media
        or workspace.video
        or workspace.mcp_servers
    ):
        raise PersonalTurnError("invalid_team_settings")
    disabled = TEAM_DISABLED if team else _disabled(settings, workspace)
    no_tools = settings.tools is False
    if no_tools:
        if not workspace.permits_no_tools():
            raise PersonalTurnError("invalid_tool_settings")
        disabled = restricted_features(disabled)
    scratch = root / "scratch"
    scratch.mkdir(mode=0o700)
    project = json.dumps(str(workspace.root), ensure_ascii=False)
    shell = shell_environment(workspace.search_path, scratch)
    overrides = tuple(
        f"{name}={json.dumps(value)}"
        for name, value in (
            ("model", settings.model),
            ("model_reasoning_effort", settings.effort),
            ("temperature", settings.temperature),
        )
        if value is not MISSING
    )
    options = (
        *overrides,
        "projects={" + project + '={trust_level="untrusted"}}',
        f'model_provider="{MODEL_PROVIDER if team else "openai"}"',
        'approval_policy="on-request"' if no_tools else 'approval_policy="never"',
        'approvals_reviewer="user"',
        'sandbox_mode="read-only"' if no_tools else 'sandbox_mode="workspace-write"',
        "sandbox_workspace_write.network_access=" + ("false" if no_tools else "true"),
        "sandbox_workspace_write.writable_roots=[]",
        "sandbox_workspace_write.exclude_slash_tmp=true",
        "sandbox_workspace_write.exclude_tmpdir_env_var=false",
        'web_search="disabled"' if no_tools else 'web_search="live"',
        "project_doc_max_bytes=0" if no_tools else "project_doc_max_bytes=32768",
        "include_environment_context=" + ("false" if no_tools else "true"),
        *(("include_apps_instructions=false",) if "apps" in disabled else ()),
        "skills.include_instructions=" + ("false" if no_tools else "true"),
        *(
            ("skills.bundled.enabled=false",)
            if team or no_tools or "bundled_skills" in disabled
            else ()
        ),
        "allow_login_shell=false",
        'shell_environment_policy.inherit="none"',
        "shell_environment_policy.include_only=" + json.dumps(list(shell)),
        "shell_environment_policy.experimental_use_profile=false",
        *(
            f"shell_environment_policy.set.{key}="
            + json.dumps(value, ensure_ascii=False)
            for key, value in shell.items()
        ),
        "notify=[]",
        "analytics.enabled=false",
        'history.persistence="none"',
    )
    argv = (
        str(executable),
        "--no-daemon",
        "app-server",
        "--listen",
        "stdio://",
        "--strict-config",
        "--log-dir",
        str(root),
        *(arg for value in options for arg in ("-c", value)),
        *(arg for name in disabled for arg in ("--disable", name)),
        *(
            arg
            for name in PERSONAL_ENABLED
            if name not in disabled
            for arg in ("--enable", name)
        ),
    )
    return app_server_launch(
        executable,
        home,
        root,
        argv=argv,
        search_path=workspace.search_path,
        scratch=scratch,
    )


def app_server_launch(
    executable: Path,
    home: Path,
    root: Path,
    *,
    argv: tuple[str, ...],
    search_path: str,
    scratch: Path,
) -> ProcessLaunch:
    environment = {
        **shell_environment(search_path, scratch),
        "CODEX_HOME": str(home),
        "CODEX_SQLITE_HOME": str(root),
    }
    return ProcessLaunch(
        executable=str(executable),
        argv=argv,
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


async def joined(work: Awaitable[T]) -> T:
    task = asyncio.ensure_future(work)
    cancelled = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as error:
            cancelled = error
    result = task.result()
    if cancelled is not None:
        raise cancelled
    return result


async def finish_gate(
    gate: GatedProcess,
    clock: SystemClock,
    closure: CodexClosure | None,
    *,
    interrupted: bool = False,
    provider_refused: bool = False,
) -> None:
    retirement_id = new_operation_id() if interrupted else None
    try:
        gate.close_gate()
        if gate.closed:
            return
        cutoff = clock.monotonic_ns() + 5_000_000_000
        if not interrupted:
            try:
                await gate.settle(cutoff)
            except ChannelError as error:
                if error.reason != ChannelFailure.DEADLINE:
                    raise
                retirement_id = new_operation_id()
        if retirement_id is not None:
            cutoff = clock.monotonic_ns() + 5_000_000_000
            gate.signal(signal.SIGKILL, cutoff)
            await gate.settle(cutoff)
        code = gate.release(cutoff)
        if gate.gate_close_failed:
            raise _ShutdownUnconfirmed("shutdown_unconfirmed")
    except (OSError, ChannelError, ProcessError):
        raise _ShutdownUnconfirmed("shutdown_unconfirmed") from None
    if closure is not None:
        try:
            await asyncio.to_thread(closure.settled, gate, retirement_id, clock.now())
        except (OSError, FilesystemError, ValidationError):
            raise PersonalTurnError("registry_unavailable") from None
    if interrupted:
        return
    if retirement_id is not None:
        raise PersonalTurnError("shutdown_timeout")
    if code and not provider_refused:
        raise PersonalTurnError("server_failed")


async def _team_turn(
    turn: Awaitable[ChatGPTTurn], stop: asyncio.Event, deadline: float
) -> ChatGPTTurn:
    work = asyncio.ensure_future(turn)
    stopping = asyncio.create_task(stop.wait())
    try:
        async with asyncio.timeout_at(deadline):
            await asyncio.wait((work, stopping), return_when=asyncio.FIRST_COMPLETED)
            if not work.done():
                await asyncio.wait((work,), timeout=2)
            if not work.done():
                raise PersonalTurnError("turn_stopped")
            return work.result()
    finally:
        stopping.cancel()
        work.cancel()
        await joined(asyncio.gather(work, stopping, return_exceptions=True))


async def run_gated_chatgpt_turn(
    gate: GatedProcess,
    *,
    home: Path,
    workspace: AgentWorkspace,
    scratch: Path,
    prompt: str,
    output_schema: JsonObject,
    sink: EventSink,
    deadline: float,
    stop: asyncio.Event,
    closure: CodexClosure | None = None,
    profile: CodexLaunchProfile | None = None,
    no_tools: bool = False,
    requested_effort: str | None = None,
    authorize: Callable[[], Awaitable[None]] | None = None,
) -> ChatGPTTurn:
    loop = asyncio.get_running_loop()
    clock = SystemClock()
    registered = None
    rpc = None
    cancelled = False
    provider_refused = False
    try:
        registration = await gate.prepare()
        if closure is not None:
            try:
                await joined(asyncio.to_thread(closure.register, registration))
            except (OSError, FilesystemError, ValidationError):
                raise PersonalTurnError("registry_unavailable") from None
            registered = closure
        if stop.is_set():
            raise PersonalTurnError("turn_stop_before_start")
        await gate.acknowledge()
        reader, writer = gate.borrow_stdio()
        rpc = AppServerRpc(
            reader,
            writer,
            clock=loop.time,
            next_request_id=count(1).__next__,
            max_frame_bytes=FRAME_BYTES,
            max_messages=65_536,
        )
        stamps = count(1)

        def stamp() -> UsageStamp:
            n = next(stamps)
            return UsageStamp(
                f"subscription-{n}" if profile is None else f"team-{n}", n
            )

        turn = run_chatgpt_turn(
            rpc,
            home=home,
            workspace=workspace,
            prompt=prompt,
            output_schema=dict(output_schema),
            deadline=deadline,
            sink=sink,
            source_time=clock.now,
            next_usage_stamp=stamp,
            stop=stop,
            scratch=scratch,
            profile=profile,
            no_tools=no_tools,
            requested_effort=requested_effort,
            authorize=authorize,
        )
        if profile is None:
            try:
                return await turn
            except TURN_FAILURES as error:
                video = workspace.video
                stage = _codex_stage(
                    error,
                    isolated=video is not None
                    and video.mode == "native"
                    and bool(video.hashes),
                )
                provider_refused = stage is TurnStage.MEDIA_PROVIDER
                raise PersonalTurnError(
                    error.reason.value,
                    stage=stage,
                    codex_refusal=error.reason
                    if type(error) is ChatGPTRefused
                    else None,
                ) from None
        return await _team_turn(turn, stop, deadline)
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        video = workspace.video
        interrupted_start = (stop.is_set() or cancelled) and (
            (rpc is not None and rpc.turn_start_pending)
            or (video is not None and video.mode == "native" and not video.delivered)
        )
        await joined(
            finish_gate(
                gate,
                clock,
                registered,
                interrupted=interrupted_start
                or (profile is not None and stop.is_set()),
                provider_refused=provider_refused,
            )
        )


@asynccontextmanager
async def personal_process(
    *,
    executable: Path,
    profile: str | None,
    copy: Callable[[Path, Path], Path] | None = None,
    build_launch: Callable[[Path, Path, Path, AgentWorkspace], ProcessLaunch],
    deadline: float,
    stop: asyncio.Event,
    closure: CodexClosure | None,
    worktree: AgentWorkspace | None,
    search_path: str,
    separate_stdin: bool = False,
) -> AsyncGenerator[tuple[GatedProcess, Path, Path, AgentWorkspace]]:
    root = None
    try:
        if closure is not None and not (
            isinstance(closure, PersonalClosure) and closure.awaiting_launch
        ):
            try:
                await joined(asyncio.to_thread(closure.reserve))
            except (OSError, FilesystemError, ValidationError):
                closure = None
                raise PersonalTurnError("registry_unavailable") from None
        if stop.is_set():
            raise PersonalTurnError("turn_stop_before_start")
        if not math.isfinite(deadline) or deadline <= asyncio.get_running_loop().time():
            raise PersonalTurnError("rpc_deadline")
        if profile is None:
            root = Path(tempfile.mkdtemp(prefix="kora-team-")).resolve()
            home = root / "home"
            home.mkdir(mode=0o700)
        else:
            login = (
                "claude_login_required"
                if profile == ".claude"
                else "chatgpt_login_required"
            )
            try:
                home = Path.home() / profile
                if profile != ".claude":
                    home = home.resolve(strict=True)
            except (RuntimeError, OSError):
                raise PersonalTurnError(login) from None
            if not home.is_dir():
                raise PersonalTurnError(login)
            root = Path(tempfile.mkdtemp(prefix="kora-personal-")).resolve()
        if profile is None:
            if copy is None:
                raise PersonalTurnError("missing_team_verifier")
            verified = await joined(asyncio.to_thread(copy, executable, root))
        else:
            try:
                info = executable.stat()
            except FileNotFoundError:
                raise PersonalTurnError("executable_unavailable") from None
            if (
                not stat.S_ISREG(info.st_mode)
                or not info.st_size
                or not os.access(executable, os.X_OK)
            ):
                raise PersonalTurnError("executable_unavailable")
            verified = executable
        workspace = worktree or AgentWorkspace.scratch(root / "workspace", search_path)
        if workspace.media:
            if profile != ".codex":
                raise PersonalTurnError("media_unsupported")
            try:
                staged = await joined(
                    asyncio.to_thread(stage_media, workspace.media, root)
                )
            except (InvalidMedia, OSError):
                raise PersonalTurnError("media_unavailable") from None
            workspace = replace(workspace, media=staged)
        if stop.is_set():
            raise PersonalTurnError("turn_stop_before_start")
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise PersonalTurnError("rpc_deadline")
        clock = SystemClock()
        cutoff = clock.monotonic_ns() + int(min(remaining, 10) * 1_000_000_000)
        descriptor = os.open(
            workspace.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        try:
            launch = build_launch(verified, home, root, workspace)
            operation = new_operation_id()
            if closure is not None:
                closure.request_launch()
            gate = start_gated(
                launch,
                operation,
                descriptor,
                cutoff,
                clock,
                stdio_limit=FRAME_BYTES,
                separate_stdin=separate_stdin,
            )
        finally:
            os.close(descriptor)
        yield gate, home, root, workspace
    except _ShutdownUnconfirmed:
        root = None
        raise
    except (OSError, ChannelError, ProcessError, FilesystemError, ValidationError):
        harness = profile.split("/")[0].removeprefix(".") if profile else "team"
        raise PersonalTurnError(f"{harness}_process_unavailable") from None
    finally:
        try:
            if closure is not None and closure.awaiting_launch:
                await joined(
                    asyncio.to_thread(closure.not_started, SystemClock().now())
                )
        except (OSError, FilesystemError, ValidationError):
            raise PersonalTurnError("registry_unavailable") from None
        finally:
            if root is not None:
                try:
                    await joined(asyncio.to_thread(shutil.rmtree, root))
                except OSError:
                    raise PersonalTurnError("cleanup_failed") from None


async def run_personal_turn(
    *,
    executable: Path,
    prompt: str,
    output_schema: JsonObject,
    sink: EventSink,
    deadline: float,
    stop: asyncio.Event,
    closure: PersonalClosure | None = None,
    worktree: AgentWorkspace | None = None,
    search_path: str = os.defpath,
    options: HarnessOptions = DEFAULT_OPTIONS,
) -> ChatGPTTurn:
    async with personal_process(
        executable=executable,
        profile=".codex",
        build_launch=partial(personal_launch, settings=options),
        deadline=deadline,
        stop=stop,
        closure=closure,
        worktree=worktree,
        search_path=search_path,
    ) as (gate, home, root, workspace):
        return await run_gated_chatgpt_turn(
            gate,
            home=home,
            workspace=replace(
                workspace, disabled_features=_disabled(options, workspace)
            ),
            scratch=root / "scratch",
            no_tools=options.tools is False,
            requested_effort=None if options.effort is MISSING else options.effort,
            prompt=prompt,
            output_schema=output_schema,
            sink=sink,
            deadline=deadline,
            stop=stop,
            closure=closure,
        )
