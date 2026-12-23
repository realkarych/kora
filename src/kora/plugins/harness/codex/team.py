import asyncio
from collections.abc import Awaitable, Callable
from itertools import count
from pathlib import Path

from kora.ir.json import JsonObject
from kora.plugins.harness.codex.app_server_rpc import AppServerRpc, Notification
from kora.plugins.harness.codex.app_server_session import AppServerTurnSession
from kora.plugins.harness.codex.app_server_startup import (
    ExecutionOs,
    StartupIdentity,
    initialize_app_server,
)
from kora.plugins.harness.codex.app_server_turn import reject_premature_completion
from kora.plugins.harness.codex.app_server_usage import UsageObserver
from kora.plugins.harness.codex.chatgpt import DISABLED_FEATURES, tool_free_thread
from kora.plugins.harness.codex.launch_configuration import (
    CODEX_VERSION,
    MODEL_PROVIDER,
    PROVIDER_KEY,
    CodexLaunchProfile,
)
from kora.plugins.harness.codex.personal_result import CodexUsageSink
from kora.plugins.harness.codex.selected_startup import fields
from kora.plugins.harness.codex.terminal_result import project_terminal_result
from kora.plugins.harness.codex.usage_events import CodexUsageEvents, UsageStamp
from kora.protocols.harness import DenialSample, SessionResult, UnconfirmedSample
from kora.protocols.time import Clock


class TeamTurnRefused(Exception):
    pass


class _TeamUsage(CodexUsageSink):
    billing = "api_key"
    message = "codex-team-turn"


def _observe(notice: Notification) -> None:
    if notice.method in ("account/updated", "model/rerouted"):
        raise TeamTurnRefused()
    if notice.method in ("item/started", "item/completed") and fields(
        fields(notice.params).get("item")
    ).get("type") not in ("userMessage", "reasoning", "agentMessage"):
        raise TeamTurnRefused()


def _startup(notice: Notification) -> None:
    reject_premature_completion(notice)
    _observe(notice)
    if notice.method in ("item/started", "item/completed", "turn/started"):
        raise TeamTurnRefused()


def require_team_config(config: dict[str, object], profile: CodexLaunchProfile) -> None:
    provider = fields(fields(config.get("model_providers")).get(MODEL_PROVIDER))
    features = fields(config.get("features"))
    if (
        config.get("model_provider") != MODEL_PROVIDER
        or config.get("model") != profile.model
        or provider.get("base_url") != profile.base_url
        or provider.get("env_key") != PROVIDER_KEY
        or provider.get("wire_api") != "responses"
        or provider.get("requires_openai_auth") is not False
        or provider.get("supports_websockets") is not False
        or any(
            provider.get(key) is not None
            for key in (
                "auth",
                "credential_file",
                "experimental_bearer_token",
                "http_headers",
                "env_http_headers",
                "query_params",
                "aws",
                "gateway_oauth",
            )
        )
        or config.get("web_search") != "disabled"
        or config.get("mcp_servers") != {}
        or config.get("sandbox_mode") != "read-only"
        or config.get("approval_policy") != "on-request"
        or fields(config.get("shell_environment_policy")).get("inherit") != "none"
        or config.get("notify") != []
        or any(features.get(name) is not False for name in DISABLED_FEATURES)
    ):
        raise TeamTurnRefused()


async def team_turn(
    rpc: AppServerRpc,
    profile: CodexLaunchProfile,
    *,
    home: Path,
    workspace: Path,
    prompt: str,
    schema: JsonObject,
    deadline: float,
    stop: asyncio.Event,
    clock: Clock,
    confirm: Callable[[], bool],
    authorize: Callable[[], Awaitable[None]],
    platform_os: ExecutionOs = "macos",
) -> SessionResult:
    def running() -> None:
        if stop.is_set() or confirm() is not True:
            raise TeamTurnRefused()

    async def call(method: str, params: dict[str, object]) -> dict[str, object]:
        return fields(
            await rpc.call(
                method,
                params,
                deadline=deadline,
                observe=_startup,
                before_write=running,
            )
        )

    await initialize_app_server(
        rpc,
        StartupIdentity(CODEX_VERSION, platform_os, home, "kora", "1"),
        deadline=deadline,
        experimental_api=True,
        observe=_startup,
        before_write=running,
    )
    account = await call("account/read", {"refreshToken": False})
    if (
        account.get("requiresOpenaiAuth") is not False
        or account.get("account", False) is not None
        or account.get("userId") is not None
    ):
        raise TeamTurnRefused()
    cwd = str(workspace)
    configuration = await call("config/read", {"cwd": cwd, "includeLayers": False})
    require_team_config(fields(configuration.get("config")), profile)
    started = await call(
        "thread/start",
        {
            "cwd": cwd,
            "ephemeral": True,
            "modelProvider": MODEL_PROVIDER,
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "sandbox": "read-only",
            "environments": [],
            "dynamicTools": [],
            "selectedCapabilityRoots": [],
            "baseInstructions": "Use only supplied text. Return JSON. Use no tools.",
        },
    )
    thread, model = tool_free_thread(started, cwd, MODEL_PROVIDER)
    if model != profile.model or started.get("instructionSources") != []:
        raise TeamTurnRefused()
    if await call("mcpServerStatus/list", {"threadId": thread, "limit": 128}) != {
        "data": [],
        "nextCursor": None,
    }:
        raise TeamTurnRefused()
    sink = _TeamUsage()
    sequence = count(1)

    def stamp() -> UsageStamp:
        index = next(sequence)
        return UsageStamp(f"team-{index}", index)

    usage = CodexUsageEvents(
        sink,
        message_id=sink.message,
        next_stamp=stamp,
        model=model,
        check_deadline=lambda: rpc.check_deadline(deadline),
    )
    session = AppServerTurnSession(thread, max_messages=8, max_tools=1)

    async def dispatch() -> None:
        running()
        await authorize()
        running()

    await session.run(
        rpc,
        prompt=prompt,
        deadline=deadline,
        output_schema=dict(schema),
        stop=stop,
        observe=_observe,
        before_start_write=dispatch,
        usage_observer=UsageObserver(clock.now, usage.observe),
    )
    snapshot = session.snapshot()
    terminal = project_terminal_result(snapshot, thread_id=thread, output_required=True)
    if terminal is None or snapshot.latest_tool is not None:
        raise TeamTurnRefused()
    if snapshot.usage_gap:
        sink.ledger.note_observation_gap()
    return SessionResult(
        harness="codex",
        installed_version=CODEX_VERSION,
        session_id=None,
        billing_class="api_key",
        stop_reason=snapshot.terminal_status or "failed",
        terminal_reason=terminal.data.terminal_reason,
        api_error_status=terminal.http_status,
        error_class=terminal.failure_class,
        error_summary=None,
        output=terminal.output,
        output_diagnostic=terminal.output_diagnostic,
        usage=sink.ledger.rows(),
        usage_coverage=sink.ledger.coverage(result_seen=True),
        turns=1,
        denials=DenialSample(items=(), total=0),
        denials_complete=True,
        unconfirmed_calls=UnconfirmedSample(items=(), total=0),
        policy_bypass=False,
    )
