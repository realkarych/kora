import asyncio
import hashlib
import json
import math
import os
import shutil
import signal
import stat
import sys
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from itertools import count
from pathlib import Path
from typing import TypeVar

from pydantic import ValidationError

from kora.ir.json import JsonObject
from kora.plugins.harness.codex.app_server_errors import NativeErrorRefused
from kora.plugins.harness.codex.app_server_messages import MessageRefused
from kora.plugins.harness.codex.app_server_output import OutputRefused
from kora.plugins.harness.codex.app_server_rpc import AppServerRpc, RpcError
from kora.plugins.harness.codex.app_server_session import SessionRefused
from kora.plugins.harness.codex.app_server_startup import StartupError
from kora.plugins.harness.codex.app_server_tools import ToolRefused
from kora.plugins.harness.codex.app_server_turn import TurnError
from kora.plugins.harness.codex.app_server_usage import UsageError
from kora.plugins.harness.codex.chatgpt import (
    DISABLED_FEATURES,
    ChatGPTRefused,
    ChatGPTTurn,
    StartThread,
    run_chatgpt_turn,
    start_text_thread,
)
from kora.plugins.harness.codex.personal_closure import CodexClosure, PersonalClosure
from kora.plugins.harness.codex.usage_events import UsageEventRefused, UsageStamp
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


class PersonalTurnError(Exception):
    pass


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


def _command(executable: Path, root: Path) -> list[str]:
    options = [
        'model_provider="openai"',
        'web_search="disabled"',
        'sandbox_mode="read-only"',
        'approval_policy="on-request"',
        "project_doc_max_bytes=0",
        "include_environment_context=false",
        "include_apps_instructions=false",
        "skills.include_instructions=false",
        "skills.bundled.enabled=false",
        "analytics.enabled=false",
        'model_reasoning_effort="low"',
        "notify=[]",
        'history.persistence="none"',
        'shell_environment_policy.inherit="none"',
        "log_dir=" + json.dumps(str(root)),
    ]
    return [
        str(executable),
        "app-server",
        "--listen",
        "stdio://",
        "--strict-config",
        *(arg for value in options for arg in ("-c", value)),
        *(arg for feature in DISABLED_FEATURES for arg in ("--disable", feature)),
    ]


def personal_launch(executable: Path, home: Path, root: Path) -> ProcessLaunch:
    return app_server_launch(
        executable,
        home,
        root,
        argv=tuple(_command(executable, root)),
        search_path="/usr/bin:/bin",
        scratch=root,
    )


def shell_environment(search_path: str, scratch: Path) -> dict[str, str]:
    return {
        "PATH": search_path,
        "HOME": str(scratch),
        "SHELL": "/bin/bash",
        "TMPDIR": str(scratch),
    }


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
    if code:
        raise PersonalTurnError("server_failed")


async def run_gated_chatgpt_turn(
    gate: GatedProcess,
    *,
    home: Path,
    workspace: Path,
    prompt: str,
    output_schema: JsonObject,
    sink: EventSink,
    deadline: float,
    stop: asyncio.Event,
    closure: PersonalClosure | None = None,
    start_thread: StartThread = start_text_thread,
    max_messages: int = 2048,
) -> ChatGPTTurn:
    loop = asyncio.get_running_loop()
    clock = SystemClock()
    registered = None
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
            max_messages=max_messages,
        )
        stamps = count(1)

        def stamp() -> UsageStamp:
            n = next(stamps)
            return UsageStamp(f"subscription-{n}", n)

        return await run_chatgpt_turn(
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
            start_thread=start_thread,
        )
    finally:
        await joined(finish_gate(gate, clock, registered))


@asynccontextmanager
async def personal_process(
    *,
    executable: Path,
    profile: str,
    copy: Callable[[Path, Path], Path],
    build_launch: Callable[[Path, Path, Path], ProcessLaunch],
    deadline: float,
    stop: asyncio.Event,
    closure: PersonalClosure | None,
    worktree: Path | None = None,
) -> AsyncGenerator[tuple[GatedProcess, Path, Path]]:
    root = None
    try:
        if closure is not None:
            try:
                await joined(asyncio.to_thread(closure.reserve))
            except (OSError, FilesystemError, ValidationError):
                closure = None
                raise PersonalTurnError("registry_unavailable") from None
        if stop.is_set():
            raise PersonalTurnError("turn_stop_before_start")
        if not math.isfinite(deadline) or deadline <= asyncio.get_running_loop().time():
            raise PersonalTurnError("rpc_deadline")
        if sys.platform != "darwin":
            raise PersonalTurnError("requires_macos")
        try:
            home = (Path.home() / profile).resolve(strict=True)
        except (RuntimeError, OSError):
            raise PersonalTurnError("chatgpt_login_required") from None
        if not home.is_dir():
            raise PersonalTurnError("chatgpt_login_required")
        root = Path(tempfile.mkdtemp(prefix="kora-personal-")).resolve()
        verified = await joined(asyncio.to_thread(copy, executable, root))
        workspace = worktree
        if workspace is None:
            workspace = root / "workspace"
            workspace.mkdir(mode=0o700)
        if stop.is_set():
            raise PersonalTurnError("turn_stop_before_start")
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise PersonalTurnError("rpc_deadline")
        clock = SystemClock()
        cutoff = clock.monotonic_ns() + int(min(remaining, 10) * 1_000_000_000)
        descriptor = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            launch = build_launch(verified, home, root)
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
            )
        finally:
            os.close(descriptor)
        yield gate, home, workspace
    except _ShutdownUnconfirmed:
        root = None
        raise
    except (OSError, ChannelError, ProcessError, FilesystemError, ValidationError):
        raise PersonalTurnError(
            "codex_process_unavailable"
            if profile == ".codex"
            else "pi_process_unavailable"
        ) from None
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
) -> ChatGPTTurn:
    try:
        async with personal_process(
            executable=executable,
            profile=".codex",
            copy=verified_copy,
            build_launch=personal_launch,
            deadline=deadline,
            stop=stop,
            closure=closure,
        ) as (gate, home, workspace):
            return await run_gated_chatgpt_turn(
                gate,
                home=home,
                workspace=workspace,
                prompt=prompt,
                output_schema=output_schema,
                sink=sink,
                deadline=deadline,
                stop=stop,
                closure=closure,
            )
    except TURN_FAILURES as error:
        raise PersonalTurnError(error.reason.value) from None
