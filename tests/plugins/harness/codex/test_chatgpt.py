import asyncio
import hashlib
import json
import select
import signal
import subprocess
import sys
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kora.conformance.harness import ConformanceSink, Trace
from kora.plugins.harness.codex.app_server_rpc import Notification, RpcError, RpcFailure
from kora.plugins.harness.codex.app_server_turn import TurnError, TurnFailure
from kora.plugins.harness.codex.chatgpt import (
    PERSONAL_ENABLED,
    TEAM_DISABLED,
    ChatGPTFailure,
    ChatGPTRefused,
    ChatGPTTurn,
    StartupCall,
    ephemeral_thread,
    run_chatgpt_turn,
    start_chatgpt_thread,
)
from kora.plugins.harness.codex.launch_configuration import (
    CODEX_VERSION,
    MODEL_PROVIDER,
    CodexLaunchProfile,
)
from kora.plugins.harness.codex.personal import verify_binary
from kora.plugins.harness.codex.selected_startup import fields
from kora.plugins.harness.codex.usage_events import UsageStamp
from kora.plugins.harness.video import Frame, VideoInput
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.harness import UsageEvent
from kora.runner.identity import NativeIdentityReader
from kora.runner.usage import UsageLedger
from tests.plugins.harness.codex.live_chatgpt import (
    CheckFailed,
    checked_report,
    finish,
    group_quiet,
    verified_copy,
)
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
from tests.plugins.harness.codex.test_app_server_turn_stop import owned_tasks
from tests.plugins.harness.codex.test_app_server_usage import FIRST, notice
from tests.plugins.harness.codex.test_selected_startup import (
    PRIVATE_CANARY,
    THREAD_ID,
    remaining_bytes,
)
from tests.plugins.harness.codex.wire_fixture import Wire, future_deadline, wire
from tests.plugins.harness.test_coding_media import JPEG_FRAME

HOME = Path("/fixture/codex")
WORK = Path("/fixture/work")
SCRATCH = Path("/fixture/scratch")
WORKSPACE = AgentWorkspace(WORK, (), (), "/usr/bin:/bin", False)
TEAM_PROFILE = CodexLaunchProfile(
    "fixture", "https://responses.example/v1", "workspace-write"
)
TAGS = '{"M1":"delivery","M2":"billing","M3":"delivery","M4":"delivery"}'


def start(
    connection: Wire,
    stop: asyncio.Event,
    sink: ConformanceSink,
    *,
    workspace: AgentWorkspace = WORKSPACE,
    profile: CodexLaunchProfile | None = None,
) -> asyncio.Task[ChatGPTTurn]:
    async def authorize() -> None:
        return None

    return connection.start(
        run_chatgpt_turn(
            connection.rpc,
            home=HOME,
            workspace=workspace,
            scratch=SCRATCH,
            prompt="Classify the messages",
            output_schema={"type": "object"},
            deadline=future_deadline(),
            sink=sink,
            source_time=lambda: datetime(2026, 12, 16, tzinfo=UTC),
            next_usage_stamp=lambda: UsageStamp("observation-1", 1),
            stop=stop,
            profile=profile,
            authorize=authorize if profile is not None else None,
        )
    )


async def request(connection: Wire, method: str) -> dict[str, object]:
    message = fields(json.loads(await connection.peer_reader.readline()))
    assert message["method"] == method
    return fields(message.get("params"))


def reply(index: int, value: object) -> bytes:
    return frame({"id": index, "result": value})


def configuration(
    scratch: Path, *, fault: str = "", team: bool = False
) -> dict[str, object]:
    features: dict[str, bool] = {name: True for name in PERSONAL_ENABLED}
    features["shell_tool"] = fault != "shell"
    if team:
        features.update(dict.fromkeys(TEAM_DISABLED, False))
    return {
        "model_provider": "openai",
        "web_search": "live",
        "approval_policy": "never",
        "approvals_reviewer": "user",
        "sandbox_mode": "workspace-write",
        "sandbox_workspace_write": {
            "network_access": True,
            "writable_roots": [],
            "exclude_slash_tmp": True,
            "exclude_tmpdir_env_var": False,
        },
        "notify": [],
        "allow_login_shell": False,
        "shell_environment_policy": {
            "inherit": "none",
            "include_only": ["PATH", "HOME", "SHELL", "TMPDIR"],
            "experimental_use_profile": False,
            "set": {
                "SHELL": "/bin/bash",
                "PATH": "/usr/bin:/bin",
                "HOME": str(scratch),
                "TMPDIR": str(scratch),
            },
        },
        "features": features,
    }


def local_environment(workspace: Path) -> dict[str, object]:
    return {
        "environmentId": "local",
        "cwd": str(workspace),
        "runtimeWorkspaceRoots": [str(workspace)],
    }


def thread(workspace: Path, *, network: bool = True) -> dict[str, object]:
    shared = {"model": "fixture", "modelProvider": "openai", "cwd": str(workspace)}
    return {
        **shared,
        "approvalPolicy": "never",
        "approvalsReviewer": "user",
        "sandbox": {
            "type": "workspaceWrite",
            "networkAccess": network,
            "writableRoots": [],
            "excludeSlashTmp": True,
            "excludeTmpdirEnvVar": False,
        },
        "runtimeWorkspaceRoots": [str(workspace)],
        "thread": {
            **shared,
            "id": THREAD_ID,
            "ephemeral": True,
            "environments": [local_environment(workspace)],
            "cliVersion": CODEX_VERSION,
            "path": None,
            "turns": [],
            "forkedFromId": None,
            "parentThreadId": None,
        },
    }


def thread_settings(
    *,
    thread_id: object = THREAD_ID,
    model: object = "fixture",
    effort: object = "low",
    reasoning_effort: object = "low",
    service_tier: object = "default",
    personality: object = "pragmatic",
    summary: object = None,
    sandbox_policy: object = None,
    collaboration_mode: object = None,
    extra_params: dict[str, object] | None = None,
    extra_settings: dict[str, object] | None = None,
    omit_setting: str | None = None,
    **overrides: object,
) -> bytes:
    settings: dict[str, object] = {
        "activePermissionProfile": None,
        "approvalPolicy": "on-request",
        "approvalsReviewer": "user",
        "collaborationMode": (
            {
                "mode": "default",
                "settings": {
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                    "developer_instructions": None,
                },
            }
            if collaboration_mode is None
            else collaboration_mode
        ),
        "cwd": str(WORK),
        "disabledPluginIds": [],
        "effort": effort,
        "environments": [],
        "model": model,
        "modelProvider": "openai",
        "multiAgentMode": "explicitRequestOnly",
        "personality": personality,
        "sandboxPolicy": (
            {"type": "readOnly", "networkAccess": False}
            if sandbox_policy is None
            else sandbox_policy
        ),
        "serviceTier": service_tier,
        "summary": summary,
        **overrides,
    }
    if extra_settings is not None:
        settings.update(extra_settings)
    if omit_setting is not None:
        del settings[omit_setting]
    params: dict[str, object] = {"threadId": thread_id, "threadSettings": settings}
    if extra_params is not None:
        params.update(extra_params)
    return frame({"method": "thread/settings/updated", "params": params})


async def prepare(connection: Wire, fault: str = "") -> None:
    await request(connection, "initialize")
    await connection.send(
        reply(
            1,
            {
                "userAgent": "kora/9.8.7 (test)",
                "platformFamily": "unix",
                "platformOs": "linux" if sys.platform == "linux" else "macos",
                "codexHome": str(HOME),
            },
        )
    )
    await request(connection, "initialized")
    assert await request(connection, "account/read") == {"refreshToken": False}
    account = {
        "type": "apiKey" if fault == "api_key" else "chatgpt",
        "email": PRIVATE_CANARY,
    }
    await connection.send(reply(2, {"requiresOpenaiAuth": True, "account": account}))
    if fault == "api_key":
        return
    await request(connection, "config/read")
    config = configuration(SCRATCH, fault=fault)
    config["mcp_servers"] = {"personal": {"env": {"USER": PRIVATE_CANARY}}}
    await connection.send(reply(3, {"config": config}))
    if fault == "shell":
        return
    assert await request(connection, "plugin/installed") == {"cwds": []}
    await connection.send(reply(4, {"marketplaces": []}))
    params = await request(connection, "thread/start")
    assert params["config"] == {
        "mcp_servers.personal.enabled": False,
        "features.apps": False,
    }
    assert params["environments"] == [local_environment(WORK)]
    assert "baseInstructions" not in params
    assert params["ephemeral"] is True
    assert PRIVATE_CANARY not in str(params)
    response = thread(WORK, network=fault != "network")
    response["thread"] = {**fields(response["thread"]), "cliVersion": "9.8.7"}
    await connection.send(reply(5, response))
    if fault == "network":
        return
    listing = await request(connection, "mcpServerStatus/list")
    assert listing["threadId"] == THREAD_ID
    server: dict[str, object] = {
        "name": "personal",
        "runtimeStatus": "ready" if fault == "active" else "disabled",
        "tools": {},
    }
    await connection.send(
        reply(
            6,
            {
                "data": [] if fault == "missing" else [server],
                "nextCursor": "more" if fault == "paged" else None,
            },
        )
    )


async def begin(connection: Wire) -> None:
    await prepare(connection)
    params = await request(connection, "turn/start")
    assert params["threadId"] == THREAD_ID
    assert params["outputSchema"] == {"type": "object"}
    await connection.send(reply(7, STARTED))


def start_with_items(items: object) -> dict[str, object]:
    return {"turn": {**fields(STARTED["turn"]), "items": items}}


def start_notice(response: dict[str, object]) -> bytes:
    return frame(
        {"method": "turn/started", "params": {"threadId": THREAD_ID, **response}}
    )


@pytest.mark.parametrize("frames", [False, True], ids=["workspace", "shared-frames"])
@pytest.mark.asyncio
async def test_workspace_turn_accepts_embedded_command_activity(
    tmp_path: Path, frames: bool
) -> None:
    workspace = WORKSPACE
    if frames:
        video = VideoInput("frames")
        images = video.prepare((Frame(0, JPEG_FRAME),), tmp_path)
        workspace = replace(workspace, video=video, images=images)
    response = start_with_items(
        [{"type": "commandExecution", "id": "cmd", "status": "inProgress"}]
    )
    answer = terminal_frame(terminal_params([item(TAGS)], thread=THREAD_ID, turn=TURN))
    async with wire() as connection:
        task = start(
            connection,
            asyncio.Event(),
            ConformanceSink(32, Trace()),
            workspace=workspace,
        )
        await prepare(connection)
        await request(connection, "turn/start")

        await connection.send(start_notice(response), reply(7, response), answer)
        turn = await task

    assert turn.result.output
    if frames:
        assert workspace.video is not None
        assert workspace.video.delivered


@pytest.mark.asyncio
async def test_chatgpt_accepts_one_checked_result_and_subscription_usage() -> None:
    sink = ConformanceSink(32, Trace())
    ledger = UsageLedger()
    usage = notice(FIRST, thread_id=THREAD_ID, turn_id=TURN)
    tokens = frame({"method": usage.method, "params": usage.params})
    answer = terminal_frame(terminal_params([item(TAGS)], thread=THREAD_ID, turn=TURN))
    async with wire() as connection:
        task = start(connection, asyncio.Event(), sink)
        await begin(connection)

        await connection.send(tokens, tokens, answer)
        turn = await task
        report = checked_report(turn, sink)
    (event,) = sink.events
    assert isinstance(event, UsageEvent)
    ledger.observe(event.data)
    ledger.close(event.data.message_id)
    ledger.observe(event.data)
    (row,) = ledger.rows()
    coverage = ledger.coverage(result_seen=True)

    assert report["distinct_customers"] == {"delivery": 2, "billing": 1}
    assert report["tokens"] == {
        "native_input": 100,
        "cache_read": 20,
        "cache_write": 30,
        "output": 10,
        "reasoning": 4,
    }
    assert row.billing_class == "subscription"
    assert row.model == turn.model == "fixture"
    assert row.input_tokens == 50
    assert (row.cached_input_tokens, row.cache_creation_tokens) == (20, 30)
    assert (row.output_tokens, row.reasoning_tokens) == (10, 4)
    assert row.reported_usd is None
    assert not coverage.attribution_gap
    assert coverage.completeness == "partial"
    assert PRIVATE_CANARY not in str(report)


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("api_key", ChatGPTFailure.AUTH),
        ("shell", ChatGPTFailure.CONFIG),
        ("network", ChatGPTFailure.THREAD),
        ("active", ChatGPTFailure.TOOLS),
        ("missing", ChatGPTFailure.TOOLS),
        ("paged", ChatGPTFailure.TOOLS),
    ],
)
@pytest.mark.asyncio
async def test_chatgpt_refuses_before_sending_prompt(
    fault: str, reason: ChatGPTFailure
) -> None:
    sink = ConformanceSink(32, Trace())
    async with wire() as connection:
        task = start(connection, asyncio.Event(), sink)

        await prepare(connection, fault)
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason == reason
        assert not sink.events
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize("text", [TAGS, "{}", '{"M1":"billing"}', "not JSON"])
@pytest.mark.asyncio
async def test_report_rejects_unknown_usage_and_wrong_classification(text: str) -> None:
    sink = ConformanceSink(32, Trace())
    answer = terminal_frame(terminal_params([item(text)], thread=THREAD_ID, turn=TURN))
    async with wire() as connection:
        task = start(connection, asyncio.Event(), sink)
        await begin(connection)

        await connection.send(answer)
        result = await task
        with pytest.raises(CheckFailed) as refused:
            checked_report(result, sink)

    assert str(refused.value) == (
        "usage_unconfirmed" if text == TAGS else "classification_failed"
    )
    assert result.tokens is None


@pytest.mark.asyncio
async def test_interruption_joins_the_original_chatgpt_turn() -> None:
    stop = asyncio.Event()
    async with wire() as connection:
        task = start(connection, stop, ConformanceSink(32, Trace()))
        await begin(connection)

        stop.set()
        interrupt = await request(connection, "turn/interrupt")
        await connection.send(
            reply(8, {}), completed(thread=THREAD_ID, status="interrupted")
        )
        turn = await task

    assert interrupt == {"threadId": THREAD_ID, "turnId": TURN}
    assert turn.result.data.subtype == "codex_interrupted"
    assert turn.result.output is None
    assert not owned_tasks()


@pytest.mark.asyncio
async def test_stop_before_initialization_writes_nothing() -> None:
    stop = asyncio.Event()
    stop.set()
    async with wire() as connection:
        task = start(connection, stop, ConformanceSink(32, Trace()))
        with pytest.raises(TurnError) as refused:
            await task

        assert refused.value.reason == TurnFailure.STOP_BEFORE_START
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
async def test_disconnect_releases_turn_reader_and_stop_waiter() -> None:
    async with wire() as connection:
        task = start(connection, asyncio.Event(), ConformanceSink(32, Trace()))
        await begin(connection)

        connection.peer_writer.write_eof()
        with pytest.raises(RpcError) as refused:
            await task

    assert refused.value.reason == RpcFailure.DISCONNECTED
    assert not owned_tasks()


@pytest.mark.parametrize(
    ("method", "params", "reason"),
    [
        ("account/updated", {"authMode": "apikey"}, ChatGPTFailure.AUTH),
        ("item/started", {"item": {"type": "mcpToolCall"}}, ChatGPTFailure.TOOLS),
    ],
)
@pytest.mark.asyncio
async def test_turn_refuses_changed_account_or_tool(
    method: str, params: dict[str, object], reason: ChatGPTFailure
) -> None:
    sink = ConformanceSink(32, Trace())
    async with wire() as connection:
        task = start(connection, asyncio.Event(), sink)
        await begin(connection)

        await connection.send(frame({"method": method, "params": params}))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

    assert refused.value.reason == reason
    assert not sink.events
    assert not owned_tasks()


def test_unverified_binary_is_never_executable(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"wrong release")

    with pytest.raises(CheckFailed, match="binary_mismatch"):
        verified_copy(source, tmp_path)

    assert not (tmp_path / "codex").stat().st_mode & 0o111


@pytest.mark.parametrize("copy", [False, True])
def test_preflight_and_launch_check_the_same_bytes(tmp_path: Path, copy: bool) -> None:
    source = tmp_path / "agent"
    data = b"a" * (1 + 2**20)
    source.write_bytes(data)
    target = tmp_path / "isolated" if copy else None

    verify_binary(source, target, len(data), hashlib.sha256(data).hexdigest())

    if target is None:
        assert list(tmp_path.iterdir()) == [source]
    else:
        assert target.read_bytes() == data
        assert target.stat().st_mode & 0o777 == 0o500


def test_team_preflight_rejects_same_size_substitution(tmp_path: Path) -> None:
    source = tmp_path / "agent"
    source.write_bytes(b"tampered")
    expected = b"original"

    with pytest.raises(CheckFailed, match="binary_mismatch"):
        verify_binary(source, None, len(expected), hashlib.sha256(expected).hexdigest())

    assert list(tmp_path.iterdir()) == [source]


def test_shutdown_timeout_reaps_unresponsive_process() -> None:
    with subprocess.Popen(
        [sys.executable, "-I", "-c", "import sys; sys.stdin.buffer.read()"],
        stdin=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        with pytest.raises(CheckFailed, match="shutdown_timeout"):
            finish(process, NativeIdentityReader(), grace=0)

        assert process.returncode == -signal.SIGKILL


def test_leader_exit_does_not_leave_a_running_descendant() -> None:
    reader = NativeIdentityReader()
    child = "import sys; sys.stdin.buffer.read()"
    leader = (
        "import subprocess,sys\n"
        "subprocess.Popen([sys.executable,'-I','-c',sys.argv[1]],"
        "stdout=subprocess.DEVNULL)\n"
    )
    with subprocess.Popen(
        [sys.executable, "-I", "-c", leader, child],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 5)[0]
        assert process.stdout.read(1) == b""

        with pytest.raises(CheckFailed, match="shutdown_timeout"):
            finish(process, reader, grace=0.1)

        assert process.returncode == 0
        assert group_quiet(reader, process.pid, 1)


@pytest.mark.asyncio
async def test_personal_reroute_records_the_answering_model() -> None:
    sink = ConformanceSink(32, Trace())
    usage = notice(FIRST, thread_id=THREAD_ID, turn_id=TURN)
    tokens = frame({"method": usage.method, "params": usage.params})
    answer = terminal_frame(terminal_params([item(TAGS)], thread=THREAD_ID, turn=TURN))
    redirect = frame(
        {
            "method": "model/rerouted",
            "params": {
                "threadId": THREAD_ID,
                "turnId": TURN,
                "fromModel": "fixture",
                "toModel": "next",
            },
        }
    )
    async with wire() as connection:
        task = start(connection, asyncio.Event(), sink)
        await begin(connection)

        await connection.send(redirect, tokens, answer)
        turn = await task

    (event,) = sink.events
    assert isinstance(event, UsageEvent)
    assert event.data.model == turn.model == "next"


@pytest.mark.parametrize(
    "workspace",
    [
        replace(WORKSPACE, disabled_features=("hooks",)),
        replace(WORKSPACE, media=(Path("/staged/video.mp4"),)),
        replace(WORKSPACE, mcp=True, mcp_servers=("video",)),
    ],
    ids=["disabled_features", "media", "mcp_servers"],
)
@pytest.mark.asyncio
async def test_team_refuses_personal_workspace_settings_before_startup(
    workspace: AgentWorkspace,
) -> None:
    async with wire() as connection:
        task = start(
            connection,
            asyncio.Event(),
            ConformanceSink(32, Trace()),
            workspace=workspace,
            profile=TEAM_PROFILE,
        )

        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.CONFIG
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize("kind", ["plugin", "pluginToolCall"])
@pytest.mark.parametrize("method", ["item/started", "item/completed"])
@pytest.mark.asyncio
async def test_team_refuses_plugin_items(method: str, kind: str) -> None:
    config = configuration(SCRATCH, team=True)
    config.update(tomllib.loads(TEAM_PROFILE.provider_config()))
    config.update(model=TEAM_PROFILE.model, model_provider=MODEL_PROVIDER)
    started = thread(WORK)
    started["modelProvider"] = MODEL_PROVIDER
    fields(started["thread"])["modelProvider"] = MODEL_PROVIDER
    responses: dict[str, object] = {
        "initialize": {
            "userAgent": f"kora/{CODEX_VERSION} (test)",
            "platformFamily": "unix",
            "platformOs": "linux" if sys.platform == "linux" else "macos",
            "codexHome": str(HOME),
        },
        "account/read": {"requiresOpenaiAuth": False, "account": None},
        "config/read": {"config": config},
        "thread/start": started,
        "mcpServerStatus/list": {"data": [], "nextCursor": None},
        "turn/start": STARTED,
    }
    params = {
        "threadId": THREAD_ID,
        "turnId": TURN,
        "item": {"id": "call", "type": kind, "pluginId": "video"},
    }
    async with wire() as connection:
        task = start(
            connection,
            asyncio.Event(),
            ConformanceSink(32, Trace()),
            profile=TEAM_PROFILE,
        )
        for index, (name, response) in enumerate(responses.items(), 1):
            await request(connection, name)
            await connection.send(reply(index, response))
            if name == "initialize":
                await request(connection, "initialized")

        await connection.send(frame({"method": method, "params": params}))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize(
    "method",
    [
        "thread/started",
        "thread/status/changed",
        "hook/started",
        "item/commandExecution/outputDelta",
        "mcpServer/startupStatus/updated",
    ],
)
@pytest.mark.asyncio
async def test_no_tools_rejects_early_activity(method: str) -> None:
    notice = frame({"method": method, "params": {}})
    async with wire() as connection:
        call = StartupCall(
            connection.rpc, future_deadline(), asyncio.Event(), no_tools=True
        )
        startup = connection.start(
            start_chatgpt_thread(call, WORKSPACE, SCRATCH, None, home=HOME)
        )
        await request(connection, "config/read")

        await connection.send(notice, reply(1, {}))
        with pytest.raises(ChatGPTRefused) as refused:
            await startup

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
async def test_team_version_and_reroute_checks_are_strict() -> None:
    response = thread(WORK)
    fields(response["thread"])["cliVersion"] = "9.8.7"
    reroute = Notification(
        "model/rerouted", {"threadId": THREAD_ID, "toModel": "other"}, None
    )
    async with wire() as connection:
        call = StartupCall(
            connection.rpc, future_deadline(), asyncio.Event(), team=True
        )

        personal = ephemeral_thread(response, str(WORK), "openai", personal=True)
        with pytest.raises(ChatGPTRefused) as version:
            ephemeral_thread(response, str(WORK), "openai")
        with pytest.raises(ChatGPTRefused) as model:
            call.observe_startup(reroute)

    assert personal == (THREAD_ID, "fixture")
    assert version.value.reason == model.value.reason == ChatGPTFailure.THREAD
