import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from itertools import count

from pydantic import ValidationError

from kora.ir.agent_workspace import PERSONAL_HARNESSES, PersonalHarness
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.observability.errors import raise_safe
from kora.plugins.harness.claude.personal import claude_input
from kora.plugins.harness.claude.personal_stream import read_claude_turn
from kora.plugins.harness.codex.app_server_errors import NativeErrorRefused
from kora.plugins.harness.codex.app_server_messages import MessageRefused
from kora.plugins.harness.codex.app_server_output import OutputRefused
from kora.plugins.harness.codex.app_server_rpc import AppServerRpc, RpcError, RpcFailure
from kora.plugins.harness.codex.app_server_session import SessionRefused
from kora.plugins.harness.codex.app_server_startup import StartupError
from kora.plugins.harness.codex.app_server_tools import ToolRefused
from kora.plugins.harness.codex.app_server_turn import TurnError
from kora.plugins.harness.codex.app_server_usage import UsageError
from kora.plugins.harness.codex.chatgpt import ChatGPTRefused
from kora.plugins.harness.codex.personal import FRAME_BYTES, PersonalTurnError, joined
from kora.plugins.harness.codex.personal_result import (
    CodexUsageSink,
    PersonalResultError,
)
from kora.plugins.harness.codex.team import TeamTurnRefused
from kora.plugins.harness.codex.team import team_turn as codex_turn
from kora.plugins.harness.codex.usage_events import UsageEventRefused
from kora.plugins.harness.pi.team import team_turn as pi_turn
from kora.plugins.runtime.docker.profile import (
    CLAUDE_WORKSPACE,
    CODEX_HOME,
    CODEX_PROFILE,
    WORKSPACE,
)
from kora.protocols.harness import SessionResult
from kora.protocols.time import Clock
from kora.runner.process_stdio import StdioReader


class _ClaudeUsage(CodexUsageSink):
    billing = "api_key"
    message = "claude-team-turn"


class DockerSessionError(Exception):
    pass


@dataclass(slots=True, repr=False)
class _CodexReader:
    stream: StdioReader
    consumed: int = 0

    async def read(self, size: int, /) -> bytes:
        chunk = await self.stream.read(size)
        self.consumed += len(chunk)
        return chunk

    async def readline(self) -> bytes:
        line = await self.stream.readline()
        self.consumed += len(line)
        return line


async def _finish_codex(
    rpc: AppServerRpc,
    reader: StdioReader,
    writer: asyncio.StreamWriter,
    deadline: float,
) -> None:
    writer.write_eof()
    try:
        await rpc.receive(deadline=deadline)
    except RpcError as error:
        if (
            error.reason is RpcFailure.DISCONNECTED
            and reader.at_eof()
            and reader.exception() is None
        ):
            return
    raise DockerSessionError()


async def run_team_turn(
    harness: PersonalHarness,
    reader: StdioReader,
    writer: asyncio.StreamWriter,
    *,
    prompt: str,
    schema: JsonObject,
    deadline: float,
    stop: asyncio.Event,
    clock: Clock,
    confirm: Callable[[], bool],
    authorize: Callable[[], Awaitable[None]],
) -> SessionResult:
    loop = asyncio.get_running_loop()
    if (
        harness not in PERSONAL_HARNESSES
        or not math.isfinite(deadline)
        or loop.time() >= deadline
        or stop.is_set()
        or reader.received
        or reader.input_closed
        or writer.is_closing()
        or not writer.can_write_eof()
    ):
        raise DockerSessionError()

    codex_reader = _CodexReader(reader)

    def current() -> bool:
        return (
            not reader.input_closed
            and not writer.is_closing()
            and reader.received == codex_reader.consumed
            and confirm() is True
        )

    async def exchange() -> SessionResult:
        if harness == "claude":
            payload = (
                canonical_bytes(schema) + b"\n" + claude_input(prompt, CLAUDE_WORKSPACE)
            )
            if not current() or stop.is_set() or loop.time() >= deadline:
                raise DockerSessionError()
            await authorize()
            if not current() or stop.is_set() or loop.time() >= deadline:
                raise DockerSessionError()
            writer.write(payload)
            await writer.drain()
            writer.write_eof()
            return await read_claude_turn(
                reader,
                _ClaudeUsage(),
                schema,
                CLAUDE_WORKSPACE,
                team=True,
                read_only=True,
            )
        if harness == "pi":
            return await pi_turn(
                reader,
                writer,
                prompt=prompt,
                schema=schema,
                deadline=deadline,
                stop=stop,
                confirm=current,
                authorize=authorize,
            )
        rpc = AppServerRpc(
            codex_reader,
            writer,
            clock=loop.time,
            next_request_id=count(1).__next__,
            max_frame_bytes=FRAME_BYTES,
            max_messages=2048,
        )
        result = await codex_turn(
            rpc,
            CODEX_PROFILE,
            home=CODEX_HOME,
            workspace=WORKSPACE,
            platform_os="linux",
            prompt=prompt,
            schema=schema,
            deadline=deadline,
            stop=stop,
            clock=clock,
            confirm=current,
            authorize=authorize,
        )
        await _finish_codex(rpc, reader, writer, deadline)
        return result

    work = asyncio.create_task(exchange())
    stopping = asyncio.create_task(stop.wait())
    try:
        async with asyncio.timeout_at(deadline):
            await asyncio.wait((work, stopping), return_when=asyncio.FIRST_COMPLETED)
            if stop.is_set() or not work.done() or loop.time() >= deadline:
                raise DockerSessionError()
            return work.result()
    except (
        OSError,
        ValidationError,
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
        PersonalResultError,
        PersonalTurnError,
        TeamTurnRefused,
    ):
        raise_safe(DockerSessionError())
    finally:
        work.cancel()
        stopping.cancel()
        await joined(asyncio.gather(work, stopping, return_exceptions=True))
