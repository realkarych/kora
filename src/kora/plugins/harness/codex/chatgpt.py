import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import cast

from kora.plugins.harness.codex.app_server_rpc import AppServerRpc, Notification
from kora.plugins.harness.codex.app_server_session import AppServerTurnSession
from kora.plugins.harness.codex.app_server_startup import (
    StartupIdentity,
    initialize_app_server,
)
from kora.plugins.harness.codex.app_server_turn import (
    TurnError,
    TurnFailure,
    reject_premature_completion,
)
from kora.plugins.harness.codex.app_server_usage import TokenCounts, UsageObserver
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION, MODEL_NAME
from kora.plugins.harness.codex.selected_startup import THREAD_ID, fields
from kora.plugins.harness.codex.terminal_result import (
    TerminalResult,
    project_terminal_result,
)
from kora.plugins.harness.codex.usage_events import CodexUsageEvents, UsageStamp
from kora.protocols.harness import EventSink

DISABLED_FEATURES = (
    "plugins",
    "hooks",
    "apps",
    "shell_tool",
    "unified_exec",
    "multi_agent",
    "memories",
    "shell_snapshot",
    "code_mode",
    "code_mode_host",
    "plugin_discovery_prefetch",
)
_SERVER = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SERVER_LIMIT = 128


class ChatGPTFailure(StrEnum):
    AUTH = "chatgpt_login_required"
    CONFIG = "chatgpt_config_refused"
    THREAD = "chatgpt_thread_refused"
    TOOLS = "chatgpt_tools_refused"


class ChatGPTRefused(Exception):
    def __init__(self, reason: ChatGPTFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, repr=False)
class ChatGPTTurn:
    model: str
    result: TerminalResult
    tokens: TokenCounts | None
    usage_gap: bool


def _observe(notice: Notification) -> None:
    params = fields(notice.params)
    if notice.method == "account/updated" and params.get("authMode") != "chatgpt":
        raise ChatGPTRefused(ChatGPTFailure.AUTH)
    if notice.method == "model/rerouted":
        raise ChatGPTRefused(ChatGPTFailure.THREAD)
    if notice.method in ("item/started", "item/completed") and fields(
        params.get("item")
    ).get("type") not in ("userMessage", "reasoning", "agentMessage"):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)


def _before_turn(notice: Notification) -> None:
    reject_premature_completion(notice)
    _observe(notice)
    if notice.method in ("item/started", "item/completed", "turn/started"):
        raise TurnError(TurnFailure.PREMATURE_COMPLETION)


def _server_names(config: dict[str, object]) -> frozenset[str]:
    features = fields(config.get("features"))
    raw = config.get("mcp_servers", {})
    servers = fields(raw)
    if (
        config.get("model_provider") != "openai"
        or config.get("web_search") != "disabled"
        or any(features.get(name) is not False for name in DISABLED_FEATURES)
        or not isinstance(raw, dict)
        or len(servers) > _SERVER_LIMIT
        or any(not _SERVER.fullmatch(name) for name in servers)
    ):
        raise ChatGPTRefused(ChatGPTFailure.CONFIG)
    return frozenset(servers)


def tool_free_thread(
    response: dict[str, object], cwd: str, provider: str
) -> tuple[str, str]:
    thread = fields(response.get("thread"))
    thread_id = thread.get("id")
    model = response.get("model")
    sandbox = fields(response.get("sandbox"))
    if (
        not isinstance(thread_id, str)
        or THREAD_ID.fullmatch(thread_id) is None
        or not isinstance(model, str)
        or MODEL_NAME.fullmatch(model) is None
        or response.get("approvalPolicy") != "on-request"
        or response.get("approvalsReviewer") != "user"
        or response.get("runtimeWorkspaceRoots") != []
        or sandbox.get("type") != "readOnly"
        or sandbox.get("networkAccess") is not False
        or thread.get("cliVersion") != CODEX_VERSION
        or thread.get("model") != model
        or thread.get("ephemeral") is not True
        or thread.get("environments") != []
        or thread.get("turns") != []
        or any(
            thread.get(key, False) is not None
            for key in ("path", "parentThreadId", "forkedFromId")
        )
        or any(
            entry.get("cwd") != cwd or entry.get("modelProvider") != provider
            for entry in (response, thread)
        )
    ):
        raise ChatGPTRefused(ChatGPTFailure.THREAD)
    return thread_id, model


def _check_tools(response: dict[str, object], names: frozenset[str]) -> None:
    data = response.get("data")
    if (
        response.get("nextCursor", False) is not None
        or not isinstance(data, list)
        or len(cast(list[object], data)) != len(names)
    ):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    pending = set(names)
    for entry in cast(list[object], data):
        server = fields(entry)
        name = server.get("name")
        if (
            not isinstance(name, str)
            or name not in pending
            or server.get("runtimeStatus") != "disabled"
            or server.get("tools") != {}
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        pending.remove(name)


async def run_chatgpt_turn(
    rpc: AppServerRpc,
    *,
    home: Path,
    workspace: Path,
    prompt: str,
    output_schema: dict[str, object],
    deadline: float,
    sink: EventSink,
    source_time: Callable[[], datetime],
    next_usage_stamp: Callable[[], UsageStamp],
    stop: asyncio.Event,
) -> ChatGPTTurn:
    def running() -> None:
        if stop.is_set():
            raise TurnError(TurnFailure.STOP_BEFORE_START)

    async def call(method: str, params: dict[str, object]) -> dict[str, object]:
        return fields(
            await rpc.call(
                method,
                params,
                deadline=deadline,
                observe=_before_turn,
                before_write=running,
            )
        )

    await initialize_app_server(
        rpc,
        StartupIdentity(CODEX_VERSION, "macos", home, "kora", "1"),
        deadline=deadline,
        experimental_api=True,
        observe=_before_turn,
        before_write=running,
    )
    account = await call("account/read", {"refreshToken": False})
    if (
        account.get("requiresOpenaiAuth") is not True
        or fields(account.get("account")).get("type") != "chatgpt"
    ):
        raise ChatGPTRefused(ChatGPTFailure.AUTH)
    del account
    cwd = str(workspace)
    config = await call("config/read", {"cwd": cwd, "includeLayers": False})
    servers = _server_names(fields(config.get("config")))
    del config
    started = await call(
        "thread/start",
        {
            "config": {
                f"mcp_servers.{name}.enabled": False for name in sorted(servers)
            },
            "cwd": cwd,
            "ephemeral": True,
            "modelProvider": "openai",
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "sandbox": "read-only",
            "environments": [],
            "dynamicTools": [],
            "selectedCapabilityRoots": [],
            "baseInstructions": "Use only supplied text. Return JSON. Use no tools.",
        },
    )
    thread_id, model = tool_free_thread(started, cwd, "openai")
    _check_tools(
        await call(
            "mcpServerStatus/list",
            {
                "threadId": thread_id,
                "limit": _SERVER_LIMIT,
            },
        ),
        servers,
    )
    usage = CodexUsageEvents(
        sink,
        message_id="codex-chatgpt-turn",
        next_stamp=next_usage_stamp,
        check_deadline=lambda: rpc.check_deadline(deadline),
        billing_class="subscription",
        model=model,
    )
    session = AppServerTurnSession(thread_id, max_messages=8, max_tools=1)
    await session.run(
        rpc,
        prompt=prompt,
        deadline=deadline,
        output_schema=output_schema,
        stop=stop,
        observe=_observe,
        before_start_write=running,
        usage_observer=UsageObserver(source_time, usage.observe),
    )
    snapshot = session.snapshot()
    result = project_terminal_result(
        snapshot, thread_id=thread_id, output_required=True
    )
    rpc.check_deadline(deadline)
    if result is None:
        raise TurnError(TurnFailure.INVALID_COMPLETION)
    counts = None if snapshot.usage is None else snapshot.usage.counts
    return ChatGPTTurn(model, result, counts, snapshot.usage_gap)
