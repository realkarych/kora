import asyncio
from dataclasses import dataclass, field
from typing import Literal

import pytest

from kora.plugins.harness.claude.personal_stream import CLAUDE_VERSION
from kora.plugins.harness.claude.personal_stream import MODEL as CLAUDE_MODEL
from kora.plugins.harness.codex.app_server_rpc import READ_SIZE
from kora.plugins.harness.codex.chatgpt import DISABLED_FEATURES
from kora.plugins.harness.codex.launch_configuration import (
    CODEX_VERSION,
    MODEL_PROVIDER,
    PROVIDER_KEY,
)
from kora.plugins.harness.codex.personal import FRAME_BYTES
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.plugins.runtime.docker.session import DockerSessionError, run_team_turn
from kora.protocols.agent_session_snapshot import checked_structured_output
from kora.protocols.harness import SessionResult
from kora.protocols.time import SystemClock
from kora.runner.process_stdio import StdioReader
from tests.plugins.harness.codex.test_app_server_output import (
    item,
    terminal_frame,
    terminal_params,
)
from tests.plugins.harness.codex.test_app_server_turn import (
    STARTED,
    TURN,
    completed,
    frame,
)
from tests.plugins.harness.codex.test_app_server_usage import FIRST, notice
from tests.plugins.harness.codex.test_chatgpt import reply, request
from tests.plugins.harness.codex.test_selected_startup import THREAD_ID
from tests.plugins.harness.codex.wire_fixture import Wire, future_deadline, wire
from tests.plugins.runtime.docker.claude_peer import claude_reply, claude_request
from tests.team_authorization.test_team_pi import stream

Harness = Literal["codex", "pi", "claude"]
PROMPT = "Classify"
PI_REQUEST = b'Output JSON schema\n{"type":"object"}\n\nClassify'
UNTRUSTED = (
    b'{"harness":"pi","usage":[{"output_tokens":900}],"stop_reason":"completed"}\n'
)


@dataclass
class Turn:
    reader: StdioReader = field(default_factory=lambda: StdioReader(FRAME_BYTES))
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    current: bool = True

    async def authorize(self) -> None:
        assert not self.entered.is_set()
        self.entered.set()
        await self.release.wait()

    def start(
        self, connection: Wire, harness: Harness, *, deadline: float | None = None
    ) -> asyncio.Task[SessionResult]:
        return connection.start(
            run_team_turn(
                harness,
                self.reader,
                connection.writer,
                prompt=PROMPT,
                schema={"type": "object"},
                deadline=future_deadline() if deadline is None else deadline,
                stop=self.stop,
                clock=SystemClock(),
                confirm=lambda: self.current,
                authorize=self.authorize,
            )
        )


async def initialize(connection: Wire, reader: StdioReader, fault: str = "") -> None:
    await request(connection, "initialize")
    reader.feed_data(
        reply(
            1,
            {
                "userAgent": f"kora/{CODEX_VERSION} (test)",
                "platformFamily": "unix",
                "platformOs": "macos" if fault == "platform" else "linux",
                "codexHome": "/other" if fault == "home" else "/work/codex",
            },
        )
    )
    if fault in ("platform", "home"):
        return
    await request(connection, "initialized")
    await request(connection, "account/read")
    reader.feed_data(reply(2, {"requiresOpenaiAuth": False, "account": None}))
    assert (await request(connection, "config/read"))["cwd"] == "/work"
    provider = {
        "base_url": "https://invalid" if fault == "url" else "http://127.0.0.1:8081/v1",
        "env_key": PROVIDER_KEY,
        "wire_api": "responses",
        "requires_openai_auth": False,
        "supports_websockets": False,
    }
    shared = {"model": "gpt-5.4", "modelProvider": MODEL_PROVIDER, "cwd": "/work"}
    config: dict[str, object] = {
        "model": shared["model"],
        "model_provider": MODEL_PROVIDER,
        "model_providers": {MODEL_PROVIDER: provider},
        "features": dict.fromkeys(DISABLED_FEATURES, False),
        "web_search": "disabled",
        "mcp_servers": {},
        "sandbox_mode": "read-only",
        "approval_policy": "on-request",
        "shell_environment_policy": {"inherit": "none"},
        "notify": [],
    }
    reader.feed_data(reply(3, {"config": config}))
    if fault == "url":
        return
    params = await request(connection, "thread/start")
    assert params["cwd"] == "/work"
    assert params["dynamicTools"] == []
    reader.feed_data(
        reply(
            4,
            {
                **shared,
                "approvalPolicy": "on-request",
                "approvalsReviewer": "user",
                "sandbox": {"type": "readOnly", "networkAccess": False},
                "runtimeWorkspaceRoots": [],
                "instructionSources": [],
                "thread": {
                    **shared,
                    "id": THREAD_ID,
                    "ephemeral": True,
                    "environments": [],
                    "cliVersion": CODEX_VERSION,
                    "path": None,
                    "turns": [],
                    "forkedFromId": None,
                    "parentThreadId": None,
                },
            },
        )
    )
    await request(connection, "mcpServerStatus/list")
    status = reply(5, {"data": [], "nextCursor": None})
    if fault == "preloaded":
        status = status[:-1].ljust(READ_SIZE - 1) + b"\n" + codex_reply()
    reader.feed_data(status)


def codex_reply(*, terminal: bytes | None = None) -> bytes:
    usage = notice(FIRST, thread_id=THREAD_ID, turn_id=TURN)
    return (
        reply(6, STARTED)
        + frame({"method": usage.method, "params": usage.params})
        + (terminal or terminal_frame(terminal_params([item()], thread=THREAD_ID)))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
async def test_native_observations_are_projected_on_the_host(harness: Harness) -> None:
    turn = Turn()
    async with wire() as connection:
        task = turn.start(connection, harness)
        if harness == "codex":
            await initialize(connection, turn.reader)
        await turn.entered.wait()

        turn.release.set()
        if harness == "codex":
            params = await request(connection, "turn/start")
            assert params == {
                "threadId": THREAD_ID,
                "input": [{"type": "text", "text": PROMPT}],
                "outputSchema": {"type": "object"},
            }
            turn.reader.feed_data(codex_reply())
            assert await connection.peer_reader.read() == b""
        elif harness == "claude":
            assert await connection.peer_reader.read() == claude_request(
                PROMPT, {"type": "object"}
            )
            turn.reader.feed_data(claude_reply())
        else:
            assert await connection.peer_reader.read() == PI_REQUEST
            turn.reader.feed_data(stream("ok"))
        assert not task.done()
        turn.reader.feed_eof()
        result = await task

        assert result.harness == harness
        expected = {
            "codex": CODEX_VERSION,
            "pi": PI_SUITE_VERSION,
            "claude": CLAUDE_VERSION,
        }[harness]
        assert result.installed_version == expected
        assert checked_structured_output(result).value == {"ok": True}
        assert result.billing_class == "api_key"
        (row,) = result.usage
        assert row.billing_class == "api_key"
        assert row.model == (CLAUDE_MODEL if harness == "claude" else "gpt-5.4")
        assert row.output_tokens == 10
        assert not connection.writer.is_closing()


@pytest.mark.asyncio
async def test_codex_pending_turn_past_the_read_boundary_blocks_dispatch() -> None:
    turn = Turn()
    async with wire() as connection:
        task = turn.start(connection, "codex")
        authorizing = connection.start(turn.entered.wait())

        await initialize(connection, turn.reader, "preloaded")
        await asyncio.wait((task, authorizing), return_when=asyncio.FIRST_COMPLETED)

        assert not turn.entered.is_set()
        with pytest.raises(DockerSessionError):
            await task
        connection.writer.write_eof()
        assert await connection.peer_reader.read() == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["platform", "home", "url"])
async def test_codex_refuses_wrong_linux_profile_before_prompt(fault: str) -> None:
    turn = Turn()
    async with wire() as connection:
        task = turn.start(connection, "codex")

        await initialize(connection, turn.reader, fault)
        with pytest.raises(DockerSessionError):
            await task
        connection.writer.write_eof()

        assert not turn.entered.is_set()
        assert await connection.peer_reader.read() == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
@pytest.mark.parametrize("fault", ["revoked", "stop", "premature", "cancel"])
async def test_dispatch_race_never_releases_prompt(
    harness: Harness, fault: str
) -> None:
    turn = Turn()
    async with wire() as connection:
        task = turn.start(connection, harness)
        if harness == "codex":
            await initialize(connection, turn.reader)
        await turn.entered.wait()

        if fault == "revoked":
            turn.current = False
        elif fault == "stop":
            turn.stop.set()
        elif fault == "premature":
            turn.reader.feed_data(
                {"claude": claude_reply(), "pi": stream("ok"), "codex": codex_reply()}[
                    harness
                ]
            )
        else:
            task.cancel()
        if fault in ("revoked", "premature"):
            turn.release.set()
        error = asyncio.CancelledError if fault == "cancel" else DockerSessionError
        with pytest.raises(error):
            await task
        connection.writer.write_eof()

        assert await connection.peer_reader.read() == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
@pytest.mark.parametrize("fault", ["stopped", "expired", "infinite", "preloaded"])
async def test_no_start_when_ineligible(harness: Harness, fault: str) -> None:
    turn = Turn()
    if fault == "stopped":
        turn.stop.set()
    if fault == "preloaded":
        turn.reader.feed_data(UNTRUSTED)
    deadline = {"expired": 0.0, "infinite": float("inf")}.get(fault)

    async with wire() as connection:
        task = turn.start(connection, harness, deadline=deadline)
        with pytest.raises(DockerSessionError):
            await task
        connection.writer.write_eof()

        assert not turn.entered.is_set()
        assert await connection.peer_reader.read() == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
@pytest.mark.parametrize(
    "fault", ["result", "truncated", "trailing", "tool", "connection", "stop"]
)
async def test_candidate_output_cannot_replace_a_turn(
    harness: Harness, fault: str
) -> None:
    turn = Turn()
    turn.release.set()
    async with wire() as connection:
        task = turn.start(connection, harness)
        if harness == "codex":
            await initialize(connection, turn.reader)
            await request(connection, "turn/start")
            tool = frame({"id": 7, "method": "item/tool/call", "params": {}})
            reply_bytes = codex_reply()
        elif harness == "claude":
            assert await connection.peer_reader.read() == claude_request(
                PROMPT, {"type": "object"}
            )
            tool = claude_reply("tool")
            reply_bytes = claude_reply()
        else:
            assert await connection.peer_reader.read() == PI_REQUEST
            tool = stream("tool")
            reply_bytes = stream("ok")

        if fault == "stop":
            turn.stop.set()
        elif fault == "connection":
            turn.reader.feed_data(reply_bytes)
            turn.reader.set_exception(ConnectionError("private-canary"))
        else:
            turn.reader.feed_data(
                {
                    "result": UNTRUSTED,
                    "truncated": reply_bytes[:-2],
                    "trailing": reply_bytes + UNTRUSTED,
                    "tool": tool,
                }[fault]
            )
            turn.reader.feed_eof()
        with pytest.raises(DockerSessionError) as caught:
            await task

        assert caught.value.__context__ is None
        assert "private-canary" not in str(caught.value)
        assert not connection.writer.is_closing()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
async def test_failed_turn_keeps_native_usage(harness: Harness) -> None:
    turn = Turn()
    turn.release.set()
    async with wire() as connection:
        task = turn.start(connection, harness)
        if harness == "codex":
            await initialize(connection, turn.reader)
            await request(connection, "turn/start")
            terminal = completed(
                thread=THREAD_ID,
                status="failed",
                error={"message": "private-canary", "codexErrorInfo": "unauthorized"},
            )
            payload = codex_reply(terminal=terminal)
        elif harness == "claude":
            assert await connection.peer_reader.read() == claude_request(
                PROMPT, {"type": "object"}
            )
            payload = claude_reply("malformed")
        else:
            assert await connection.peer_reader.read() == PI_REQUEST
            payload = stream("malformed")

        turn.reader.feed_data(payload)
        turn.reader.feed_eof()
        result = await task

        assert result.output is None
        assert result.error_summary is None
        if harness == "codex":
            assert result.error_class == "config_error"
        elif harness == "claude":
            assert result.output_diagnostic == "output_invalid"
        else:
            assert result.output_diagnostic == "output_invalid_json"
        assert result.usage[0].output_tokens == 10
