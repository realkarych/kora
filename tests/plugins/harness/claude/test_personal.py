import asyncio
import base64
import json
import os
import pwd
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from kora.cli.first_use import VERSIONS
from kora.ir.json import JsonObject
from kora.plugins.harness.claude.personal import (
    claude_input,
    claude_launch,
    run_claude_turn,
    run_gated_claude_turn,
    verified_claude_copy,
)
from kora.plugins.harness.claude.personal_stream import (
    CLAUDE_VERSION,
    MODEL,
    ClaudeUsageSink,
    read_claude_turn,
)
from kora.plugins.harness.codex.personal import FRAME_BYTES, PersonalTurnError
from kora.plugins.harness.codex.personal_result import PersonalResultError
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.evidence import (
    EvidenceScope,
    NormalCompletionQuiescence,
    TerminationReceipt,
)
from tests.plugins.harness.claude.personal_peer import claude_peer
from tests.plugins.harness.codex.test_personal import local_closure
from tests.plugins.vcs.test_personal_worktree import SCREEN

SCHEMA: JsonObject = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
    "additionalProperties": False,
}
ANSWER = '{"summary":"done"}'


def test_launch_uses_explicit_native_profile_and_opt_in_mcp(tmp_path: Path) -> None:
    home = tmp_path / ".claude"
    home.mkdir()
    config = home / "mcp.json"
    config.write_text('{"mcpServers":{}}')
    config.chmod(0o644)
    binary = tmp_path / "claude"
    workspace = AgentWorkspace.scratch(tmp_path / "workspace", "/bin")

    default = claude_launch(binary, home, tmp_path, workspace, output_schema=SCHEMA)
    team = claude_launch(
        binary, home, tmp_path, workspace, output_schema=SCHEMA, team=True
    )
    granted = claude_launch(
        binary, home, tmp_path, replace(workspace, mcp=True), output_schema=SCHEMA
    )

    assert VERSIONS["claude"] == CLAUDE_VERSION
    environment = {item.name: item.value for item in default.environment}
    assert environment["HOME"] == str(tmp_path)
    assert environment["USER"] == pwd.getpwuid(os.getuid()).pw_name
    assert "USER" not in {item.name for item in team.environment}
    assert "--strict-mcp-config" in default.argv
    assert "--mcp-config" not in default.argv
    assert granted.argv == (*default.argv, "--mcp-config", str(config))
    assert (
        default.argv[default.argv.index("--permission-mode") + 1] == "bypassPermissions"
    )
    assert "--model" not in default.argv
    assert "--effort" not in default.argv
    assert default.argv[default.argv.index("--setting-sources") + 1] == "user"
    assert json.loads(default.argv[default.argv.index("--settings") + 1]) == {
        "disableAllHooks": True
    }
    assert "--no-session-persistence" in default.argv
    assert {item.name for item in default.environment}.isdisjoint(
        {"KORA_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR"}
    )


@pytest.mark.parametrize("unsafe", ["writable", "link"])
def test_mcp_rejects_unsafe_profile_files(tmp_path: Path, unsafe: str) -> None:
    config = tmp_path / "mcp.json"
    config.write_text("{}")
    config.chmod(0o666)
    if unsafe == "link":
        config.rename(tmp_path / "target")
        config.symlink_to(tmp_path / "target")
    workspace = AgentWorkspace(tmp_path, (), (), "/bin", True)

    with pytest.raises(PersonalTurnError, match="claude_mcp_configuration"):
        claude_launch(
            tmp_path / "claude", tmp_path, tmp_path, workspace, output_schema=SCHEMA
        )

    assert config.read_text() == "{}"


def test_verified_claude_copy_rejects_wrong_binary(tmp_path: Path) -> None:
    source = tmp_path / "wrapper"
    source.write_text("exit 0")
    source.chmod(0o700)

    with pytest.raises(PersonalTurnError, match="binary_mismatch"):
        verified_claude_copy(source, tmp_path)

    assert not os.access(tmp_path / "claude", os.X_OK)


def test_claude_sends_checked_attachments_in_stdin(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    skill = root / "SKILL.md"
    skill.write_text("Check the screenshot.")
    image = root / "screen.png"
    image.write_bytes(SCREEN.read_bytes())
    workspace = AgentWorkspace(root, (image,), (skill,), "/bin", False)

    message = json.loads(claude_input("review", workspace))

    assert message["message"]["content"] == [
        {"type": "text", "text": "review"},
        {"type": "text", "text": "Skill SKILL.md\nCheck the screenshot."},
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": base64.b64encode(SCREEN.read_bytes()).decode("ascii"),
            },
        },
    ]


@pytest.mark.parametrize("attachment", ["skill", "image"])
def test_checkout_rejects_external_attachments(tmp_path: Path, attachment: str) -> None:
    root = tmp_path.resolve() / "work"
    root.mkdir()
    skill = root.parent / "SKILL.md"
    skill.write_text("Private instructions")
    workspace = AgentWorkspace(
        root,
        (SCREEN.resolve(),) if attachment == "image" else (),
        (skill,) if attachment == "skill" else (),
        "/bin",
        False,
    )

    with pytest.raises(PersonalTurnError, match="invalid_attachment") as failure:
        claude_input("review", workspace)

    assert str(root.parent) not in str(failure.value)


@pytest.mark.parametrize("fault", ["outside", "symlink", "oversized", "invalid"])
def test_invalid_skill_is_refused_before_dispatch(tmp_path: Path, fault: str) -> None:
    root = tmp_path.resolve() / "work"
    root.mkdir()
    outside = root.parent / "SKILL.md"
    outside.write_text("private")
    path = root / "SKILL.md"
    if fault == "outside":
        path = root / ".." / "SKILL.md"
    elif fault == "symlink":
        path.symlink_to(outside)
    else:
        path.write_bytes(b"x" * 262145 if fault == "oversized" else b"\xff")
    workspace = AgentWorkspace(root, (), (path,), "/bin", False)

    with pytest.raises(PersonalTurnError, match="invalid_attachment") as failure:
        claude_input("private", workspace)

    assert "private" not in str(failure.value)


@pytest.mark.asyncio
async def test_pre_stopped_claude_turn_has_no_process(tmp_path: Path) -> None:
    stop = asyncio.Event()
    stop.set()
    closure = local_closure(tmp_path.resolve())

    with pytest.raises(PersonalTurnError, match="turn_stop_before_start"):
        await run_claude_turn(
            executable=tmp_path / "absent",
            prompt="private",
            output_schema=SCHEMA,
            sink=ClaudeUsageSink(),
            deadline=asyncio.get_running_loop().time() + 10,
            stop=stop,
            closure=closure,
        )

    assert closure.evidence is not None
    assert closure.evidence.runtime is not None
    assert closure.evidence.runtime.scope == EvidenceScope.NO_RUNNER_STARTED


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["complete", "cancel", "stop", "fail"])
async def test_claude_closes_the_original_process_group(
    tmp_path: Path, mode: str
) -> None:
    observed = asyncio.Event()

    class Sink(ClaudeUsageSink):
        def emit(self, kind: str, data: JsonObject) -> None:
            super().emit(kind, data)
            observed.set()

    root = tmp_path.resolve()
    workspace = AgentWorkspace.scratch(root / "scratch", "/bin")
    closure = local_closure(root)
    sink = Sink()
    stop = asyncio.Event()
    gate = claude_peer(
        root,
        workspace,
        prompt="private",
        schema=SCHEMA,
        answer=ANSWER,
        mode="block" if mode in ("stop", "cancel") else mode,
    )
    task = asyncio.create_task(
        run_gated_claude_turn(
            gate,
            workspace=workspace,
            prompt="private",
            output_schema=SCHEMA,
            sink=sink,
            stop=stop,
            deadline=asyncio.get_running_loop().time() + 15,
            closure=closure,
        )
    )

    try:
        await asyncio.wait_for(observed.wait(), timeout=10)
        if mode == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif mode == "stop":
            stop.set()
            with pytest.raises(PersonalTurnError, match="turn_stop"):
                await task
        elif mode == "fail":
            with pytest.raises(PersonalTurnError, match="server_failed"):
                await task
        else:
            result = await task
            assert result.output is not None
            assert result.output.value == {"summary": "done"}
            assert result.output.source == "structured_output"
            assert result.turns == 2
            (usage,) = result.usage
            assert usage.model == MODEL
            assert usage.billing_class == "subscription"
            assert usage.reported_usd is not None
            assert Decimal(usage.reported_usd) == Decimal("0.00125")
            assert (
                usage.input_tokens,
                usage.cached_input_tokens,
                usage.cache_creation_tokens,
                usage.output_tokens,
                usage.reasoning_tokens,
            ) == (50, 20, 30, 10, 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert gate.closed
    assert gate.returncode is not None
    assert closure.evidence is not None
    if mode in ("cancel", "stop"):
        assert isinstance(closure.evidence.runtime, TerminationReceipt)
    else:
        assert isinstance(closure.evidence.runtime, NormalCompletionQuiescence)
    assert closure.evidence.runtime.scope == EvidenceScope.LEADER_GROUP
    assert sink.ledger.rows()[0].input_tokens == 50


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "api",
        "mcp",
        "usage",
        "mismatch",
        "session",
        "denied",
        "trailing",
        "schema",
        "retries",
    ],
)
async def test_invalid_claude_session_cannot_publish(tmp_path: Path, mode: str) -> None:
    root = tmp_path.resolve()
    workspace = AgentWorkspace.scratch(root / "scratch", "/bin")
    gate = claude_peer(
        root,
        workspace,
        prompt="private",
        schema=SCHEMA,
        answer='{"summary":42}' if mode == "schema" else ANSWER,
        mode=mode,
    )
    expected = (
        PersonalResultError
        if mode in ("schema", "mismatch", "retries")
        else PersonalTurnError
    )

    with pytest.raises(expected) as failure:
        await run_gated_claude_turn(
            gate,
            workspace=workspace,
            prompt="private",
            output_schema=SCHEMA,
            sink=ClaudeUsageSink(),
            stop=asyncio.Event(),
            deadline=asyncio.get_running_loop().time() + 10,
        )

    assert "private" not in str(failure.value)
    assert gate.closed
    assert gate.returncode is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, 10, FRAME_BYTES + 1])
async def test_claude_rejects_truncated_and_oversized_lines(
    tmp_path: Path, size: int
) -> None:
    reader = asyncio.StreamReader(limit=FRAME_BYTES)
    reader.feed_data(b"x" * size + b"\n")
    reader.feed_eof()
    workspace = AgentWorkspace.scratch(tmp_path / "scratch", "/bin")
    sink = ClaudeUsageSink()

    with pytest.raises(PersonalTurnError, match="claude_invalid_stream"):
        await read_claude_turn(reader, sink, SCHEMA, workspace)

    assert not sink.ledger.rows()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["connected", "project", "unannounced"])
async def test_claude_mcp_uses_only_explicitly_loaded_tools(
    tmp_path: Path, mode: str
) -> None:
    root = tmp_path.resolve()
    home = root / ".claude"
    home.mkdir()
    config = home / "mcp.json"
    config.write_text('{"mcpServers":{"offline":{"command":"offline"}}}')
    config.chmod(0o644)
    workspace = replace(AgentWorkspace.scratch(root / "scratch", "/bin"), mcp=True)
    gate = claude_peer(
        root, workspace, prompt="private", schema=SCHEMA, answer=ANSWER, mode=mode
    )
    operation = run_gated_claude_turn(
        gate,
        workspace=workspace,
        prompt="private",
        output_schema=SCHEMA,
        sink=ClaudeUsageSink(),
        stop=asyncio.Event(),
        deadline=asyncio.get_running_loop().time() + 10,
    )

    if mode == "connected":
        result = await operation
        assert result.output is not None
        assert result.output.value == {"summary": "done"}
    else:
        with pytest.raises(PersonalTurnError, match="claude_invalid_stream"):
            await operation

    assert gate.closed
    assert gate.returncode is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("api_error", "claude_api_error"),
        ("login", "claude_authentication_failed"),
        ("login_result", "claude_authentication_failed"),
        ("login_result_no_terminal_reason", "claude_authentication_failed"),
        ("invalid_api_key", "claude_authentication_failed"),
        ("oauth_expired", "claude_authentication_failed"),
        ("embedded_login", "claude_authentication_failed"),
        ("unauthorized", "claude_authentication_failed"),
        ("auth_code", "claude_authentication_failed"),
        ("team_login", "claude_api_error"),
        ("team_valid", "claude_api_error"),
        ("team_version", "claude_invalid_stream"),
        ("team_model", "claude_invalid_stream"),
        ("team_plugins", "claude_invalid_stream"),
        ("status", "claude_api_error"),
        ("success", "claude_invalid_stream"),
        ("false_with_status", "claude_invalid_stream"),
        ("no_signal", "claude_invalid_stream"),
        ("bad_status", "claude_invalid_stream"),
        ("tool_use", "claude_invalid_stream"),
        ("session", "claude_invalid_stream"),
        ("trailing", "claude_invalid_stream"),
        ("repeated", "claude_invalid_stream"),
    ],
)
async def test_synthetic_assistant_requires_a_terminal_api_error(
    tmp_path: Path, change: str, expected: str
) -> None:
    workspace = AgentWorkspace.scratch(tmp_path / "scratch", "/bin")
    sink = ClaudeUsageSink()
    init: JsonObject = {
        "type": "system",
        "subtype": "init",
        "session_id": "session",
        "claude_code_version": "2.1.302",
        "model": MODEL,
        "apiKeySource": "none",
        "permissionMode": "dontAsk",
        "cwd": str(workspace.root),
        "tools": ["StructuredOutput"],
        "plugins": [
            {"name": "cc-plugin-agents-md", "path": "builtin"},
            {"name": "cc-plugin-plugin-authoring", "path": "builtin"},
        ],
        "mcp_servers": [],
    }
    message: JsonObject = {
        "role": "assistant",
        "model": "<synthetic>",
        "content": [{"type": "text", "text": "private provider error"}],
    }
    result: JsonObject = {
        "type": "result",
        "session_id": "session",
        "subtype": "success",
        "terminal_reason": "api_error",
        "is_error": True,
        "modelUsage": {},
        "permission_denials": [],
    }
    team = change.startswith("team_")
    if team:
        init["apiKeySource"] = "ANTHROPIC_API_KEY"
    if change in ("login", "team_login"):
        message["content"] = [
            {"type": "text", "text": "Not logged in · Please run /login"}
        ]
    elif change == "invalid_api_key":
        message["content"] = [
            {"type": "text", "text": "Invalid API key · Fix external API key"}
        ]
    elif change == "oauth_expired":
        message["content"] = [
            {"type": "text", "text": "OAuth token has expired. Refresh required."}
        ]
    elif change == "embedded_login":
        message["content"] = [
            {"type": "text", "text": "API Error: 401 · Please run /login"}
        ]
    elif change == "unauthorized":
        result["api_error_status"] = 401
    elif change == "team_version":
        init["claude_code_version"] = "9.8.7"
    elif change == "team_model":
        init["model"] = "custom-model"
    elif change == "team_plugins":
        init["plugins"] = [{"name": "custom", "path": "builtin"}]
    elif change == "success":
        result.update(is_error=False, terminal_reason="completed")
    elif change == "false_with_status":
        result.update(is_error=False, api_error_status=429)
    elif change in ("status", "no_signal", "bad_status"):
        del result["terminal_reason"]
        if change != "no_signal":
            result["api_error_status"] = 429 if change == "status" else True
    elif change == "tool_use":
        message["content"] = [
            {"type": "text", "text": "private provider error"},
            {"type": "tool_use", "name": "StructuredOutput", "id": "call", "input": {}},
        ]
    elif change == "session":
        result["session_id"] = "other"
    events: list[JsonObject] = [
        {"type": "system", "subtype": "ui_invalidate"},
        init,
        {"type": "assistant", "session_id": "session", "message": message},
        result,
    ]
    if change == "auth_code":
        events[2]["error"] = "authentication_failed"
    elif change in ("login_result", "login_result_no_terminal_reason"):
        del events[2]
        result["result"] = "Not logged in · Please run /login"
        if change == "login_result_no_terminal_reason":
            del result["terminal_reason"]
    if change == "trailing":
        events.append(result)
    elif change == "repeated":
        events.insert(3, events[2])
    reader = asyncio.StreamReader(limit=FRAME_BYTES)
    for event in events:
        reader.feed_data(json.dumps(event).encode() + b"\n")
    reader.feed_eof()

    with pytest.raises(PersonalTurnError) as failure:
        await read_claude_turn(
            reader, sink, SCHEMA, workspace, read_only=True, team=team
        )

    assert failure.value.args == (expected,)
    assert not sink.ledger.rows()


@pytest.mark.asyncio
@pytest.mark.parametrize("team", [False, True])
async def test_plain_sign_in_refusal_before_init_is_private(
    tmp_path: Path, team: bool
) -> None:
    workspace = AgentWorkspace.scratch(tmp_path / "scratch", "/bin")
    sink = ClaudeUsageSink()
    reader = asyncio.StreamReader(limit=FRAME_BYTES)
    reader.feed_data(b"Not logged in. Please run /login private-value\n")
    reader.feed_eof()

    with pytest.raises(PersonalTurnError) as failure:
        await read_claude_turn(reader, sink, SCHEMA, workspace, team=team)

    expected = "claude_invalid_stream" if team else "claude_authentication_failed"
    assert failure.value.args == (expected,)
    assert not sink.ledger.rows()


@pytest.mark.asyncio
async def test_structured_output_retry_with_login_phrase_keeps_usage_and_result_error(
    tmp_path: Path,
) -> None:
    workspace = AgentWorkspace.scratch(tmp_path / "scratch", "/bin")
    sink = ClaudeUsageSink()
    events: list[JsonObject] = [
        {
            "type": "system",
            "subtype": "init",
            "session_id": "session",
            "claude_code_version": CLAUDE_VERSION,
            "model": MODEL,
            "apiKeySource": "none",
            "permissionMode": "dontAsk",
            "cwd": str(workspace.root),
            "tools": ["StructuredOutput"],
            "mcp_servers": [],
        },
        {
            "type": "assistant",
            "session_id": "session",
            "message": {
                "id": "msg_1",
                "role": "assistant",
                "model": MODEL,
                "content": [
                    {
                        "type": "text",
                        "text": "The prompt mentioned: Please run /login",
                    }
                ],
                "usage": {
                    "input_tokens": 5,
                    "output_tokens": 3,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            },
        },
        {
            "type": "result",
            "session_id": "session",
            "subtype": "error_max_structured_output_retries",
            "terminal_reason": "max_turns",
            "is_error": True,
            "num_turns": 2,
            "result": "Failed structured output; answer quoted Please run /login",
            "modelUsage": {
                MODEL: {
                    "inputTokens": 11,
                    "outputTokens": 7,
                    "cacheReadInputTokens": 0,
                    "cacheCreationInputTokens": 0,
                }
            },
            "permission_denials": [],
        },
    ]
    reader = asyncio.StreamReader(limit=FRAME_BYTES)
    for event in events:
        reader.feed_data(json.dumps(event).encode() + b"\n")
    reader.feed_eof()

    with pytest.raises(PersonalResultError):
        await read_claude_turn(
            reader, sink, SCHEMA, workspace, read_only=True, team=False
        )

    rows = sink.ledger.rows()
    assert len(rows) == 1
    assert rows[0].model == MODEL
    assert rows[0].input_tokens == 11
    assert rows[0].output_tokens == 7
    coverage = sink.ledger.coverage(result_seen=True)
    assert not coverage.attribution_gap
    assert not coverage.observation_gap


@pytest.mark.asyncio
async def test_pre_init_json_with_login_phrase_parses_normally(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Please run " / "login"
    root.parent.mkdir()
    workspace = AgentWorkspace.scratch(root, "/bin")
    sink = ClaudeUsageSink()
    events: list[JsonObject] = [
        {
            "type": "system",
            "subtype": "init",
            "session_id": "session",
            "claude_code_version": CLAUDE_VERSION,
            "model": MODEL,
            "apiKeySource": "none",
            "permissionMode": "dontAsk",
            "cwd": str(workspace.root),
            "tools": ["StructuredOutput"],
            "mcp_servers": [],
        },
        {
            "type": "assistant",
            "session_id": "session",
            "message": {
                "id": "msg_1",
                "role": "assistant",
                "model": MODEL,
                "content": [{"type": "text", "text": "done"}],
                "usage": {
                    "input_tokens": 5,
                    "output_tokens": 3,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            },
        },
        {
            "type": "result",
            "session_id": "session",
            "subtype": "success",
            "terminal_reason": "completed",
            "is_error": False,
            "num_turns": 1,
            "structured_output": {"summary": "ok"},
            "modelUsage": {
                MODEL: {
                    "inputTokens": 5,
                    "outputTokens": 3,
                    "cacheReadInputTokens": 0,
                    "cacheCreationInputTokens": 0,
                }
            },
            "permission_denials": [],
        },
    ]
    reader = asyncio.StreamReader(limit=FRAME_BYTES)
    for event in events:
        reader.feed_data(json.dumps(event).encode() + b"\n")
    reader.feed_eof()

    result = await read_claude_turn(
        reader, sink, SCHEMA, workspace, read_only=True, team=False
    )

    assert result.output is not None
    assert result.output.value == {"summary": "ok"}
