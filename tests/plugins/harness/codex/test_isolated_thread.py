import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kora.conformance.capture import captured
from kora.conformance.common import CONFORMANCE_COMPONENT, utc_now
from kora.ir.node import ErrorClass
from kora.observability import Level, LoggingSettings
from kora.plugins.harness.attempt_trace import HarnessTrace
from kora.plugins.harness.codex.app_server_errors import (
    NativeErrorFailure,
    NativeErrorRefused,
)
from kora.plugins.harness.codex.app_server_messages import (
    MessageFailure,
    MessageRefused,
)
from kora.plugins.harness.codex.app_server_rpc import RpcError, RpcFailure
from kora.plugins.harness.codex.app_server_session import SessionFailure, SessionRefused
from kora.plugins.harness.codex.app_server_turn import TurnError, TurnFailure
from kora.plugins.harness.codex.app_server_usage import UsageError, UsageFailure
from kora.plugins.harness.codex.chatgpt import (
    ChatGPTFailure,
    ChatGPTRefused,
    ChatGPTThread,
    ChatGPTTurn,
    StartupCall,
    run_thread_turn,
    start_isolated_thread,
)
from kora.plugins.harness.codex.personal_result import PersonalUsageSink
from kora.plugins.harness.codex.selected_startup import fields
from kora.plugins.harness.codex.usage_events import UsageStamp
from kora.plugins.harness.trace_capture import TurnCapture, observing
from kora.plugins.harness.video import Frame, VideoInput
from kora.protocols.attempt_trace import TRACE_VERSION
from kora.standalone.trace_capture import capture_for
from tests.plugins.harness.codex.test_app_server_errors import detail
from tests.plugins.harness.codex.test_app_server_errors import notice as error_notice
from tests.plugins.harness.codex.test_app_server_output import (
    SCHEMA,
    terminal_frame,
    terminal_params,
)
from tests.plugins.harness.codex.test_app_server_output import item as agent_item
from tests.plugins.harness.codex.test_app_server_turn import (
    PROMPT,
    STARTED,
    TURN,
    completed,
    frame,
)
from tests.plugins.harness.codex.test_app_server_turn_stop import owned_tasks
from tests.plugins.harness.codex.test_app_server_usage import FIRST
from tests.plugins.harness.codex.test_chatgpt import (
    WORK,
    reply,
    request,
    start_notice,
    start_with_items,
    thread_settings,
)
from tests.plugins.harness.codex.test_coding import (
    ANSWER,
    LOCAL,
    mcp_update,
    observed,
    tokens,
)
from tests.plugins.harness.codex.test_selected_startup import (
    PRIVATE_CANARY,
    THREAD_ID,
    remaining_bytes,
)
from tests.plugins.harness.codex.wire_fixture import Wire, future_deadline, wire
from tests.plugins.harness.test_coding_media import JPEG_FRAME

PREVIOUS = "01000000-0000-7000-a000-000000000123"
FOREIGN = "01000000-0000-7000-a000-000000000456"
EMPTY: dict[str, object] = {"data": [], "nextCursor": None}
IDLE = {"type": "idle"}
ACTIVE: dict[str, object] = {"type": "active", "activeFlags": []}
HISTORY = [
    {"id": "earlier", "status": "completed", "items": [{"type": "commandExecution"}]}
]


async def isolated_request(connection: Wire, *servers: str) -> dict[str, object]:
    params = await request(connection, "thread/start")
    for key in ("baseInstructions", "developerInstructions"):
        value = params.get(key)
        assert isinstance(value, str)
        assert value.strip()
        assert PROMPT not in value
        assert PRIVATE_CANARY not in value
    assert params["isolatedDynamicTools"] is True
    assert params["useSearchMcp"] is False
    assert params == {
        "cwd": str(WORK),
        "ephemeral": True,
        "modelProvider": "openai",
        "isolatedDynamicTools": True,
        "baseInstructions": params["baseInstructions"],
        "developerInstructions": params["developerInstructions"],
        "approvalPolicy": "on-request",
        "approvalsReviewer": "user",
        "sandbox": "read-only",
        "environments": [],
        "runtimeWorkspaceRoots": [],
        "dynamicTools": [],
        "selectedCapabilityRoots": [],
        "useSearchMcp": False,
        "config": {
            "features.apps": False,
            "features.plugins": False,
            "web_search": "disabled",
            **{f"mcp_servers.{name}.enabled": False for name in servers},
        },
    }
    return params


def isolated_response() -> dict[str, object]:
    shared = {"cwd": str(WORK), "modelProvider": "openai", "model": "fixture"}
    return {
        **shared,
        "isolatedDynamicTools": True,
        "instructionSources": [],
        "activePermissionProfile": None,
        "approvalPolicy": "on-request",
        "approvalsReviewer": "user",
        "sandbox": {"type": "readOnly", "networkAccess": False},
        "runtimeWorkspaceRoots": [],
        "thread": {
            **shared,
            "id": THREAD_ID,
            "cliVersion": "0.180.0",
            "ephemeral": True,
            "status": IDLE,
            "environments": [],
            "turns": [],
            "attachedToThreadId": None,
            "forkedFromId": None,
            "parentThreadId": None,
            "path": None,
        },
    }


def thread_started(**changes: object) -> bytes:
    thread = {**fields(isolated_response()["thread"]), **changes}
    return frame({"method": "thread/started", "params": {"thread": thread}})


def thread_status(status: object, thread_id: str = THREAD_ID) -> bytes:
    return frame(
        {
            "method": "thread/status/changed",
            "params": {"threadId": thread_id, "status": status},
        }
    )


async def turn(
    thread: ChatGPTThread, sink: PersonalUsageSink | None = None
) -> ChatGPTTurn:
    return await run_thread_turn(
        thread,
        prompt=PROMPT,
        output_schema=SCHEMA,
        sink=sink if sink is not None else PersonalUsageSink(),
        source_time=lambda: datetime(2026, 12, 31, tzinfo=UTC),
        next_usage_stamp=lambda: UsageStamp("subscription-1", 1),
    )


async def start_and_submit(
    call: StartupCall, *, images: tuple[Path, ...] = (), video: VideoInput | None = None
) -> ChatGPTTurn:
    thread = await start_isolated_thread(
        call, str(WORK), frozenset({"standalone"}), previous_thread_id=PREVIOUS
    )
    return await turn(replace(thread, images=images, video=video))


async def acknowledge(connection: Wire, *servers: str) -> None:
    await isolated_request(connection, *servers)
    await connection.send(reply(1, isolated_response()))
    assert await request(connection, "mcpServerStatus/list") == {
        "threadId": THREAD_ID,
        "limit": 128,
    }


def error_update(*, will_retry: bool) -> bytes:
    notice = error_notice(
        "serverOverloaded", thread_id=THREAD_ID, will_retry=will_retry
    )
    return frame({"method": notice.method, "params": notice.params})


@pytest.mark.asyncio
async def test_isolated_thread_accepts_one_text_turn_without_workspace_access() -> None:
    identity = {"threadId": THREAD_ID, "turnId": TURN, "itemId": "item"}
    started = start_notice(STARTED)
    reasoning = frame(
        {
            "method": "item/reasoning/textDelta",
            "params": {**identity, "delta": "a", "contentIndex": 0},
        }
    )
    text = frame(
        {"method": "item/agentMessage/delta", "params": {**identity, "delta": "b"}}
    )
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        startup = connection.start(start_isolated_thread(call, str(WORK), frozenset()))

        await acknowledge(connection)
        await connection.send(reply(2, EMPTY))
        thread = await startup
        task = connection.start(turn(thread))
        params = await request(connection, "turn/start")
        await connection.send(
            started,
            reasoning,
            reply(3, STARTED),
            error_update(will_retry=True),
            text,
            ANSWER,
        )
        result = await task
        with pytest.raises(SessionRefused) as reused:
            await turn(thread)

        assert params == {
            "threadId": THREAD_ID,
            "input": [{"type": "text", "text": PROMPT}],
            "outputSchema": SCHEMA,
        }
        assert result.result.output
        assert reused.value.reason is SessionFailure.ALREADY_USED
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize("early", [True, False], ids=["before-reply", "inventory"])
@pytest.mark.asyncio
async def test_matching_isolated_thread_notices_allow_one_turn(early: bool) -> None:
    notices = (thread_status(IDLE), thread_started())
    updates = (
        frame({"method": "account/updated", "params": {"authMode": "chatgpt"}}),
        frame({"method": "account/rateLimits/updated", "params": {}}),
        frame({"method": "configWarning", "params": {"summary": "ignored"}}),
        frame({"method": "deprecationNotice", "params": {"summary": "ignored"}}),
        frame({"method": "warning", "params": {"threadId": None, "message": "ok"}}),
        frame(
            {"method": "remoteControl/status/changed", "params": {"status": "disabled"}}
        ),
    )
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call))
        await isolated_request(connection, "standalone")

        await connection.send(
            *updates, *(notices if early else ()), reply(1, isolated_response())
        )
        await request(connection, "mcpServerStatus/list")
        await connection.send(*(notices if not early else ()), reply(2, EMPTY))
        model = await request(connection, "turn/start")
        await connection.send(
            thread_status(ACTIVE),
            start_notice(STARTED),
            reply(3, STARTED),
            *updates,
            thread_status(IDLE),
            ANSWER,
        )
        result = await task

        assert model["threadId"] == THREAD_ID
        assert result.result.output
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("", "isolatedDynamicTools", False),
        ("", "isolatedDynamicTools", 1),
        ("", "approvalPolicy", "never"),
        ("", "approvalsReviewer", "guardian_subagent"),
        ("", "runtimeWorkspaceRoots", [str(WORK)]),
        ("", "instructionSources", [PRIVATE_CANARY]),
        ("", "activePermissionProfile", {"id": PRIVATE_CANARY}),
        ("", "modelProvider", "other"),
        ("", "cwd", "/other"),
        (
            "",
            "sandbox",
            {"type": "readOnly", "networkAccess": False, "writableRoots": [str(WORK)]},
        ),
        ("sandbox", "type", "workspaceWrite"),
        ("sandbox", "networkAccess", True),
        ("sandbox", "networkAccess", 0),
        ("thread", "environments", [LOCAL]),
        ("thread", "turns", [PRIVATE_CANARY]),
        ("thread", "ephemeral", False),
        ("thread", "id", PREVIOUS),
        ("thread", "id", "malformed"),
        ("thread", "model", "other"),
        ("thread", "cwd", "/other"),
        ("thread", "modelProvider", "other"),
        ("thread", "path", PRIVATE_CANARY),
        ("thread", "attachedToThreadId", PREVIOUS),
        ("thread", "parentThreadId", PREVIOUS),
        ("thread", "forkedFromId", PREVIOUS),
    ],
)
@pytest.mark.parametrize("omit", [False, True])
@pytest.mark.asyncio
async def test_incomplete_or_contradictory_acknowledgement_stops_before_content(
    section: str, field: str, value: object, omit: bool
) -> None:
    response = isolated_response()
    target = fields(response[section]) if section else response
    if omit:
        del target[field]
    else:
        target[field] = value
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call))
        await isolated_request(connection, "standalone")

        await connection.send(reply(1, response))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.THREAD
        assert PRIVATE_CANARY not in str(refused.value)
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
async def test_unsupported_isolation_never_retries_with_workspace_defaults() -> None:
    failure = {"code": -32600, "message": PRIVATE_CANARY}
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call))
        await isolated_request(connection, "standalone")

        await connection.send(frame({"id": 1, "error": failure}))
        with pytest.raises(RpcError) as refused:
            await task

        assert refused.value.reason is RpcFailure.REMOTE_ERROR
        assert PRIVATE_CANARY not in str(refused.value)
        assert await remaining_bytes(connection) == b""


def inventory(**server: object) -> dict[str, object]:
    return {"data": [server], "nextCursor": None}


@pytest.mark.parametrize(
    "listing",
    [
        {},
        {"data": []},
        {"data": [], "nextCursor": "next"},
        {"data": None, "nextCursor": None},
        inventory(name="codex_apps", runtimeStatus="connected"),
        inventory(name="standalone", runtimeStatus="starting"),
        inventory(
            name="extension",
            pluginId="fixture@local",
            runtimeStatus="disabled",
            tools={},
        ),
        inventory(
            name="codex_apps",
            runtimeStatus="notStarted",
            tools={"echo": {"name": "echo"}},
        ),
    ],
)
@pytest.mark.asyncio
async def test_isolated_turn_requires_an_empty_complete_inventory(
    listing: dict[str, object],
) -> None:
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call))
        await acknowledge(connection, "standalone")

        await connection.send(reply(2, listing))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""


def reroute(turn_id: str) -> bytes:
    return frame(
        {
            "method": "model/rerouted",
            "params": {
                "threadId": THREAD_ID,
                "turnId": turn_id,
                "fromModel": "fixture",
                "toModel": "next",
            },
        }
    )


def moderation_metadata(**changes: object) -> bytes:
    return frame(
        {
            "method": "turn/moderationMetadata",
            "params": {
                "threadId": THREAD_ID,
                "turnId": TURN,
                "metadata": {"item": PRIVATE_CANARY},
                **changes,
            },
        }
    )


@pytest.mark.parametrize("phase", ["thread", "inventory", "buffered"])
@pytest.mark.parametrize(
    ("update", "failure", "reason"),
    [
        (tokens(FIRST), UsageError, UsageFailure.PREMATURE_SNAPSHOT),
        (
            error_update(will_retry=False),
            NativeErrorRefused,
            NativeErrorFailure.PREMATURE_ERROR,
        ),
        (reroute(TURN), TurnError, TurnFailure.PREMATURE_COMPLETION),
        (moderation_metadata(), ChatGPTRefused, ChatGPTFailure.TOOLS),
        (start_notice(STARTED), TurnError, TurnFailure.PREMATURE_COMPLETION),
        (thread_started(turns=HISTORY), ChatGPTRefused, ChatGPTFailure.THREAD),
        (
            thread_started(attachedToThreadId=PREVIOUS),
            ChatGPTRefused,
            ChatGPTFailure.THREAD,
        ),
        (thread_started(id=FOREIGN), ChatGPTRefused, ChatGPTFailure.THREAD),
        (thread_started(id=PREVIOUS), ChatGPTRefused, ChatGPTFailure.THREAD),
        (thread_started(status=ACTIVE), ChatGPTRefused, ChatGPTFailure.THREAD),
        (thread_started(sessionId=PREVIOUS), ChatGPTRefused, ChatGPTFailure.THREAD),
        (thread_started(preview=PRIVATE_CANARY), ChatGPTRefused, ChatGPTFailure.THREAD),
        (thread_started(environments=[LOCAL]), ChatGPTRefused, ChatGPTFailure.THREAD),
        (thread_started(ephemeral=False), ChatGPTRefused, ChatGPTFailure.THREAD),
        (thread_started(modelProvider="other"), ChatGPTRefused, ChatGPTFailure.THREAD),
        (thread_started(model="other"), ChatGPTRefused, ChatGPTFailure.THREAD),
        (thread_started(cwd="/other"), ChatGPTRefused, ChatGPTFailure.THREAD),
        (thread_status(IDLE, FOREIGN), ChatGPTRefused, ChatGPTFailure.THREAD),
        (thread_status(ACTIVE), ChatGPTRefused, ChatGPTFailure.THREAD),
    ],
    ids=[
        "usage",
        "error",
        "reroute",
        "moderation",
        "turn",
        "history",
        "attached",
        "foreign",
        "inspection",
        "active",
        "session",
        "preview",
        "environment",
        "persistent",
        "provider",
        "model",
        "cwd",
        "foreign-status",
        "active-status",
    ],
)
@pytest.mark.asyncio
async def test_existing_turn_evidence_blocks_isolated_inputs(
    tmp_path: Path,
    phase: str,
    update: bytes,
    failure: type[UsageError | NativeErrorRefused | TurnError | ChatGPTRefused],
    reason: UsageFailure | NativeErrorFailure | TurnFailure | ChatGPTFailure,
) -> None:
    video = VideoInput("native", "video-understanding")
    images = video.prepare((Frame(0, JPEG_FRAME),), tmp_path)
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call, images=images, video=video))
        if phase == "thread":
            await isolated_request(connection, "standalone")
            response = reply(1, isolated_response())
        else:
            await acknowledge(connection, "standalone")
            response = reply(2, EMPTY)
        sequence = (response, update) if phase == "buffered" else (update, response)

        await connection.send(*sequence)
        connection.peer_writer.write_eof()
        with pytest.raises(failure) as refused:
            await task

        assert refused.value.reason is reason
        assert not video.delivered
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize("extra_block", [False, True], ids=["direct", "after-idle"])
@pytest.mark.asyncio
async def test_isolated_inventory_at_read_boundary_never_dispatches_stale_inputs(
    tmp_path: Path, extra_block: bool
) -> None:
    video = VideoInput("native", "video-understanding")
    images = video.prepare((Frame(0, JPEG_FRAME),), tmp_path)
    listing = reply(2, EMPTY).rjust(8192)
    idle = thread_status(IDLE).rjust(8192) if extra_block else b""
    history = thread_started(turns=HISTORY)
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call, images=images, video=video))
        await acknowledge(connection, "standalone")

        connection.reader.feed_data(listing + idle + history)
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert await remaining_bytes(connection) == b""
        assert refused.value.reason is ChatGPTFailure.THREAD
        assert not video.delivered
        assert not owned_tasks()


async def isolated_turn(
    sink: PersonalUsageSink, *sequence: bytes, terminal: bytes = ANSWER
) -> ChatGPTTurn:
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        startup = connection.start(start_isolated_thread(call, str(WORK), frozenset()))
        await acknowledge(connection)
        await connection.send(reply(2, EMPTY))
        task = connection.start(turn(await startup, sink))
        await request(connection, "turn/start")
        await connection.send(*sequence, terminal)
        return await task


@pytest.mark.parametrize("early", [True, False], ids=["before-reply", "after-reply"])
@pytest.mark.asyncio
async def test_isolated_moderation_metadata_stays_out_of_traces_and_diagnostics(
    early: bool,
) -> None:
    frames: list[bytes] = []

    class RecordingCapture(TurnCapture):
        def feed(self, data: bytes, *, attached: bool) -> None:
            frames.append(data)
            super().feed(data, attached=attached)

    capture = RecordingCapture(
        lambda thread, turn: HarnessTrace("codex", thread_id=thread, turn_id=turn),
        attached=False,
    )
    notices = (
        moderation_metadata(),
        moderation_metadata(metadata=[PRIVATE_CANARY]),
        moderation_metadata(metadata=PRIVATE_CANARY),
        moderation_metadata(metadata=False),
        moderation_metadata(metadata=0),
        moderation_metadata(metadata=None),
    )
    ack = reply(3, STARTED)
    sequence = (*notices, ack) if early else (ack, *notices)
    sink = PersonalUsageSink()

    with (
        captured(
            CONFORMANCE_COMPONENT,
            LoggingSettings(level=Level.DEBUG),
            "isolated",
            utc_now,
        ) as diagnostics,
        observing(capture),
    ):
        result = await isolated_turn(sink, *sequence)
        trace = capture.finish()

    assert result.result.output
    assert frames == [ANSWER.removesuffix(b"\n")]
    assert trace is not None
    assert not trace.summary.gaps_detected
    assert len(trace.candidates) == 1
    assert PRIVATE_CANARY.encode() not in trace.payload
    assert PRIVATE_CANARY.encode() not in diagnostics.reader.data


@pytest.mark.asyncio
async def test_isolated_moderation_metadata_preserves_provider_failure() -> None:
    sink = PersonalUsageSink()
    notice = moderation_metadata(metadata={"status": "completed"})
    failure = completed(thread=THREAD_ID, status="failed", error=detail("unauthorized"))

    turn = await isolated_turn(sink, reply(3, STARTED), notice, terminal=failure)

    assert turn.result.data.subtype == "codex_failed"
    assert turn.result.failure_class is ErrorClass.CONFIG_ERROR
    assert turn.result.output is None


@pytest.mark.parametrize("early", [True, False], ids=["before-reply", "after-reply"])
@pytest.mark.parametrize(
    "notice",
    [
        frame(
            {
                "method": "turn/moderationMetadata",
                "params": {"threadId": THREAD_ID, "turnId": TURN},
            }
        ),
        moderation_metadata(item={}),
        moderation_metadata(thread={}),
        moderation_metadata(turn={}),
        moderation_metadata(extra=None),
        moderation_metadata(threadId=FOREIGN),
        moderation_metadata(turnId="foreign"),
    ],
    ids=[
        "missing",
        "item",
        "thread",
        "turn",
        "extra",
        "foreign-thread",
        "foreign-turn",
    ],
)
@pytest.mark.asyncio
async def test_isolated_moderation_requires_exact_fields_and_matching_identity(
    early: bool, notice: bytes
) -> None:
    ack = reply(3, STARTED)
    sequence = (notice, ack) if early else (ack, notice)
    sink = PersonalUsageSink()

    with pytest.raises(ChatGPTRefused) as refused:
        await isolated_turn(sink, *sequence)

    assert refused.value.reason is ChatGPTFailure.TOOLS
    assert PRIVATE_CANARY not in str(refused.value)


@pytest.mark.parametrize("identity", [None, "", 1, "x" * 257])
@pytest.mark.asyncio
async def test_isolated_moderation_validates_turn_id(identity: object) -> None:
    notice = moderation_metadata(turnId=identity)
    sink = PersonalUsageSink()

    with pytest.raises(MessageRefused) as refused:
        await isolated_turn(sink, reply(3, STARTED), notice)

    assert refused.value.reason is MessageFailure.INVALID_MESSAGE
    assert PRIVATE_CANARY not in str(refused.value)


@pytest.mark.parametrize("early", [True, False], ids=["before-reply", "after-reply"])
@pytest.mark.asyncio
async def test_foreign_reroute_cannot_attribute_isolated_usage(early: bool) -> None:
    sink = PersonalUsageSink()
    redirect = reroute("foreign")
    ack = reply(3, STARTED)
    sequence = (redirect, ack) if early else (ack, redirect)

    with pytest.raises(ChatGPTRefused) as refused:
        await isolated_turn(sink, *sequence, tokens(FIRST))

    assert refused.value.reason is ChatGPTFailure.TOOLS
    assert not sink.ledger.rows()


@pytest.mark.parametrize("early", [True, False], ids=["before-reply", "after-reply"])
@pytest.mark.asyncio
async def test_matching_reroute_attributes_isolated_answer_and_usage(
    early: bool,
) -> None:
    sink = PersonalUsageSink()
    redirect = reroute(TURN)
    ack = reply(3, STARTED)
    usage = tokens(FIRST)
    sequence = (redirect, usage, ack) if early else (ack, redirect, usage)

    result = await isolated_turn(sink, *sequence)

    (row,) = sink.ledger.rows()
    assert result.result.output
    assert result.model == row.model == "next"
    assert row.output_tokens == FIRST["outputTokens"]


def tool_update(method: str, **content: str) -> bytes:
    return frame(
        {
            "method": method,
            "params": {
                "threadId": THREAD_ID,
                "turnId": TURN,
                "itemId": "cmd",
                **content,
            },
        }
    )


@pytest.mark.parametrize(
    "update",
    [
        mcp_update("codex_apps", "ready"),
        tool_update("item/commandExecution/outputDelta", delta=PRIVATE_CANARY),
        tool_update("item/fileChange/outputDelta", delta=PRIVATE_CANARY),
        tool_update("item/mcpToolCall/progress", message=PRIVATE_CANARY),
        frame(
            {
                "method": "thread/environment/connected",
                "params": {"threadId": THREAD_ID},
            }
        ),
        frame(
            {"method": "thread/attachment/updated", "params": {"threadId": THREAD_ID}}
        ),
        frame({"method": "app/list/updated", "params": {}}),
        frame({"method": "plugin/changed", "params": {}}),
        frame({"method": "skills/changed", "params": {}}),
        frame({"method": "fs/changed", "params": {}}),
        frame({"method": "command/exec/outputDelta", "params": {}}),
        frame({"method": "process/exited", "params": {}}),
        frame({"method": "hook/started", "params": {}}),
        frame({"method": "turn/plan/updated", "params": {}}),
        frame({"method": "unknown", "params": {}}),
    ],
    ids=[
        "startup",
        "command",
        "file",
        "mcp",
        "environment",
        "attachment",
        "app",
        "plugin",
        "skills",
        "fs",
        "exec",
        "process",
        "hook",
        "plan",
        "unknown",
    ],
)
@pytest.mark.parametrize(
    "phase", ["thread", "inventory", "buffered", "turn", "started"]
)
@pytest.mark.asyncio
async def test_isolated_thread_refuses_tool_activity_before_and_during_turn(
    tmp_path: Path, phase: str, update: bytes
) -> None:
    video = VideoInput("native", "video-understanding")
    images = video.prepare((Frame(0, JPEG_FRAME),), tmp_path)
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call, images=images, video=video))
        await isolated_request(connection, "standalone")
        if phase != "thread":
            await connection.send(reply(1, isolated_response()))
            await request(connection, "mcpServerStatus/list")
        if phase in ("turn", "started"):
            await connection.send(reply(2, EMPTY))
            model = await request(connection, "turn/start")
            assert model["input"] == [
                {"type": "text", "text": PROMPT},
                {"type": "localImage", "path": str(images[0])},
            ]

        if phase == "thread":
            await connection.send(update, reply(1, isolated_response()))
        elif phase == "inventory":
            await connection.send(update, reply(2, EMPTY))
        elif phase == "buffered":
            await connection.send(reply(2, EMPTY), update)
        elif phase == "started":
            await connection.send(reply(3, STARTED), update, ANSWER)
        else:
            await connection.send(update, reply(3, STARTED), ANSWER)
        connection.peer_writer.write_eof()
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert not video.delivered
        assert await remaining_bytes(connection) == b""


async def isolated_video_turn(
    video: VideoInput, tmp_path: Path, *messages: bytes
) -> ChatGPTTurn:
    images = video.prepare((Frame(0, JPEG_FRAME),), tmp_path)
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call, images=images, video=video))
        await acknowledge(connection, "standalone")
        await connection.send(reply(2, EMPTY))
        model = await request(connection, "turn/start")
        assert model["input"] == [
            {"type": "text", "text": PROMPT},
            {"type": "localImage", "path": str(images[0])},
        ]
        await connection.send(*messages)
        return await task


@pytest.mark.parametrize(
    "notice",
    [
        thread_started(),
        thread_started(turns=HISTORY),
        thread_status(IDLE, FOREIGN),
        thread_status({"type": "active", "activeFlags": ["waitingOnApproval"]}),
        start_notice({"turn": {**fields(STARTED["turn"]), "status": "completed"}}),
        start_notice({"turn": {**fields(STARTED["turn"]), "rootTurnId": "other"}}),
        start_notice({**STARTED, "turnId": "other"}),
        frame(
            {
                "method": "item/agentMessage/delta",
                "params": {
                    "threadId": THREAD_ID,
                    "turnId": TURN,
                    "itemId": "text",
                    "delta": "answer",
                    "item": {"type": "commandExecution"},
                },
            }
        ),
    ],
    ids=[
        "restarted",
        "history",
        "foreign-status",
        "approval",
        "completed",
        "root",
        "turn",
        "embedded-command",
    ],
)
@pytest.mark.asyncio
async def test_unexpected_thread_activity_cannot_confirm_isolated_media(
    tmp_path: Path, notice: bytes
) -> None:
    video = VideoInput("native", "video-understanding")

    with pytest.raises(ChatGPTRefused):
        await isolated_video_turn(video, tmp_path, reply(3, STARTED), notice, ANSWER)

    assert not video.delivered


def embedded_items(source: str, items: object) -> tuple[bytes, ...]:
    if source == "turn/started":
        return start_notice(start_with_items(items)), reply(3, STARTED), ANSWER
    if source == "turn/start":
        return reply(3, start_with_items(items)), ANSWER
    params = terminal_params(items, view=source, thread=THREAD_ID, turn=TURN)
    return reply(3, STARTED), terminal_frame(params)


def user_message(*parts: dict[str, object]) -> dict[str, object]:
    return {"type": "userMessage", "id": "user", "content": list(parts)}


@pytest.mark.parametrize("source", ["turn/started", "turn/start", "summary", "full"])
@pytest.mark.parametrize(
    "items",
    [
        [{"type": "commandExecution", "id": "cmd", "status": "inProgress"}],
        [user_message({"type": "skill"})],
        [{**agent_item(), "pluginId": PRIVATE_CANARY}],
        [agent_item(), {"type": "reasoning", "environmentId": "local"}],
        [None],
        {},
        None,
    ],
    ids=[
        "command",
        "skill",
        "plugin",
        "environment",
        "invalid-entry",
        "object",
        "null",
    ],
)
@pytest.mark.asyncio
async def test_embedded_items_cannot_bypass_isolation(
    tmp_path: Path, source: str, items: object
) -> None:
    video = VideoInput("native", "video-understanding")
    capture = capture_for(TRACE_VERSION, "codex", team=False)
    assert capture
    messages = embedded_items(source, items)

    with observing(capture), pytest.raises(ChatGPTRefused) as refused:
        await isolated_video_turn(video, tmp_path, *messages)

    assert refused.value.reason is ChatGPTFailure.TOOLS
    assert not video.delivered
    assert capture.finish() is None


@pytest.mark.parametrize(
    "source",
    ["turn/start", "turn/started", "summary", "full", "item/started", "item/completed"],
)
@pytest.mark.parametrize(
    "item",
    [
        pytest.param(agent_item(None), id="null-text"),
        pytest.param(agent_item("\ud800"), id="invalid-text"),
        pytest.param({"type": "agentMessage", "id": "a"}, id="missing-text"),
        pytest.param({**agent_item(), "phase": "bad"}, id="phase"),
        pytest.param({**agent_item(), "id": ""}, id="empty-id"),
        pytest.param({"type": "reasoning", "summary": []}, id="missing-id"),
        pytest.param({"type": "reasoning", "id": "r", "summary": [None]}, id="summary"),
        pytest.param({"type": "reasoning", "id": "r", "content": None}, id="content"),
        pytest.param(
            {"type": "reasoning", "id": "r", "content": ["\ud800"]}, id="invalid-line"
        ),
        pytest.param({"type": "userMessage", "id": 1, "content": []}, id="number-id"),
        pytest.param({"type": "userMessage", "id": "u"}, id="missing-content"),
        pytest.param(user_message({"type": "text", "text": None}), id="user-text"),
        pytest.param(user_message({"type": "localImage"}), id="missing-path"),
        pytest.param(user_message({"type": "image", "url": 1}), id="image-url"),
        pytest.param(
            user_message({"type": "image", "fileId": "file", "detail": []}),
            id="image-detail",
        ),
    ],
)
@pytest.mark.asyncio
async def test_malformed_items_cannot_confirm_isolated_media(
    tmp_path: Path, source: str, item: dict[str, object]
) -> None:
    video = VideoInput("native", "video-understanding")
    if source in ("item/started", "item/completed"):
        notice = observed(item, started=source == "item/started")
        messages = (reply(3, STARTED), notice, ANSWER)
    else:
        messages = embedded_items(source, [item])

    with pytest.raises((MessageRefused, ChatGPTRefused)) as refused:
        await isolated_video_turn(video, tmp_path, *messages)

    assert refused.value.reason in (
        MessageFailure.INVALID_MESSAGE,
        ChatGPTFailure.TOOLS,
    )
    assert not video.delivered


@pytest.mark.parametrize(
    "items",
    [
        [],
        [agent_item(), agent_item()],
        [user_message()],
        [{"type": "reasoning", "id": "r"}],
    ],
    ids=["empty", "multiple", "user", "reasoning"],
)
@pytest.mark.asyncio
async def test_isolated_summary_requires_one_agent_message(
    tmp_path: Path, items: object
) -> None:
    video = VideoInput("native", "video-understanding")
    messages = embedded_items("summary", items)

    with pytest.raises(ChatGPTRefused) as refused:
        await isolated_video_turn(video, tmp_path, *messages)

    assert refused.value.reason is ChatGPTFailure.TOOLS
    assert not video.delivered


@pytest.mark.parametrize(
    "items",
    [
        [],
        [
            user_message(),
            {"type": "reasoning", "id": "reason", "summary": []},
            agent_item(),
        ],
        [
            user_message(
                {"type": "text", "text": "question"},
                {"type": "localImage", "path": "frame.jpg"},
                {"type": "image", "url": "data:image/jpeg;base64,AA=="},
                {"type": "image", "fileId": "image"},
            ),
            {"type": "reasoning", "id": "reason", "summary": ["a"], "content": ["b"]},
            {**agent_item(""), "phase": "commentary"},
        ],
    ],
    ids=["empty", "allowed", "populated"],
)
@pytest.mark.asyncio
async def test_allowed_embedded_items_confirm_isolated_media(
    tmp_path: Path, items: object
) -> None:
    video = VideoInput("native", "video-understanding")
    start = start_with_items(items)

    result = await isolated_video_turn(
        video, tmp_path, start_notice(start), reply(3, start), ANSWER
    )

    assert result.result.output
    assert video.delivered


@pytest.mark.parametrize("early", [True, False], ids=["before-reply", "after-reply"])
@pytest.mark.parametrize(
    ("method", "kind"),
    [
        ("turn/started", None),
        ("item/started", "userMessage"),
        ("item/completed", "userMessage"),
        ("item/started", "reasoning"),
        ("item/completed", "reasoning"),
    ],
)
@pytest.mark.asyncio
async def test_foreign_turn_cannot_confirm_isolated_media(
    tmp_path: Path, early: bool, method: str, kind: str | None
) -> None:
    video = VideoInput("native", "video-understanding")
    images = video.prepare((Frame(0, JPEG_FRAME),), tmp_path)
    capture = capture_for(TRACE_VERSION, "codex", team=False)
    assert capture
    with observing(capture):
        async with wire() as connection:
            call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
            task = connection.start(start_and_submit(call, images=images, video=video))
            await acknowledge(connection, "standalone")
            await connection.send(reply(2, EMPTY))
            model = await request(connection, "turn/start")
            params: dict[str, object] = {"threadId": THREAD_ID}
            if method == "turn/started":
                params["turn"] = {"id": "foreign", "status": "inProgress", "items": []}
            else:
                item: dict[str, object] = {"type": kind, "id": "echo"}
                if kind == "userMessage":
                    item["content"] = model["input"]
                params["turnId"] = "foreign"
                params["item"] = item
            notice = frame({"method": method, "params": params})
            ack = reply(3, STARTED)
            sequence = (notice, ack) if early else (ack, notice)

            await connection.send(*sequence, ANSWER)
            with pytest.raises(ChatGPTRefused) as refused:
                await task

            assert refused.value.reason is ChatGPTFailure.TOOLS
            assert not video.delivered
            assert capture.finish() is None
            assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize(
    "notice",
    [
        observed({"type": "commandExecution", "id": "cmd", "status": "inProgress"}),
        observed({"type": "fileChange", "id": "edit", "status": "completed"}),
        observed({"type": "imageView"}),
        observed({"type": "webSearch"}),
        observed({"type": "sleep", "id": "wait", "durationMs": 1}),
        observed({"type": "dynamicToolCall"}),
        observed({"type": "mcpToolCall", "server": "standalone", "tool": "echo"}),
        observed({"type": "pluginToolCall", "pluginId": "fixture@local"}),
        observed({"type": "reasoning", "scriptPath": PRIVATE_CANARY}),
        observed({"type": "reasoning", "pluginId": "fixture@local"}),
        observed({"type": "reasoning", "environmentId": "local"}),
        observed({"type": "userMessage"}, started=True, thread_id=PREVIOUS),
    ],
)
@pytest.mark.asyncio
async def test_isolated_turn_refuses_tools_or_foreign_activity(notice: bytes) -> None:
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call))
        await acknowledge(connection, "standalone")
        await connection.send(reply(2, EMPTY))
        await request(connection, "turn/start")

        await connection.send(reply(3, STARTED), notice, ANSWER)
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
async def test_cancellation_while_inventory_is_stalled_never_writes_a_turn() -> None:
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call))
        await acknowledge(connection, "standalone")

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not owned_tasks()
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize("reply_available", [True, False], ids=["reply", "stalled"])
@pytest.mark.asyncio
async def test_stop_during_inventory_prevents_turn_write(reply_available: bool) -> None:
    stop = asyncio.Event()
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), stop)
        task = connection.start(start_and_submit(call))
        await acknowledge(connection, "standalone")

        stop.set()
        if reply_available:
            await connection.send(reply(2, EMPTY))
        with pytest.raises(TurnError) as stopped:
            await task

        assert stopped.value.reason is TurnFailure.STOP_BEFORE_START
        assert not owned_tasks()
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize(
    ("team", "names"),
    [
        (True, frozenset({"valid"})),
        (False, frozenset({"invalid.key"})),
        (False, frozenset(str(i) for i in range(129))),
    ],
)
@pytest.mark.asyncio
async def test_isolation_rejects_team_and_unbounded_overrides_before_start(
    team: bool,
    names: frozenset[str],
) -> None:
    async with wire() as connection:
        call = StartupCall(
            connection.rpc, future_deadline(), asyncio.Event(), team=team
        )

        with pytest.raises(ChatGPTRefused) as refused:
            await start_isolated_thread(call, str(WORK), names)

        assert refused.value.reason is ChatGPTFailure.CONFIG
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
async def test_buffered_turn_start_invalidates_the_empty_thread() -> None:
    notice = frame({"method": "turn/started", "params": {"threadId": THREAD_ID}})
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call))
        await acknowledge(connection, "standalone")

        await connection.send(reply(2, EMPTY), notice)
        with pytest.raises(TurnError) as refused:
            await task

        assert refused.value.reason is TurnFailure.PREMATURE_COMPLETION
        assert await remaining_bytes(connection) == b""


async def dispatched_turn(
    connection: Wire,
    requested: str | None,
    *,
    tier: str | None = "default",
    effort: str = "medium",
) -> asyncio.Task[ChatGPTTurn]:
    response = {**isolated_response(), "reasoningEffort": effort, "serviceTier": tier}
    call = StartupCall(
        connection.rpc,
        future_deadline(),
        asyncio.Event(),
        no_tools=True,
        requested_effort=requested,
    )
    task = connection.start(start_and_submit(call))
    await isolated_request(connection, "standalone")
    await connection.send(reply(1, response))
    assert await request(connection, "mcpServerStatus/list") == {
        "threadId": THREAD_ID,
        "limit": 128,
    }
    await connection.send(reply(2, EMPTY))
    await request(connection, "turn/start")
    return task


@pytest.mark.parametrize("boundary", ["same-read", "next-read", "partial-frame"])
@pytest.mark.parametrize("early", [False, True], ids=["normal", "before-start-reply"])
@pytest.mark.asyncio
async def test_no_tools_rejects_buffered_tool_after_completion(
    boundary: str, early: bool
) -> None:
    started = reply(3, STARTED)
    complete = ANSWER + started if early else started + ANSWER
    if boundary != "same-read":
        complete = complete.rjust(8192 if boundary == "next-read" else 8187)
    tool = observed({"type": "commandExecution", "id": "cmd", "status": "completed"})
    async with wire() as connection:
        task = await dispatched_turn(connection, None)

        connection.reader.feed_data(complete + tool)
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""
        assert not owned_tasks()


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.asyncio
async def test_isolated_media_requires_no_new_activity_after_completion(
    tmp_path: Path, early: bool
) -> None:
    video = VideoInput("native", "video-understanding")
    resume = thread_status(ACTIVE)
    start = reply(3, STARTED)
    images = video.prepare((Frame(0, JPEG_FRAME),), tmp_path)
    messages = ANSWER + resume + start if early else start + ANSWER + resume
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(start_and_submit(call, images=images, video=video))
        await acknowledge(connection, "standalone")
        await connection.send(reply(2, EMPTY))
        await request(connection, "turn/start")

        connection.reader.feed_data(messages)
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.THREAD
        assert not video.delivered
        assert not owned_tasks()


@pytest.mark.parametrize("eof", [False, True], ids=["open", "closed"])
@pytest.mark.asyncio
async def test_no_tools_accepts_idle_status_after_the_turn(eof: bool) -> None:
    complete = (reply(3, STARTED) + ANSWER).rjust(8192)
    async with wire(message_budget=5) as connection:
        task = await dispatched_turn(connection, None)

        connection.reader.feed_data(complete + thread_status(IDLE))
        if eof:
            connection.reader.feed_eof()
        result = await task

        assert result.tools_disabled
        assert result.result.output
        assert await remaining_bytes(connection) == b""
        assert not owned_tasks()


@pytest.mark.parametrize(
    ("tail", "budget", "reason"),
    [
        (thread_status(IDLE), 4, RpcFailure.MESSAGE_LIMIT),
        (b'{"method":', 5, RpcFailure.TRUNCATED),
        (reply(3, STARTED), 5, RpcFailure.UNEXPECTED_REPLY),
    ],
    ids=["messages", "truncated", "unexpected-reply"],
)
@pytest.mark.asyncio
async def test_no_tools_enforces_rpc_limits_after_the_turn(
    tail: bytes, budget: int, reason: RpcFailure
) -> None:
    complete = reply(3, STARTED) + ANSWER
    async with wire(message_budget=budget) as connection:
        task = await dispatched_turn(connection, None)

        connection.reader.feed_data(complete + tail)
        connection.reader.feed_eof()
        with pytest.raises(RpcError) as refused:
            await task

        assert refused.value.reason is reason
        assert await remaining_bytes(connection) == b""
        assert not owned_tasks()


@pytest.mark.parametrize(
    ("requested_effort", "start_tier", "notice"),
    [
        (None, "default", thread_settings()),
        (None, "default", thread_settings(effort=None, reasoning_effort=None)),
        (None, None, thread_settings(service_tier=None, personality="none")),
        (None, "default", thread_settings(personality=None, summary="concise")),
        (
            "medium",
            "default",
            thread_settings(effort="medium", reasoning_effort="medium"),
        ),
    ],
    ids=[
        "implicit-effort-low",
        "implicit-effort-null",
        "null-service-tier",
        "summary-enum",
        "explicit-effort-match",
    ],
)
@pytest.mark.asyncio
async def test_no_tools_turn_accepts_confirmed_thread_settings_update(
    requested_effort: str | None,
    start_tier: str | None,
    notice: bytes,
) -> None:
    async with wire() as connection:
        task = await dispatched_turn(connection, requested_effort, tier=start_tier)

        await connection.send(
            thread_status(ACTIVE),
            start_notice(STARTED),
            reply(3, STARTED),
            notice,
            ANSWER,
        )
        result = await task

        assert result.result.output
        assert result.tools_disabled is True
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize(
    ("requested_effort", "notice"),
    [
        ("medium", thread_settings(effort="low", reasoning_effort="low")),
        ("medium", thread_settings(effort=None, reasoning_effort=None)),
        (None, thread_settings(effort="low", reasoning_effort="medium")),
        (None, thread_settings(effort="low", reasoning_effort=None)),
        (None, thread_settings(effort="", reasoning_effort="")),
        (None, thread_settings(effort=1, reasoning_effort=1)),
        (None, thread_settings(thread_id=FOREIGN)),
        (None, thread_settings(extra_params={"turnId": TURN})),
        (None, thread_settings(extra_settings={"unknown": None})),
        (None, thread_settings(omit_setting="summary")),
        (None, thread_settings(activePermissionProfile={"id": ":workspace"})),
        (None, thread_settings(approvalPolicy="never")),
        (None, thread_settings(approvalsReviewer="auto_review")),
        (
            None,
            thread_settings(
                collaboration_mode={
                    "mode": "plan",
                    "settings": {
                        "model": "fixture",
                        "reasoning_effort": "low",
                        "developer_instructions": None,
                    },
                }
            ),
        ),
        (
            None,
            thread_settings(
                collaboration_mode={
                    "mode": "default",
                    "settings": {
                        "model": "other",
                        "reasoning_effort": "low",
                        "developer_instructions": None,
                    },
                }
            ),
        ),
        (
            None,
            thread_settings(
                collaboration_mode={
                    "mode": "default",
                    "settings": {
                        "model": "fixture",
                        "reasoning_effort": "low",
                        "developer_instructions": "follow",
                    },
                }
            ),
        ),
        (
            None,
            thread_settings(
                collaboration_mode={
                    "mode": "default",
                    "extra": True,
                    "settings": {
                        "model": "fixture",
                        "reasoning_effort": "low",
                        "developer_instructions": None,
                    },
                }
            ),
        ),
        (
            None,
            thread_settings(
                collaboration_mode={
                    "mode": "default",
                    "settings": {
                        "model": "fixture",
                        "reasoning_effort": "low",
                    },
                }
            ),
        ),
        (None, thread_settings(cwd="/other")),
        (None, thread_settings(disabledPluginIds=["plugin-1"])),
        (None, thread_settings(environments=[LOCAL])),
        (None, thread_settings(model="other")),
        (None, thread_settings(modelProvider="other")),
        (None, thread_settings(multiAgentMode="proactive")),
        (None, thread_settings(multiAgentMode={"custom": "delegation"})),
        (None, thread_settings(personality="custom")),
        (None, thread_settings(personality=0)),
        (
            None,
            thread_settings(
                sandbox_policy={"type": "workspaceWrite", "networkAccess": False}
            ),
        ),
        (
            None,
            thread_settings(sandbox_policy={"type": "readOnly", "networkAccess": True}),
        ),
        (
            None,
            thread_settings(sandbox_policy={"type": "readOnly", "networkAccess": 0}),
        ),
        (
            None,
            thread_settings(
                sandbox_policy={
                    "type": "readOnly",
                    "networkAccess": False,
                    "writableRoots": [],
                }
            ),
        ),
        (None, thread_settings(sandbox_policy={"type": "readOnly"})),
        (None, thread_settings(service_tier="priority")),
        (None, thread_settings(service_tier=None)),
        (None, thread_settings(summary="private")),
        (None, thread_settings(summary=False)),
    ],
)
@pytest.mark.asyncio
async def test_no_tools_turn_rejects_mismatched_or_malformed_thread_settings(
    requested_effort: str | None,
    notice: bytes,
) -> None:
    async with wire() as connection:
        task = await dispatched_turn(connection, requested_effort)

        await connection.send(reply(3, STARTED), notice, ANSWER)
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize("phase", ["native_turn", "thread", "inventory", "buffered"])
@pytest.mark.asyncio
async def test_thread_settings_update_rejected_outside_no_tools_turn(
    phase: str,
) -> None:
    notice = thread_settings()
    response = {**isolated_response(), "serviceTier": "default"}
    no_tools = phase != "native_turn"
    async with wire() as connection:
        call = StartupCall(
            connection.rpc,
            future_deadline(),
            asyncio.Event(),
            no_tools=no_tools,
        )
        task = connection.start(start_and_submit(call))
        await isolated_request(connection, "standalone")
        if phase == "thread":
            await connection.send(notice, reply(1, response))
        else:
            await connection.send(reply(1, response))
            await request(connection, "mcpServerStatus/list")
            if phase == "inventory":
                await connection.send(notice, reply(2, EMPTY))
            elif phase == "buffered":
                await connection.send(reply(2, EMPTY), notice)
            else:
                await connection.send(reply(2, EMPTY))
                await request(connection, "turn/start")
                await connection.send(reply(3, STARTED), notice, ANSWER)

        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize("bad_tier", ["", 0, False])
@pytest.mark.asyncio
async def test_no_tools_start_rejects_malformed_service_tier_without_affecting_native(
    bad_tier: object,
) -> None:
    response = {**isolated_response(), "serviceTier": bad_tier}
    async with wire() as connection:
        call = StartupCall(
            connection.rpc, future_deadline(), asyncio.Event(), no_tools=True
        )
        task = connection.start(start_and_submit(call))
        await isolated_request(connection, "standalone")

        await connection.send(reply(1, response))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.THREAD
        assert await remaining_bytes(connection) == b""
    async with wire() as connection:
        call = StartupCall(
            connection.rpc, future_deadline(), asyncio.Event(), no_tools=False
        )
        task = connection.start(start_and_submit(call))
        await isolated_request(connection, "standalone")

        await connection.send(reply(1, response))
        await request(connection, "mcpServerStatus/list")
        await connection.send(reply(2, EMPTY))
        await request(connection, "turn/start")
        await connection.send(reply(3, STARTED), ANSWER)
        result = await task

        assert result.result.output
        assert await remaining_bytes(connection) == b""


_OMIT = object()


@pytest.mark.parametrize(
    ("requested", "provided"),
    [
        *(
            ("medium", value)
            for value in ["low", _OMIT, None, True, False, 1, "", ["medium"]]
        ),
        *(
            (None, value)
            for value in [True, False, 0, "", "   ", ["high"], {"effort": "high"}]
        ),
    ],
)
@pytest.mark.asyncio
async def test_no_tools_start_rejects_bad_effort_before_dispatch(
    requested: str | None,
    provided: object,
) -> None:
    response = {**isolated_response(), "serviceTier": "default"}
    if provided is not _OMIT:
        response["reasoningEffort"] = provided
    async with wire() as connection:
        call = StartupCall(
            connection.rpc,
            future_deadline(),
            asyncio.Event(),
            no_tools=True,
            requested_effort=requested,
        )
        task = connection.start(start_and_submit(call))
        await isolated_request(connection, "standalone")

        await connection.send(reply(1, response))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.THREAD
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize(
    ("no_tools", "provided"),
    [
        (True, _OMIT),
        (True, None),
        (True, "low"),
        (True, "astra custom"),
        (False, "low"),
        (False, _OMIT),
        (False, False),
    ],
)
@pytest.mark.asyncio
async def test_isolated_start_accepts_client_effort(
    no_tools: bool,
    provided: object,
) -> None:
    response = {**isolated_response(), "serviceTier": "default"}
    if provided is not _OMIT:
        response["reasoningEffort"] = provided
    async with wire() as connection:
        call = StartupCall(
            connection.rpc,
            future_deadline(),
            asyncio.Event(),
            no_tools=no_tools,
            requested_effort=None if no_tools else "medium",
        )
        task = connection.start(start_and_submit(call))
        await isolated_request(connection, "standalone")

        await connection.send(reply(1, response))
        await request(connection, "mcpServerStatus/list")
        await connection.send(reply(2, EMPTY))
        await request(connection, "turn/start")
        await connection.send(reply(3, STARTED), ANSWER)
        result = await task

        assert result.result.output
        assert result.tools_disabled is no_tools
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize(
    ("requested_effort", "start_effort", "notice", "accepted"),
    [
        (
            "medium",
            "medium",
            thread_settings(effort="medium", reasoning_effort="medium"),
            True,
        ),
        (
            None,
            "astra custom",
            thread_settings(effort="low", reasoning_effort="low"),
            True,
        ),
        (
            "medium",
            "medium",
            thread_settings(effort="low", reasoning_effort="low"),
            False,
        ),
    ],
    ids=[
        "explicit-match-before-reply",
        "implicit-nonstandard-start-before-reply",
        "explicit-mismatch-before-reply",
    ],
)
@pytest.mark.asyncio
async def test_no_tools_turn_checks_settings_update_after_dispatch_before_start_reply(
    requested_effort: str | None,
    start_effort: str,
    notice: bytes,
    accepted: bool,
) -> None:
    async with wire() as connection:
        task = await dispatched_turn(connection, requested_effort, effort=start_effort)

        await connection.send(notice, reply(3, STARTED), ANSWER)
        if accepted:
            result = await task
            assert result.result.output
            assert result.tools_disabled is True
        else:
            with pytest.raises(ChatGPTRefused) as refused:
                await task
            assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""
