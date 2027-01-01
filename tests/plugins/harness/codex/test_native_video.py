import asyncio
import base64
import json
import signal
import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from kora.plugins.harness.codex.app_server_errors import NativeErrorFailure
from kora.plugins.harness.codex.app_server_messages import (
    MessageFailure,
    MessageRefused,
)
from kora.plugins.harness.codex.app_server_rpc import (
    READ_SIZE,
    Notification,
    RpcError,
    RpcFailure,
)
from kora.plugins.harness.codex.app_server_session import AppServerTurnSession
from kora.plugins.harness.codex.app_server_tools import ToolFailure
from kora.plugins.harness.codex.app_server_turn import (
    MAX_FINAL_MESSAGE_BYTES,
    TurnError,
    TurnFailure,
)
from kora.plugins.harness.codex.app_server_usage import UsageFailure
from kora.plugins.harness.codex.chatgpt import (
    ChatGPTRefused,
    StartupCall,
    check_servers,
    start_chatgpt_thread,
    video_startup,
)
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.native_video import (
    VideoRefused,
    inspect_video,
    require_profile,
)
from kora.plugins.harness.codex.personal import (
    PersonalTurnError,
    TurnStage,
    run_gated_chatgpt_turn,
)
from kora.plugins.harness.codex.personal_result import PersonalUsageSink
from kora.plugins.harness.codex.selected_startup import fields
from kora.plugins.harness.codex.usage_events import UsageEventFailure
from kora.plugins.harness.trace_capture import observing
from kora.plugins.harness.video import Frame, VideoInput
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.attempt_trace import TRACE_VERSION
from kora.protocols.evidence import NormalCompletionQuiescence, TerminationReceipt
from kora.standalone.trace_capture import capture_for
from tests.plugins.harness.codex.test_app_server_output import (
    item,
    terminal_frame,
    terminal_params,
)
from tests.plugins.harness.codex.test_app_server_turn import (
    PROMPT,
    STARTED,
    TURN,
    completed,
    frame,
)
from tests.plugins.harness.codex.test_app_server_turn_stop import owned_tasks
from tests.plugins.harness.codex.test_app_server_usage import FIRST, notice
from tests.plugins.harness.codex.test_chatgpt import HOME, reply, request
from tests.plugins.harness.codex.test_coding import (
    ANSWER,
    CODING,
    SCRATCH,
    configuration,
    mcp_update,
    observed,
    start,
    thread,
    tokens,
)
from tests.plugins.harness.codex.test_isolated_thread import (
    ACTIVE,
    EMPTY,
    HISTORY,
    IDLE,
    isolated_request,
    isolated_response,
    moderation_metadata,
    thread_started,
    thread_status,
)
from tests.plugins.harness.codex.test_personal import (
    SERVER,
    SERVER_STARTUP,
    WORKSPACE_STARTUP,
    local_closure,
    server,
)
from tests.plugins.harness.codex.test_plugin_servers import (
    MARKET,
    PLUGIN,
    detail,
)
from tests.plugins.harness.codex.test_plugin_servers import installed as plugin
from tests.plugins.harness.codex.test_selected_startup import THREAD_ID, remaining_bytes
from tests.plugins.harness.codex.wire_fixture import Wire, future_deadline, wire
from tests.plugins.harness.test_coding_media import JPEG_FRAME, JPEG_HEADER_ONLY

CONNECTOR = "connector_openai_video_tool"
INSPECTION = "01000000-0000-7000-a000-000000000123"
METADATA = "video_understanding.get_metadata"
VIEW = "video_understanding.video_view"
REFERENCE = "private-opaque-reference"
APP = {"id": CONNECTOR, "callable": True, "enabled": True}
ENCODED = base64.b64encode(JPEG_FRAME).decode()
LABEL = {"type": "text", "text": "Frame at 1.720000000 seconds."}
IMAGE = {"type": "image", "mimeType": "image/jpeg", "data": ENCODED}
INVALID_COMMAND = observed({"type": "commandExecution", "id": "cmd"}, started=True)
INVALID_SUMMARY = terminal_frame(
    terminal_params([item(None)], thread=THREAD_ID, turn=TURN)
)
MISSING_ID: dict[str, object] = {"turn": {"status": "inProgress", "items": []}}
WRONG_TURN = completed(thread=THREAD_ID, turn="another")
INVALID_COMPLETION = completed(thread=THREAD_ID, status="inProgress")
DUPLICATE_MESSAGE = observed(item()) * 2
INVALID_USAGE = tokens({})
INVALID_ERROR = frame(
    {"method": "error", "params": {"threadId": THREAD_ID, "turnId": TURN}}
)
ACK = reply(14, STARTED)
TURN_REFUSAL = frame({"id": 14, "error": {"code": -32602, "message": "invalid turn"}})
INSPECTION_FAILURES = {
    "inspection-started": frame(
        {"method": "turn/started", "params": {"threadId": INSPECTION, **STARTED}}
    ),
    "inspection-moderation": moderation_metadata(threadId=INSPECTION),
    "inspection-usage": frame(
        {
            "method": "thread/tokenUsage/updated",
            "params": notice(FIRST, thread_id=INSPECTION, turn_id=TURN).params,
        }
    ),
    "inspection-account": frame(
        {"method": "account/updated", "params": {"authMode": "apikey"}}
    ),
}
INSPECTION_SNAPSHOTS: dict[str, dict[str, object]] = {
    "inspection-persistent": {"ephemeral": False, "path": "/private/thread.jsonl"},
    "inspection-model": {"model": "different"},
    "inspection-preview": {"preview": "prior conversation"},
}
ISOLATED_FAILURES: dict[str, tuple[bytes, str]] = {
    "missing-turn-id": (reply(14, MISSING_ID), TurnFailure.INVALID_START),
    "wrong-turn": (ACK + WRONG_TURN, TurnFailure.IDENTITY_MISMATCH),
    "early-wrong-turn": (WRONG_TURN + ACK, TurnFailure.IDENTITY_MISMATCH),
    "invalid-completion": (ACK + INVALID_COMPLETION, TurnFailure.INVALID_COMPLETION),
    "duplicate-completion": (
        completed(thread=THREAD_ID) * 2 + ACK,
        TurnFailure.DUPLICATE_COMPLETION,
    ),
    "duplicate-message": (ACK + DUPLICATE_MESSAGE, MessageFailure.DUPLICATE_MESSAGE),
    "invalid-usage": (ACK + INVALID_USAGE, UsageFailure.INVALID_SNAPSHOT),
    "oversized-usage": (
        ACK + tokens(FIRST | {"outputTokens": 2**31, "totalTokens": 2**31 + 100}),
        UsageEventFailure.INVALID_OBSERVATION,
    ),
    "invalid-error": (ACK + INVALID_ERROR, NativeErrorFailure.INVALID_NOTIFICATION),
    "invalid-frame": (ACK + b"[]\n", RpcFailure.INVALID_FRAME),
    "unexpected-reply": (reply(15, STARTED), RpcFailure.UNEXPECTED_REPLY),
    "remote-refusal": (TURN_REFUSAL, RpcFailure.REMOTE_ERROR),
    "moderation-then-refusal": (
        moderation_metadata() + TURN_REFUSAL,
        RpcFailure.REMOTE_ERROR,
    ),
    "moderation-then-wrong-turn": (
        ACK + moderation_metadata() + WRONG_TURN,
        TurnFailure.IDENTITY_MISMATCH,
    ),
}


def inspection_thread() -> dict[str, object]:
    started = thread("")
    fields(started["thread"]).update(
        id=INSPECTION,
        sessionId=INSPECTION,
        attachedToThreadId=None,
        cliVersion="0.180.0",
        status=IDLE,
    )
    return started


def inventory(status: str = "connected", *, wrong: bool = False) -> dict[str, object]:
    return {
        "name": "codex_apps",
        "runtimeStatus": status,
        "pluginId": None,
        "environmentId": "local",
        "tools": {
            name: {
                "name": name,
                "inputSchema": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}}
                    if name == METADATA
                    else {},
                },
                "_meta": {"connector_id": "other" if wrong else CONNECTOR},
                "annotations": {"readOnlyHint": True},
            }
            for name in (
                METADATA,
                VIEW,
                "video_understanding.video_tool_info",
                "video_understanding.video_tool_mock_media",
            )
        },
    }


def catalog(status: str = "connected") -> dict[str, object]:
    row = inventory(status)
    tools = fields(row["tools"])
    for index in range(120):
        name = f"disabled_app.action_{index}"
        tools[name] = {
            "name": name,
            "_meta": {"connector_id": "other"},
            "annotations": {"readOnlyHint": index < 62},
        }
    return row


def header(**values: object) -> dict[str, str]:
    return {"type": "text", "text": json.dumps(values)}


def metadata() -> dict[str, object]:
    return {"content": [header(duration_seconds=24.48, source_ref=REFERENCE)]}


def result(*blocks: object) -> dict[str, object]:
    return {
        "content": [
            header(frame_count=1, audio_status="not_requested", next_cursor=None),
            *blocks,
        ]
    }


INSPECTION_STARTUP = (
    SERVER_STARTUP
    + f"""
def respond(index, result):
    print(json.dumps(dict(id=index, result=result)), flush=True)
for index in (5, 7):
    request("app/installed")
    respond(index, dict(apps=[{APP!r}]))
    if index == 5:
        request("thread/start")
        inspection = json.loads(responses["thread"])["result"]
        inspection["thread"]["id"] = {INSPECTION!r}
        respond(6, inspection)
        sys.stdout.buffer.write(
            {mcp_update("codex_apps", "ready", thread_id=INSPECTION)!r}
        )
        sys.stdout.flush()
for index in (8, 9):
    request("mcpServerStatus/list")
    respond(index, dict(data=[{inventory()!r}], nextCursor=None))
get = request("mcpServer/tool/call")
assert get["tool"] == {METADATA!r}
"""
)


NATIVE_TURN_START = (
    INSPECTION_STARTUP
    + f"""
respond(10, {metadata()!r})
assert request("mcpServer/tool/call")["tool"] == {VIEW!r}
respond(11, {result(LABEL, IMAGE)!r})
assert request("thread/start")["isolatedDynamicTools"] is True
response = {isolated_response()!r}
response["cwd"] = response["thread"]["cwd"] = os.getcwd()
respond(12, response)
request("mcpServerStatus/list")
respond(13, {EMPTY!r})
params = request("turn/start")
assert params["threadId"] == {THREAD_ID!r}
assert params["input"][1]["type"] == "localImage"
"""
)


def isolation_refusal_script(log: Path, refusal: str) -> str:
    startup = (
        INSPECTION_STARTUP
        + f"""
with open({str(log)!r}, "a") as calls:
    print(get["arguments"]["path"], file=calls)
"""
    )
    if refusal in INSPECTION_FAILURES or refusal in INSPECTION_SNAPSHOTS:
        return (
            startup
            + f"""
changes = {INSPECTION_SNAPSHOTS.get(refusal)!r}
conflict = {INSPECTION_FAILURES.get(refusal)!r}
if changes:
    snapshot = inspection["thread"] | changes
    notice = dict(method="thread/started", params=dict(thread=snapshot))
    conflict = json.dumps(notice).encode() + b"\\n"
sys.stdout.buffer.write({reply(10, metadata())!r} + conflict)
sys.stdout.flush()
if extra := sys.stdin.readline():
    with open({str(log)!r}, "a") as calls:
        print(json.loads(extra)["method"], file=calls)
"""
        )
    response = isolated_response()
    malformed = {
        "buffered-command": reply(13, EMPTY) + INVALID_COMMAND,
        "buffered-message": reply(13, EMPTY) + observed({}),
        "buffered-completion": reply(13, EMPTY) + completed(thread=THREAD_ID),
        "turn-command": ACK + INVALID_COMMAND,
        "turn-message": ACK + observed(item(None)),
        "summary-message": ACK + INVALID_SUMMARY,
        "oversized-message": observed(item()),
        "disconnected": ACK,
        "truncated": ACK + b"{",
        **{name: data for name, (data, _) in ISOLATED_FAILURES.items()},
    }.get(refusal, b"").decode()
    if refusal == "same-thread":
        fields(response["thread"])["id"] = INSPECTION
    elif refusal == "missing-ack":
        del response["isolatedDynamicTools"]
    elif not malformed:
        assert refusal in (
            "unsupported",
            "unsupported-exit",
            "history",
            "buffered-history",
            "premature-turn",
        )
    return (
        startup
        + f"""
respond(10, {metadata()!r})
assert request("mcpServer/tool/call")["tool"] == {VIEW!r}
respond(11, {result(LABEL, IMAGE)!r})
start = request("thread/start")
assert start["isolatedDynamicTools"] is True
refusal = {refusal!r}
malformed = {malformed!r}
if refusal in ("unsupported", "unsupported-exit"):
    error = dict(code=-32600, message="unsupported isolation")
    print(json.dumps(dict(id=12, error=error)), flush=True)
else:
    response = {response!r}
    response["cwd"] = response["thread"]["cwd"] = os.getcwd()
    respond(12, response)
    if malformed:
        request("mcpServerStatus/list")
        if not refusal.startswith("buffered-"):
            respond(13, {EMPTY!r})
            request("turn/start")
        if refusal == "oversized-message":
            respond(14, {STARTED!r})
            notice = json.loads(malformed)
            notice["params"]["item"]["text"] = "x" * {MAX_FINAL_MESSAGE_BYTES + 1}
            malformed = json.dumps(notice) + "\\n"
        print(malformed, end="", flush=True)
        if refusal in ("disconnected", "truncated"):
            raise SystemExit(0)
    elif refusal in ("history", "buffered-history", "premature-turn"):
        request("mcpServerStatus/list")
        if refusal == "premature-turn":
            params = dict(threadId={THREAD_ID!r}, **{STARTED!r})
            notice = dict(method="turn/started", params=params)
        else:
            thread = dict(response["thread"], turns={HISTORY!r})
            notice = dict(method="thread/started", params=dict(thread=thread))
        listing = dict(id=13, result={EMPTY!r})
        frames = [notice, listing]
        if refusal == "buffered-history":
            frames.reverse()
        print(*map(json.dumps, frames), sep="\\n", flush=True)
assert not sys.stdin.read()
if refusal == "unsupported-exit":
    raise SystemExit(23)
"""
    )


@pytest.mark.parametrize(
    ("refusal", "code"),
    [
        ("unsupported-exit", 23),
        ("unsupported", -signal.SIGKILL),
        ("turn-message", 0),
        ("summary-message", 0),
        ("oversized-message", 0),
        ("disconnected", 0),
        ("truncated", 0),
        *((name, 0) for name in INSPECTION_FAILURES),
        *((name, 0) for name in INSPECTION_SNAPSHOTS),
        *((name, 0) for name in ISOLATED_FAILURES),
    ],
)
@pytest.mark.asyncio
async def test_isolation_refusal_requires_confirmed_shutdown(
    tmp_path: Path, refusal: str, code: int
) -> None:
    root = tmp_path.resolve()
    home, workspace = root / "home", root / "workspace"
    source = root / "0.webm"
    source.write_bytes(b"private-video")
    video = VideoInput("native", "video-understanding", source)
    script = isolation_refusal_script(root / "inspections", refusal)
    stalled = refusal == "unsupported"
    if stalled:
        script += "\nimport signal\nsignal.pause()\n"
    gate = server(root, home, workspace, "refuse", script=script)
    closure = local_closure(root)

    with pytest.raises(PersonalTurnError) as refused:
        await run_gated_chatgpt_turn(
            gate,
            home=home,
            workspace=AgentWorkspace(
                workspace, (), (), "/usr/bin:/bin", True, video=video
            ),
            scratch=root / "scratch",
            prompt=PROMPT,
            output_schema={"type": "object"},
            sink=PersonalUsageSink(),
            deadline=asyncio.get_running_loop().time() + 10,
            stop=asyncio.Event(),
            closure=closure,
        )

    assert gate.closed
    assert gate.returncode == code
    assert closure.evidence is not None
    assert not video.delivered
    assert (root / "inspections").read_text().splitlines() == [str(source)]
    if refusal in INSPECTION_FAILURES or refusal in INSPECTION_SNAPSHOTS:
        assert source.exists()
        assert not video.hashes
    if stalled:
        assert refused.value.args == ("shutdown_timeout",)
        assert isinstance(closure.evidence.runtime, TerminationReceipt)
    elif refusal in ("disconnected", "truncated"):
        assert refused.value.stage is TurnStage.STREAM_INCOMPLETE
        assert refused.value.args == (f"rpc_{refusal}",)
    else:
        assert refused.value.stage is TurnStage.MEDIA_PROVIDER
        assert isinstance(closure.evidence.runtime, NormalCompletionQuiescence)
        if refusal in ISOLATED_FAILURES:
            assert refused.value.args == (ISOLATED_FAILURES[refusal][1],)


@pytest.mark.parametrize("frames", [False, True], ids=["workspace", "shared-frames"])
@pytest.mark.parametrize(
    ("answer", "stage", "reason", "code"),
    [
        (INVALID_COMMAND, TurnStage.ITEM_INVALID, ToolFailure.INVALID_OBSERVATION, 0),
        (INVALID_COMMAND, TurnStage.TURN_FAILED, "server_failed", 23),
        (MISSING_ID, TurnStage.TURN_FAILED, TurnFailure.INVALID_START, 0),
        (
            INVALID_SUMMARY,
            TurnStage.RESPONSE_INVALID,
            TurnFailure.INVALID_COMPLETION,
            0,
        ),
        (
            observed(item(None)),
            TurnStage.ITEM_INVALID,
            MessageFailure.INVALID_MESSAGE,
            0,
        ),
        (WRONG_TURN, TurnStage.TURN_FAILED, TurnFailure.IDENTITY_MISMATCH, 0),
        (
            INVALID_COMPLETION,
            TurnStage.RESPONSE_INVALID,
            TurnFailure.INVALID_COMPLETION,
            0,
        ),
        (DUPLICATE_MESSAGE, TurnStage.TURN_FAILED, MessageFailure.DUPLICATE_MESSAGE, 0),
        (INVALID_USAGE, TurnStage.TURN_FAILED, UsageFailure.INVALID_SNAPSHOT, 0),
        (
            INVALID_ERROR,
            TurnStage.TURN_FAILED,
            NativeErrorFailure.INVALID_NOTIFICATION,
            0,
        ),
        (b"[]\n", TurnStage.RESPONSE_INVALID, RpcFailure.INVALID_FRAME, 0),
    ],
    ids=[
        "command",
        "nonzero",
        "missing-turn-id",
        "summary",
        "notification",
        "wrong-turn",
        "invalid-completion",
        "duplicate-message",
        "usage",
        "error",
        "invalid-frame",
    ],
)
@pytest.mark.asyncio
async def test_workspace_keeps_protocol_and_process_failures(
    tmp_path: Path,
    frames: bool,
    answer: bytes | dict[str, object],
    stage: TurnStage,
    reason: str,
    code: int,
) -> None:
    root = tmp_path.resolve()
    home, workspace = root / "home", root / "workspace"
    video = VideoInput("frames") if frames else None
    images = video.prepare((Frame(0, JPEG_FRAME),), root) if video else ()
    gate = server(
        root,
        home,
        workspace,
        "complete",
        images=images,
        answer_frames=answer if isinstance(answer, bytes) else b"",
        turn_reply=answer if isinstance(answer, dict) else STARTED,
        script=SERVER + (f"\nraise SystemExit({code})\n" if code else ""),
    )

    with pytest.raises(PersonalTurnError) as refused:
        await run_gated_chatgpt_turn(
            gate,
            home=home,
            workspace=AgentWorkspace(
                workspace, images, (), "/usr/bin:/bin", False, video=video
            ),
            scratch=root / "scratch",
            prompt="first run",
            output_schema={"type": "object"},
            sink=PersonalUsageSink(),
            deadline=asyncio.get_running_loop().time() + 10,
            stop=asyncio.Event(),
        )

    assert gate.closed
    assert gate.returncode == code
    assert refused.value.stage is stage
    assert refused.value.args == (reason,)


@pytest.mark.parametrize("early_echo", [True, False])
@pytest.mark.asyncio
async def test_direct_string_path_contract_requires_frames_before_model_turn(
    tmp_path: Path,
    early_echo: bool,
) -> None:
    source = tmp_path.resolve() / "0.webm"
    source.write_bytes(b"private-video")
    video = VideoInput("native", "video-understanding", source)
    workspace = replace(CODING, mcp=True, video=video)
    profile = configuration("")
    config = fields(profile["config"])
    fields(config["features"])["apps"] = True
    config["mcp_servers"] = {"local": {"command": "private-command", "enabled": True}}
    config["plugins"] = {PLUGIN: {"enabled": True}}
    profile["origins"] = {"mcp_servers.local.command": {"name": {"type": "user"}}}
    inactive: dict[str, object] = {
        "name": "local",
        "runtimeStatus": "disabled",
        "tools": {},
    }
    inspection = inspection_thread()
    started_notice = frame(
        {"method": "thread/started", "params": {"thread": inspection["thread"]}}
    )
    target = {"threadId": INSPECTION, "server": "codex_apps", "environmentId": "local"}
    capture = capture_for(TRACE_VERSION, "codex", team=False)
    assert capture is not None

    with observing(capture):
        async with wire() as connection:
            task = start(connection, PersonalUsageSink(), coding=workspace)
            await request(connection, "initialize")
            await connection.send(
                reply(
                    1,
                    {
                        "userAgent": f"kora/{CODEX_VERSION} (test)",
                        "platformFamily": "unix",
                        "platformOs": "linux" if sys.platform == "linux" else "macos",
                        "codexHome": str(HOME),
                    },
                )
            )
            await request(connection, "initialized")
            await request(connection, "account/read")
            await connection.send(
                reply(2, {"requiresOpenaiAuth": True, "account": {"type": "chatgpt"}})
            )
            await request(connection, "config/read")
            await connection.send(reply(3, profile))
            assert await request(connection, "plugin/installed") == {"cwds": []}
            await connection.send(reply(4, {"marketplaces": [plugin()]}))
            assert await request(connection, "plugin/read") == {
                "pluginName": "sample",
                "marketplacePath": MARKET,
            }
            await connection.send(reply(5, {"plugin": detail()}))
            before = await request(connection, "app/installed")
            other = APP | {"id": "other"}
            await connection.send(reply(6, {"apps": [APP, other]}))
            first = await request(connection, "thread/start")
            await connection.send(
                frame(
                    {
                        "method": "remoteControl/status/changed",
                        "params": {"status": "disabled"},
                    }
                ),
                frame({"method": "warning", "params": {"message": "ok"}}),
                started_notice,
                mcp_update("codex_apps", "starting", thread_id=INSPECTION),
                reply(7, inspection),
                thread_status(IDLE, INSPECTION),
                mcp_update("codex_apps", "ready", thread_id=INSPECTION),
            )
            installed = await request(connection, "app/installed")
            await connection.send(
                reply(8, {"apps": [APP, other | {"enabled": False, "callable": False}]})
            )
            for index, state in enumerate(("starting", "connected"), 9):
                assert await request(connection, "mcpServerStatus/list") == {
                    "threadId": INSPECTION,
                    "limit": 128,
                    "detail": "toolsAndAuthOnly",
                }
                await connection.send(
                    reply(
                        index, {"data": [catalog(state), inactive], "nextCursor": None}
                    )
                )
            assert await request(connection, "mcpServerStatus/list") == {
                "threadId": INSPECTION,
                "serverName": "codex_apps",
                "environmentId": "local",
                "connectorId": CONNECTOR,
                "detail": "toolsAndAuthOnly",
                "limit": 128,
            }
            await connection.send(
                reply(11, {"data": [inventory()], "nextCursor": None})
            )
            get = await request(connection, "mcpServer/tool/call")
            await connection.send(reply(12, metadata()), started_notice)
            view = await request(connection, "mcpServer/tool/call")
            await connection.send(reply(13, result(LABEL, IMAGE)))
            second = await isolated_request(connection, "local")
            await connection.send(reply(14, isolated_response()))
            assert await request(connection, "mcpServerStatus/list") == {
                "threadId": THREAD_ID,
                "limit": 128,
            }
            await connection.send(reply(15, {"data": [], "nextCursor": None}))
            model = await request(connection, "turn/start")
            echo = observed(
                {"type": "userMessage", "id": "echo", "content": model["input"]}
            )
            ack = moderation_metadata() + reply(16, STARTED)
            if early_echo:
                await connection.send(echo, ack, ANSWER)
            else:
                await connection.send(ack, echo, ANSWER)
            turn = await task
    trace = capture.finish()

    assert first["ephemeral"]
    assert before == {"forceRefresh": False}
    assert first["config"] == {
        "apps.other.enabled": False,
        "mcp_servers.local.enabled": False,
        "plugins.sample@local.mcp_servers.extension.enabled": False,
        "plugins.sample@local.mcp_servers.shared.enabled": False,
    }
    assert installed == {"threadId": INSPECTION, "forceRefresh": False}
    assert get == {**target, "tool": METADATA, "arguments": {"path": str(source)}}
    assert view == {
        **target,
        "tool": VIEW,
        "arguments": {
            "source_ref": REFERENCE,
            "start": 0,
            "end": 24.48,
            "fps": 4 / 24.48,
            "resolution": 512,
            "modalities": ["frames"],
        },
    }
    for private in (PROMPT, video.description, REFERENCE, str(source), ENCODED):
        assert private not in str(second)
    assert "private-command" not in str(second)
    assert model["threadId"] == THREAD_ID
    assert model["input"] == [
        {"type": "text", "text": PROMPT + "\n\n" + video.description},
        {"type": "localImage", "path": str(source.with_name("frame-1.jpg"))},
    ]
    assert not source.exists()
    assert video.delivered
    assert turn.result.output
    assert "native (video-understanding)" in video.description
    assert "video tool returned timestamped frames" in video.description
    assert "1.720000 s SHA-256 " + sha256(JPEG_FRAME).hexdigest() in video.description
    assert trace
    assert trace.turns[0].text == video.description
    assert [item.text for item in trace.turns if item.role == "user"] == [
        video.description
    ]
    assert PROMPT.splitlines()[0].encode() not in trace.payload
    for private in (REFERENCE, str(source), ENCODED, "private-video"):
        assert private not in str(model)
        assert private.encode() not in trace.payload


@pytest.mark.parametrize(
    "workspace",
    [
        replace(CODING, images=(Path("/extra.jpg"),)),
        replace(CODING, skills=(Path("/extra/SKILL.md"),)),
        replace(CODING, media=(Path("/extra.mp4"),)),
        replace(CODING, mcp_servers=("extra",)),
    ],
)
@pytest.mark.asyncio
async def test_native_video_refuses_unrelated_inputs_before_inspection(
    workspace: AgentWorkspace, tmp_path: Path
) -> None:
    source = tmp_path.resolve() / "0.webm"
    source.write_bytes(b"private-video")
    video = VideoInput("native", "video-understanding", source)
    workspace = replace(workspace, mcp=True, video=video)
    profile = configuration("")
    fields(fields(profile["config"])["features"])["apps"] = True
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, workspace, SCRATCH, None, home=HOME)
        )
        await request(connection, "config/read")

        await connection.send(reply(1, profile))
        with pytest.raises(VideoRefused):
            await task

        assert await remaining_bytes(connection) == b""
        assert source.exists()
        assert not video.delivered


@pytest.mark.parametrize(
    "source_kind",
    ["before-reply", "after-reply", "reply"],
)
@pytest.mark.parametrize(
    "changes",
    [
        *(pytest.param(data, id=name) for name, data in INSPECTION_SNAPSHOTS.items()),
        pytest.param({"ephemeral": False}, id="persistent"),
        pytest.param({"path": "/private/thread.jsonl"}, id="path"),
        pytest.param({"cwd": "/different"}, id="cwd"),
        pytest.param({"id": THREAD_ID, "sessionId": THREAD_ID}, id="thread"),
        pytest.param({"modelProvider": "other"}, id="provider"),
        pytest.param({"parentThreadId": THREAD_ID}, id="parent"),
        pytest.param({"forkedFromId": THREAD_ID}, id="fork"),
        pytest.param({"attachedToThreadId": THREAD_ID}, id="attached"),
        pytest.param({"sessionId": THREAD_ID}, id="session"),
        pytest.param({"preview": None}, id="preview-null"),
        pytest.param({"preview": 123}, id="preview-number"),
        pytest.param(
            {"details": [{"thread": {"preview": "prior conversation"}}]},
            id="nested-thread",
        ),
    ],
)
@pytest.mark.asyncio
async def test_contradictory_inspection_snapshot_blocks_disclosure(
    tmp_path: Path, source_kind: str, changes: dict[str, object]
) -> None:
    source = tmp_path.resolve() / "0.webm"
    source.write_bytes(b"private-video")
    video = VideoInput("native", "video-understanding", source)
    workspace = replace(CODING, mcp=True, video=video)
    started = inspection_thread()
    snapshot = fields(started["thread"])
    if source_kind == "reply":
        payload = reply(4, started | {"thread": snapshot | changes})
    else:
        conflict = frame(
            {"method": "thread/started", "params": {"thread": snapshot | changes}}
        )
        ack = reply(4, started)
        payload = conflict + ack if source_kind == "before-reply" else ack + conflict
    ready = mcp_update("codex_apps", "ready", thread_id=INSPECTION)
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, workspace, SCRATCH, None, home=HOME)
        )
        await request(connection, "config/read")
        await connection.send(reply(1, configuration("inactive_extensions")))
        await request(connection, "plugin/installed")
        await connection.send(reply(2, {"marketplaces": []}))
        await request(connection, "app/installed")
        await connection.send(reply(3, {"apps": [APP]}))
        await request(connection, "thread/start")

        connection.reader.feed_data(payload + ready)
        connection.reader.feed_eof()
        with pytest.raises(VideoRefused):
            await task

        assert await remaining_bytes(connection) == b""
        assert video.source == source
        assert source.read_bytes() == b"private-video"
        assert not video.hashes


@pytest.mark.parametrize("phase", ["initialize", "config", "thread"])
@pytest.mark.asyncio
async def test_native_startup_rejects_turn_evidence_before_inventory(
    tmp_path: Path, phase: str
) -> None:
    source = tmp_path.resolve() / "0.webm"
    source.write_bytes(b"private-video")
    video = VideoInput("native", "video-understanding", source)
    workspace = replace(CODING, mcp=True, video=video)
    conflict = moderation_metadata(threadId=INSPECTION)
    async with wire() as connection:
        if phase == "initialize":
            task = start(connection, PersonalUsageSink(), coding=workspace)
            await request(connection, "initialize")
        else:
            call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
            task = connection.start(
                start_chatgpt_thread(call, workspace, SCRATCH, None, home=HOME)
            )
            await request(connection, "config/read")
            if phase == "thread":
                await connection.send(reply(1, configuration("inactive_extensions")))
                await request(connection, "plugin/installed")
                await connection.send(reply(2, {"marketplaces": []}))
                await request(connection, "app/installed")
                await connection.send(reply(3, {"apps": [APP]}))
                await request(connection, "thread/start")
                started = thread("")
                fields(started["thread"]).update(id=INSPECTION, status=ACTIVE)
                conflict = reply(4, started)

        await connection.send(conflict)
        connection.peer_writer.write_eof()
        with pytest.raises(VideoRefused):
            await task

        assert await remaining_bytes(connection) == b""
        assert source.exists()
        assert not video.delivered


@pytest.mark.asyncio
async def test_early_echo_cannot_confirm_frames_on_mismatched_turn(
    tmp_path: Path,
) -> None:
    video = VideoInput("frames")
    images = video.prepare((Frame(0, JPEG_FRAME),), tmp_path)
    capture = capture_for(TRACE_VERSION, "codex", team=False)
    assert capture is not None
    session = AppServerTurnSession(THREAD_ID, max_messages=2, max_tools=2)
    wrong_turn = frame(
        {
            "method": "item/completed",
            "params": {
                "threadId": THREAD_ID,
                "turnId": "different",
                "item": {"type": "agentMessage", "id": "answer", "text": "private"},
            },
        }
    )

    with observing(capture):
        async with wire() as connection:
            task = connection.start(
                session.run(
                    connection.rpc,
                    prompt=PROMPT + "\n\n" + video.description,
                    images=images,
                    on_started=lambda _: video.confirm(),
                    deadline=future_deadline(),
                )
            )
            model = await request(connection, "turn/start")
            echo = observed(
                {"type": "userMessage", "id": "echo", "content": model["input"]}
            )
            await connection.send(echo, wrong_turn, reply(1, STARTED))
            with pytest.raises(MessageRefused) as refused:
                await task
    trace = capture.finish()

    assert refused.value.reason is MessageFailure.IDENTITY_MISMATCH
    assert not video.delivered
    assert trace is None


@pytest.mark.asyncio
async def test_native_inspection_supplies_all_required_arguments(
    tmp_path: Path,
) -> None:
    source = tmp_path.resolve() / "private.webm"
    source.write_bytes(b"private-video")
    video = VideoInput("native", "video-understanding", source)
    row = inventory()
    tools = fields(row["tools"])
    fields(tools[METADATA])["inputSchema"] = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "upload_id": {"type": "string"},
        },
        "required": ["path"],
        "additionalProperties": False,
    }
    properties = {
        "source_ref": {"type": "string", "minLength": 1},
        "start": {"type": "integer", "const": 0},
        "end": {"type": "number", "exclusiveMinimum": 0, "maximum": 10800},
        "fps": {"type": "number", "exclusiveMinimum": 0, "maximum": 1},
        "resolution": {"type": "integer", "enum": [256, 512]},
        "modalities": {"type": "array", "items": {"enum": ["frames"]}},
    }
    fields(tools[VIEW])["inputSchema"] = {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }
    calls: list[object] = []

    async def call(method: str, params: dict[str, object]) -> dict[str, object]:
        if method == "app/installed":
            return {"apps": [APP]}
        if method == "mcpServerStatus/list":
            return {"data": [row], "nextCursor": None}
        assert method == "mcpServer/tool/call"
        calls.append(params["tool"])
        return metadata() if params["tool"] == METADATA else result(LABEL, IMAGE)

    images = await inspect_video(
        call, INSPECTION, video, lambda rows: check_servers(rows, frozenset())
    )

    assert calls == [METADATA, VIEW]
    assert [image.read_bytes() for image in images] == [JPEG_FRAME]
    assert not source.exists()


async def pending_tool(
    connection: Wire, call: StartupCall, video: VideoInput, tool: str
) -> tuple[asyncio.Task[tuple[Path, ...]], bytes]:
    listing = {"data": [inventory()], "nextCursor": None}
    startup = video_startup(str(CODING.root))
    startup.bind_snapshot(inspection_thread())
    startup.ready = True
    call.observe = startup.observe
    task = connection.start(
        inspect_video(
            call, INSPECTION, video, lambda rows: check_servers(rows, frozenset())
        )
    )
    await request(connection, "app/installed")
    await connection.send(reply(1, {"apps": [APP]}))
    await request(connection, "mcpServerStatus/list")
    await connection.send(reply(2, listing))
    await request(connection, "mcpServerStatus/list")
    response = reply(3, listing)
    if tool == VIEW:
        await connection.send(response)
        get = await request(connection, "mcpServer/tool/call")
        assert get["tool"] == METADATA
        assert get["arguments"] == {"path": str(video.source)}
        response = reply(4, metadata())
    return task, response


@pytest.mark.parametrize("next_tool", [METADATA, VIEW])
@pytest.mark.parametrize("boundary", [False, True], ids=["buffered", "read-boundary"])
@pytest.mark.parametrize(
    "conflict",
    [
        pytest.param(
            mcp_update("codex_apps", "failed", thread_id=INSPECTION), id="mcp"
        ),
        *(pytest.param(data, id=name) for name, data in INSPECTION_FAILURES.items()),
        *(
            pytest.param(thread_started(id=INSPECTION, **changes), id=name)
            for name, changes in INSPECTION_SNAPSHOTS.items()
        ),
        pytest.param(completed(thread=INSPECTION), id="completion"),
        pytest.param(thread_status(ACTIVE, INSPECTION), id="active"),
        pytest.param(
            frame(
                {
                    "method": "thread/status/changed",
                    "params": {
                        "threadId": INSPECTION,
                        "status": IDLE,
                        "thread": {"preview": "prior conversation"},
                    },
                }
            ),
            id="status-nested-thread",
        ),
        pytest.param(
            frame(
                {
                    "method": "warning",
                    "params": {"thread": {"preview": "prior conversation"}},
                }
            ),
            id="warning-nested-thread",
        ),
        pytest.param(
            frame(
                {
                    "method": "warning",
                    "params": {
                        "details": [{"thread": {"preview": "prior conversation"}}]
                    },
                }
            ),
            id="warning-deep-nested-thread",
        ),
        pytest.param(thread_started(id=INSPECTION, turns=HISTORY), id="history"),
        pytest.param(
            thread_started(id=INSPECTION, preview=None), id="malformed-preview"
        ),
        pytest.param(
            frame({"method": "warning", "params": {"turnId": None}}), id="turn-id"
        ),
        pytest.param(
            frame({"method": "warning", "params": {"details": [{"turnId": TURN}]}}),
            id="nested-turn-id",
        ),
        *(
            pytest.param(
                frame({"method": method, "params": {"threadId": INSPECTION}}),
                id=method,
            )
            for method in (
                "error",
                "thread/tokenUsage/updated",
                "turn/plan/updated",
                "item/started",
                "item/agentMessage/delta",
                "model/rerouted",
            )
        ),
    ],
)
@pytest.mark.asyncio
async def test_buffered_startup_conflict_blocks_native_tool(
    tmp_path: Path, next_tool: str, boundary: bool, conflict: bytes
) -> None:
    source = tmp_path.resolve() / "private.webm"
    source.write_bytes(b"private-video")
    video = VideoInput("native", "video-understanding", source)
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task, response = await pending_tool(connection, call, video, next_tool)
        if boundary:
            response = response.rjust(READ_SIZE)
            assert len(response) == READ_SIZE

        connection.reader.feed_data(response + conflict)
        with pytest.raises(VideoRefused):
            await task

        assert await remaining_bytes(connection) == b""
        assert source.exists()
        assert not video.hashes
        assert not video.delivered


@pytest.mark.parametrize("tool", [METADATA, VIEW])
@pytest.mark.parametrize("failure", INSPECTION_FAILURES)
@pytest.mark.asyncio
async def test_turn_evidence_while_waiting_for_inspection_reply(
    tmp_path: Path, tool: str, failure: str
) -> None:
    source = tmp_path.resolve() / "private.webm"
    source.write_bytes(b"private-video")
    video = VideoInput("native", "video-understanding", source)
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task, response = await pending_tool(connection, call, video, tool)
        await connection.send(response)
        sent = await request(connection, "mcpServer/tool/call")
        assert sent["tool"] == tool

        await connection.send(INSPECTION_FAILURES[failure])
        connection.peer_writer.write_eof()
        with pytest.raises(VideoRefused):
            await task

        assert await remaining_bytes(connection) == b""
        assert source.exists()
        assert not video.hashes
        assert not video.delivered


@pytest.mark.parametrize("tool", [METADATA, VIEW])
@pytest.mark.asyncio
async def test_stop_before_inspection_write_remains_a_stop(
    tmp_path: Path, tool: str
) -> None:
    source = tmp_path.resolve() / "private.webm"
    source.write_bytes(b"private-video")
    video = VideoInput("native", "video-understanding", source)
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task, response = await pending_tool(connection, call, video, tool)

        call.stop.set()
        connection.reader.feed_data(response)
        with pytest.raises(TurnError) as stopped:
            await task

        assert stopped.value.reason is TurnFailure.STOP_BEFORE_START
        assert await remaining_bytes(connection) == b""
        assert source.exists()
        assert not video.delivered


@pytest.mark.parametrize("tool", [METADATA, VIEW])
@pytest.mark.parametrize(
    "failure", [RpcFailure.DEADLINE, RpcFailure.DISCONNECTED, RpcFailure.TRUNCATED]
)
@pytest.mark.asyncio
async def test_inspection_keeps_transport_failures(
    tmp_path: Path, tool: str, failure: RpcFailure
) -> None:
    source = tmp_path.resolve() / "private.webm"
    source.write_bytes(b"private-video")
    video = VideoInput("native", "video-understanding", source)
    now = asyncio.get_running_loop().time()
    async with wire(clock=lambda: now) as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task, response = await pending_tool(connection, call, video, tool)
        await connection.send(response)
        sent = await request(connection, "mcpServer/tool/call")
        assert sent["tool"] == tool

        if failure is RpcFailure.DEADLINE:
            now = call.deadline
            await connection.send(reply(4 if tool == METADATA else 5, {}))
        else:
            if failure is RpcFailure.TRUNCATED:
                await connection.send(b"{")
            connection.peer_writer.write_eof()
        with pytest.raises(RpcError) as raised:
            await task

        assert raised.value.reason is failure
        assert await remaining_bytes(connection) == b""
        assert source.exists()
        assert not video.hashes
        assert not video.delivered


@pytest.mark.parametrize(
    ("name", "change"),
    [
        *(
            (tool, change)
            for tool, key in ((METADATA, "path"), (VIEW, "source_ref"))
            for change in (
                "file_params",
                "missing_schema",
                {"properties": {key: {"type": "object"}}},
                {"properties": {key: {"type": "string", "maxLength": 0}}},
                {"required": [key, "upload_id"]},
                {"required": key},
                {"required": [key, 42]},
                {"required": [key, key]},
            )
        ),
        (METADATA, {"allOf": [{"required": ["upload_id"]}]}),
        (VIEW, {"type": "array"}),
        (VIEW, {"properties": []}),
        (VIEW, {"additionalProperties": False}),
        (VIEW, {"properties": {"fps": {"type": "integer"}}}),
        (VIEW, {"properties": {"end": {"type": "string"}}}),
        (VIEW, {"properties": {"end": {"maximum": 60}}}),
        (VIEW, {"properties": {"resolution": {"maximum": 256}}}),
        (VIEW, {"properties": {"modalities": {"items": {"enum": ["audio"]}}}}),
        (VIEW, {"allOf": [{"required": ["upload_id"]}]}),
    ],
)
@pytest.mark.asyncio
async def test_upload_transport_refused_before_sending_path(
    tmp_path: Path, name: str, change: str | dict[str, object]
) -> None:
    source = tmp_path.resolve() / "private.webm"
    source.write_bytes(b"private-video")
    video = VideoInput("native", "video-understanding", source)
    row = inventory()
    tool = fields(fields(row["tools"])[name])
    if isinstance(change, dict):
        fields(tool["inputSchema"]).update(change)
    elif change == "file_params":
        fields(tool["_meta"])["openai/fileParams"] = [
            "path" if name == METADATA else "source_ref"
        ]
    else:
        del tool["inputSchema"]
    requests: list[str] = []

    async def call(method: str, params: dict[str, object]) -> dict[str, object]:
        requests.append(method)
        assert str(source) not in str(params)
        if method == "app/installed":
            return {"apps": [APP]}
        assert method == "mcpServerStatus/list"
        return {"data": [row], "nextCursor": None}

    with pytest.raises(VideoRefused):
        await inspect_video(
            call, INSPECTION, video, lambda rows: check_servers(rows, frozenset())
        )

    assert requests == ["app/installed", "mcpServerStatus/list", "mcpServerStatus/list"]
    assert not video.delivered
    assert not video.description
    assert source.exists()


@pytest.mark.parametrize("stage", [METADATA, VIEW, "native", "frames", "workspace"])
@pytest.mark.parametrize("action", ["stop", "cancel"])
@pytest.mark.asyncio
async def test_stalled_inspection_or_turn_start_is_cancelled_and_reaped(
    tmp_path: Path, stage: str, action: str
) -> None:
    root = tmp_path.resolve()
    home, workspace = root / "home", root / "workspace"
    marker = root / "waiting"
    source = root / "0.webm"
    images: tuple[Path, ...] = ()
    native = stage in (METADATA, VIEW, "native")
    if native:
        source.write_bytes(b"private-video")
        video = VideoInput("native", "video-understanding", source)
        script = NATIVE_TURN_START if stage == "native" else INSPECTION_STARTUP
        if stage == VIEW:
            script += f"""
respond(10, {metadata()!r})
assert request("mcpServer/tool/call")["tool"] == {VIEW!r}
"""
    else:
        script = WORKSPACE_STARTUP
        video = VideoInput("frames") if stage == "frames" else None
        if video:
            images = video.prepare((Frame(0, JPEG_FRAME),), root)
    script += f"""
import signal
with open({str(marker)!r}, "x"):
    pass
signal.pause()
"""
    gate = server(
        root, home, workspace, stage, prompt=PROMPT, images=images, script=script
    )
    stop = asyncio.Event()
    closure = local_closure(root)
    task = asyncio.create_task(
        run_gated_chatgpt_turn(
            gate,
            home=home,
            workspace=AgentWorkspace(
                workspace, images, (), "/usr/bin:/bin", native, video=video
            ),
            scratch=root / "scratch",
            prompt=PROMPT,
            output_schema={"type": "object"},
            sink=PersonalUsageSink(),
            deadline=asyncio.get_running_loop().time() + 900,
            stop=stop,
            closure=closure,
        )
    )

    try:
        async with asyncio.timeout(10):
            while not marker.exists():
                if task.done():
                    await task
                    pytest.fail("Peer finished without waiting")
                await asyncio.sleep(0.01)
            assert closure.evidence is None

        async with asyncio.timeout(4):
            if action == "stop":
                stop.set()
                with pytest.raises(PersonalTurnError, match="turn_stop_before_start"):
                    await task
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert gate.closed
    assert gate.returncode == -signal.SIGKILL
    assert closure.evidence is not None
    assert isinstance(closure.evidence.runtime, TerminationReceipt)
    assert not owned_tasks()
    if video is not None:
        assert not video.delivered
        assert bool(video.hashes) == (stage in ("native", "frames"))
    assert source.exists() == (stage in (METADATA, VIEW))


@pytest.mark.parametrize("damage", ["substitute", "missing"])
@pytest.mark.asyncio
async def test_unverified_codex_frame_is_a_delivery_failure(
    tmp_path: Path, damage: str
) -> None:
    root = tmp_path.resolve()
    home, workspace = root / "home", root / "workspace"
    video = VideoInput("frames")
    images = video.prepare((Frame(0, JPEG_FRAME),), root)
    images[0].unlink()
    if damage == "substitute":
        images[0].write_bytes(JPEG_FRAME.replace(b"JFIF", b"JFI2"))
    gate = server(root, home, workspace, "refuse_delivery")

    with pytest.raises(PersonalTurnError) as refused:
        await run_gated_chatgpt_turn(
            gate,
            home=home,
            workspace=AgentWorkspace(
                workspace, images, (), "/usr/bin:/bin", False, video=video
            ),
            scratch=root / "scratch",
            prompt=video.description,
            output_schema={"type": "object"},
            sink=PersonalUsageSink(),
            deadline=asyncio.get_running_loop().time() + 10,
            stop=asyncio.Event(),
        )

    assert refused.value.stage is TurnStage.MEDIA_DELIVERY
    assert refused.value.codex_refusal is None
    assert not video.delivered
    assert gate.closed
    assert gate.returncode == 0


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "additional_app",
        "additional_server",
        "disabled",
        "logged_out",
        "other_connector",
        "tool_alias",
        "writable_target",
        "filtered_mismatch",
        "filtered_const_type",
        "filtered_other_connector",
        "filtered_extra_server",
        "filtered_paged",
        "filtered_environment",
        "other_server",
        "other_plugin",
        "failed",
        "no_tool",
        "paged",
        "metadata_only",
        "metadata_error",
        "metadata_error_with_ref",
        "no_ref",
        "no_timestamp",
        "no_image",
        "out_of_range",
        "bad_image",
        "header_only",
        "error",
    ],
)
@pytest.mark.asyncio
async def test_unverified_native_video_never_reaches_model(
    tmp_path: Path, fault: str
) -> None:
    source = tmp_path.resolve() / "0.webm"
    video = VideoInput("native", "video-understanding", source)
    source.write_bytes(b"video")
    row = inventory(wrong=fault == "other_connector")
    failures: dict[str, dict[str, object]] = {
        "other_server": {"name": "local"},
        "other_plugin": {"pluginId": "untrusted"},
        "failed": {"runtimeStatus": "failed"},
        "logged_out": {"authStatus": "notLoggedIn"},
        "no_tool": {"tools": {}},
    }
    row.update(failures.get(fault, {}))
    tools = fields(row.get("tools"))
    if fault == "tool_alias":
        tools["foreign"] = tools[VIEW]
    if fault == "writable_target":
        fields(tools[VIEW])["annotations"] = {"readOnlyHint": False}
    if fault == "filtered_const_type":
        fields(fields(tools[VIEW])["inputSchema"])["properties"] = {
            "start": {"const": False}
        }
    calls: list[str] = []

    async def call(method: str, params: dict[str, object]) -> dict[str, object]:
        if method == "app/installed":
            return {
                "apps": []
                if fault == "missing"
                else [APP, APP | {"id": "other"}]
                if fault == "additional_app"
                else [APP | {"enabled": fault != "disabled"}]
            }
        if method == "mcpServerStatus/list":
            if "connectorId" in params:
                filtered = inventory(wrong=fault == "other_connector")
                if fault == "writable_target":
                    fields(fields(filtered["tools"])[VIEW])["annotations"] = {
                        "readOnlyHint": False
                    }
                if fault == "filtered_mismatch":
                    fields(fields(filtered["tools"])[VIEW])["name"] = METADATA
                if fault == "filtered_const_type":
                    view = fields(fields(filtered["tools"])[VIEW])
                    fields(view["inputSchema"])["properties"] = {"start": {"const": 0}}
                if fault == "filtered_other_connector":
                    filtered = catalog()
                if fault == "filtered_environment":
                    filtered["environmentId"] = "elsewhere"
                return {
                    "data": [filtered, row]
                    if fault == "filtered_extra_server"
                    else [filtered],
                    "nextCursor": "next" if fault == "filtered_paged" else None,
                }
            rows = [row]
            if fault == "additional_server":
                rows.append(
                    {"name": "unexpected", "runtimeStatus": "connected", "tools": {}}
                )
            return {"data": rows, "nextCursor": "next" if fault == "paged" else None}
        assert method == "mcpServer/tool/call"
        calls.append(str(params["tool"]))
        if params["tool"] == METADATA:
            if fault in {"metadata_error", "metadata_error_with_ref"}:
                failure = {"error_code": "INVALID_ARGUMENT", "message": str(source)}
                return {
                    "isError": True,
                    "structuredContent": failure,
                    "content": [header(**failure)]
                    if fault == "metadata_error"
                    else metadata()["content"],
                }
            return (
                {"content": [header(duration_seconds=1)]}
                if fault == "no_ref"
                else metadata()
            )
        return {
            "metadata_only": metadata(),
            "no_timestamp": result(header(), IMAGE),
            "no_image": result(LABEL),
            "out_of_range": result(
                LABEL | {"text": "Frame at 24.480000 seconds."}, IMAGE
            ),
            "bad_image": result(LABEL, IMAGE | {"data": "YQ=="}),
            "header_only": result(
                LABEL, IMAGE | {"data": base64.b64encode(JPEG_HEADER_ONLY).decode()}
            ),
            "error": result(LABEL, IMAGE) | {"isError": True},
        }[fault]

    with pytest.raises(ChatGPTRefused) as error:
        await inspect_video(
            call, INSPECTION, video, lambda rows: check_servers(rows, frozenset())
        )

    assert not video.delivered
    assert not video.hashes
    assert not video.description
    assert REFERENCE not in str(error.value)
    assert str(source) not in str(error.value)
    assert "INVALID_ARGUMENT" not in str(error.value)
    assert source.exists()
    if fault in {
        "metadata_only",
        "no_timestamp",
        "no_image",
        "out_of_range",
        "bad_image",
        "header_only",
        "error",
    }:
        assert calls == [METADATA, VIEW]
    elif fault in {"no_ref", "metadata_error", "metadata_error_with_ref"}:
        assert calls == [METADATA]
    else:
        assert calls == []


@pytest.mark.parametrize(
    "setting",
    [
        {"features": {"plugins": False}},
        {"apps": {"_default": {"default_tools_approval_mode": "prompt"}}},
        {"apps": {CONNECTOR: {"default_tools_enabled": False}}},
        {"apps": {CONNECTOR: {"enabled": False}}},
        {"apps": {CONNECTOR: {"tools": {VIEW: {"enabled": False}}}}},
        {"apps": {CONNECTOR: {"tools": {VIEW: {"approval_mode": "prompt"}}}}},
    ],
)
def test_disabled_app_or_tool_cannot_be_activated(setting: dict[str, object]) -> None:
    video = VideoInput("native", "video-understanding", Path("/0.webm"))

    with pytest.raises(VideoRefused):
        require_profile(video, setting, {}, (), frozenset())

    assert video.source is not None
    assert not video.delivered


@pytest.mark.parametrize(
    ("name", "plugin_id", "thread", "status"),
    [
        ("unknown", None, INSPECTION, "starting"),
        ("codex_apps", "untrusted@local", INSPECTION, "ready"),
        ("codex_apps", None, THREAD_ID, "ready"),
        ("codex_apps", None, INSPECTION, "failed"),
    ],
)
def test_native_startup_only_accepts_the_bound_app_server(
    name: str, plugin_id: str | None, thread: str, status: str
) -> None:
    startup = video_startup(str(CODING.root))
    startup.observe(
        Notification(
            "mcpServer/startupStatus/updated",
            {
                "name": "codex_apps",
                "status": "starting",
                "threadId": INSPECTION,
            },
            None,
        )
    )
    notice = Notification(
        "mcpServer/startupStatus/updated",
        {
            "name": name,
            "pluginId": plugin_id,
            "status": status,
            "threadId": thread,
        },
        None,
    )

    with pytest.raises(VideoRefused):
        startup.observe(notice)

    assert not startup.ready
