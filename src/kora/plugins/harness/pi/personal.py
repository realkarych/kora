import asyncio
import os
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.codex.personal import (
    PersonalClosure,
    PersonalTurnError,
    finish_gate,
    joined,
    personal_process,
    verify_binary,
)
from kora.plugins.harness.codex.personal_result import PersonalUsageSink
from kora.plugins.harness.pi.personal_stream import MODEL, read_pi_turn
from kora.protocols.harness import SessionResult
from kora.protocols.lifetime import (
    EnvironmentVariable,
    ProcessDomain,
    ProcessLaunch,
    new_operation_id,
)
from kora.protocols.time import SystemClock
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


def check_profile_file(source: Path, reason: str) -> None:
    info = source.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
    ):
        raise PersonalTurnError(reason)


def profile_launch(
    executable: Path,
    home: Path,
    root: Path,
    *,
    options: tuple[str, ...],
    search_path: str,
) -> ProcessLaunch:
    auth = home / "auth.json"
    check_profile_file(auth, "chatgpt_login_required")
    agent = root / "agent"
    agent.mkdir(mode=0o700)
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
            f"openai-codex/{MODEL}",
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


def pi_launch(executable: Path, home: Path, root: Path) -> ProcessLaunch:
    return profile_launch(
        executable,
        home,
        root,
        search_path="/usr/bin:/bin",
        options=(
            "--no-approve",
            "--no-tools",
            "--no-mcp",
            "--no-extensions",
            "--no-skills",
            "--no-context-files",
            "--no-prompt-templates",
            "--no-themes",
            "--system-prompt",
            "Return one JSON object matching the provided schema. No Markdown.",
        ),
    )


_ReadTurn = Callable[
    [asyncio.StreamReader, PersonalUsageSink], Awaitable[SessionResult]
]


async def _exchange(
    gate: GatedProcess,
    payload: bytes,
    sink: PersonalUsageSink,
    stop: asyncio.Event,
    read_turn: _ReadTurn,
) -> SessionResult:
    if stop.is_set():
        raise PersonalTurnError("turn_stop_before_start")
    await gate.acknowledge()
    reader, writer = gate.borrow_stdio()
    if stop.is_set():
        raise PersonalTurnError("turn_stop_before_start")
    writer.write(payload)
    await writer.drain()
    writer.write_eof()
    return await read_turn(reader, sink)


async def run_gated_pi_turn(
    gate: GatedProcess,
    *,
    prompt: str,
    output_schema: JsonObject,
    sink: PersonalUsageSink,
    deadline: float,
    stop: asyncio.Event,
    closure: PersonalClosure | None = None,
    read_turn: _ReadTurn | None = None,
) -> SessionResult:
    registered = None
    finished = False
    try:
        registration = await gate.prepare()
        if closure is not None:
            registered = closure
            await joined(asyncio.to_thread(closure.register, registration))
        payload = (
            b"Output JSON schema\n"
            + canonical_bytes(output_schema)
            + b"\n\n"
            + prompt.encode()
        )
        async with asyncio.timeout_at(deadline):
            work = asyncio.create_task(
                _exchange(gate, payload, sink, stop, read_turn or read_pi_turn)
            )
            stopping = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait(
                    (work, stopping), return_when=asyncio.FIRST_COMPLETED
                )
                if stop.is_set() or not work.done():
                    raise PersonalTurnError("turn_stopped")
                finished = read_turn is None or work.exception() is None
                return work.result()
            finally:
                work.cancel()
                stopping.cancel()
                await joined(asyncio.gather(work, stopping, return_exceptions=True))
    finally:
        await joined(
            finish_gate(gate, SystemClock(), registered, interrupted=not finished)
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
) -> SessionResult:
    async with personal_process(
        executable=executable,
        profile=".pi/agent",
        copy=verified_pi_copy,
        build_launch=pi_launch,
        deadline=deadline,
        stop=stop,
        closure=closure,
    ) as (gate, _, _):
        return await run_gated_pi_turn(
            gate,
            prompt=prompt,
            output_schema=output_schema,
            sink=sink,
            deadline=deadline,
            stop=stop,
            closure=closure,
        )
