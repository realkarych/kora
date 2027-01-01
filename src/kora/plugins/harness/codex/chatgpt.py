import asyncio
import sys
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import TypeVar, cast

from kora.plugins.harness.codex import native_video
from kora.plugins.harness.codex.app_server_rpc import AppServerRpc, Notification
from kora.plugins.harness.codex.app_server_session import AppServerTurnSession
from kora.plugins.harness.codex.app_server_startup import (
    StartupIdentity,
    initialize_app_server,
)
from kora.plugins.harness.codex.app_server_turn import (
    TurnError,
    TurnFailure,
    media_prompt,
    reject_premature_completion,
)
from kora.plugins.harness.codex.app_server_usage import TokenCounts, UsageObserver
from kora.plugins.harness.codex.chatgpt_errors import ChatGPTFailure, ChatGPTRefused
from kora.plugins.harness.codex.launch_configuration import (
    CODEX_VERSION,
    MODEL_NAME,
    MODEL_PROVIDER,
    PROVIDER_KEY,
    CodexLaunchProfile,
)
from kora.plugins.harness.codex.plugin_servers import (
    SERVER_LIMIT,
    SERVER_NAME,
    plugin_servers,
)
from kora.plugins.harness.codex.selected_startup import THREAD_ID, fields, single_entry
from kora.plugins.harness.codex.terminal_result import (
    TerminalResult,
    project_terminal_result,
)
from kora.plugins.harness.codex.usage_events import CodexUsageEvents, UsageStamp
from kora.plugins.harness.coding_media import MAX_IMAGE_BYTES
from kora.plugins.harness.workspace import AgentWorkspace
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
PERSONAL_ENABLED = ("shell_tool", "unified_exec", "view_image", "code_mode_host")
PERSONAL_DISABLED: tuple[str, ...] = ()
TEAM_DISABLED = (
    *DISABLED_FEATURES,
    "skill_mcp_dependency_install",
    "mcp_connection_sharing",
    "guardian_approval",
    "request_permissions_tool",
    "enable_mcp_apps",
    "shell_snapshot_v2",
)
_NATIVE_ITEMS = (
    "userMessage",
    "reasoning",
    "agentMessage",
    "plan",
    "contextCompaction",
    "commandExecution",
    "fileChange",
    "imageView",
    "webSearch",
)


_APPS_SERVER = "codex_apps"
_T = TypeVar("_T")


class NativeItemRefused(ChatGPTRefused):
    def __init__(self) -> None:
        super().__init__(ChatGPTFailure.TOOLS)


class FrameDeliveryRefused(ChatGPTRefused):
    def __init__(self) -> None:
        super().__init__(ChatGPTFailure.TOOLS)


@dataclass(frozen=True, repr=False)
class ChatGPTTurn:
    model: str
    result: TerminalResult
    tokens: TokenCounts | None
    usage_gap: bool


@dataclass(frozen=True, repr=False)
class ChatGPTThread:
    thread_id: str
    model: str
    observe_item: Callable[[dict[str, object]], None]
    max_messages: int
    max_tools: int
    images: tuple[Path, ...] = ()
    skills: tuple[tuple[str, Path], ...] = ()


@dataclass(repr=False)
class StartupCall:
    rpc: AppServerRpc
    deadline: float
    stop: asyncio.Event
    observe: Callable[[Notification], None] | None = None
    team: bool = False

    def running(self) -> None:
        if self.stop.is_set():
            raise TurnError(TurnFailure.STOP_BEFORE_START)

    def observe_startup(self, notice: Notification) -> None:
        _before_turn(notice, team=self.team)
        if self.observe is not None:
            self.observe(notice)
        elif notice.method == "mcpServer/startupStatus/updated":
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)

    async def __call__(
        self, method: str, params: dict[str, object]
    ) -> dict[str, object]:
        return fields(
            await self.rpc.call(
                method,
                params,
                deadline=self.deadline,
                observe=self.observe_startup,
                before_write=self.running,
            )
        )

    async def wait_until(self, complete: Callable[[], bool]) -> None:
        if complete():
            return

        async def receive() -> None:
            while not complete():
                self.running()
                await self.rpc.receive(
                    deadline=self.deadline, observe=self.observe_startup
                )

        await self.while_running(receive())

    async def while_running(self, operation: Coroutine[object, object, _T]) -> _T:
        reading = asyncio.create_task(operation, name="codex-rpc-read")
        stopping = asyncio.create_task(self.stop.wait(), name="codex-rpc-stop")
        try:
            await asyncio.wait({reading, stopping}, return_when=asyncio.FIRST_COMPLETED)
            self.running()
            return reading.result()
        finally:
            reading.cancel()
            stopping.cancel()
            await asyncio.gather(reading, stopping, return_exceptions=True)


def _observe_identity(notice: Notification, *, team: bool) -> None:
    params = fields(notice.params)
    if notice.method == "account/updated" and (
        team or params.get("authMode") != "chatgpt"
    ):
        raise ChatGPTRefused(ChatGPTFailure.AUTH)
    if team and notice.method == "model/rerouted":
        raise ChatGPTRefused(ChatGPTFailure.THREAD)


def _before_turn(notice: Notification, *, team: bool) -> None:
    reject_premature_completion(notice)
    _observe_identity(notice, team=team)
    if notice.method in ("item/started", "item/completed", "turn/started"):
        raise TurnError(TurnFailure.PREMATURE_COMPLETION)


def matches_team_provider(
    config: dict[str, object], profile: CodexLaunchProfile
) -> bool:
    provider = fields(fields(config.get("model_providers")).get(MODEL_PROVIDER))
    return not (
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
    )


def server_names(config: dict[str, object], provider: str = "openai") -> frozenset[str]:
    raw = config.get("mcp_servers", {})
    servers = fields(raw)
    if (
        config.get("model_provider") != provider
        or not isinstance(raw, dict)
        or len(servers) > SERVER_LIMIT
        or any(not SERVER_NAME.fullmatch(name) for name in servers)
    ):
        raise ChatGPTRefused(ChatGPTFailure.CONFIG)
    return frozenset(servers)


def ephemeral_thread(
    response: dict[str, object], cwd: str, provider: str, *, personal: bool = False
) -> tuple[str, str]:
    thread = fields(response.get("thread"))
    thread_id = thread.get("id")
    model = response.get("model")
    if (
        not isinstance(thread_id, str)
        or THREAD_ID.fullmatch(thread_id) is None
        or not isinstance(model, str)
        or MODEL_NAME.fullmatch(model) is None
        or response.get("approvalsReviewer") != "user"
        or (not personal and thread.get("cliVersion") != CODEX_VERSION)
        or thread.get("model") != model
        or thread.get("ephemeral") is not True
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


def tool_free_thread(
    response: dict[str, object], cwd: str, provider: str
) -> tuple[str, str]:
    sandbox = fields(response.get("sandbox"))
    if (
        response.get("approvalPolicy") != "on-request"
        or response.get("runtimeWorkspaceRoots") != []
        or sandbox.get("type") != "readOnly"
        or sandbox.get("networkAccess") is not False
        or fields(response.get("thread")).get("environments") != []
    ):
        raise ChatGPTRefused(ChatGPTFailure.THREAD)
    return ephemeral_thread(response, cwd, provider)


def _allowed_plugin(value: object, *, enabled: bool) -> bool:
    return value is None or (
        enabled
        and isinstance(value, str)
        and 0 < len(value) <= 256
        and value.isprintable()
    )


@dataclass(frozen=True, repr=False)
class _McpTools:
    names: frozenset[str]
    plugin_id: str | None


def _inactive_server(server: dict[str, object], *, team: bool) -> bool:
    status = server.get("runtimeStatus")
    return (
        (status == "disabled" or (not team and status == "notStarted"))
        and server.get("tools") == {}
        and server.get("resources", []) == []
        and server.get("resourceTemplates", []) == []
        and server.get("serverCapabilities") is None
        and server.get("serverInfo") is None
    )


def check_servers(
    response: dict[str, object],
    names: frozenset[str],
    *,
    enabled: frozenset[str] = frozenset(),
    team: bool = False,
    plugins: bool = True,
    named: bool = False,
) -> dict[str, _McpTools]:
    data = response.get("data")
    if (
        response.get("nextCursor", False) is not None
        or not isinstance(data, list)
        or len(cast(list[object], data)) > SERVER_LIMIT
    ):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    seen: set[str] = set()
    connected: dict[str, _McpTools] = {}
    for entry in cast(list[object], data):
        server = fields(entry)
        name = server.get("name")
        plugin = server.get("pluginId")
        if (
            not isinstance(name, str)
            or not SERVER_NAME.fullmatch(name)
            or name in seen
            or not _allowed_plugin(plugin, enabled=plugins and not team)
            or server.get("environmentId") not in (None, "local")
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        seen.add(name)
        if name not in names and (
            team or named or (name != _APPS_SERVER and plugin is None)
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        status = server.get("runtimeStatus")
        if (
            name not in names
            or name not in enabled
            or name == _APPS_SERVER
            or status == "notStarted"
        ):
            if not _inactive_server(server, team=team):
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            continue
        tools = fields(server.get("tools"))
        if not isinstance(server.get("tools"), dict) or any(
            not key or fields(tool).get("name") != key for key, tool in tools.items()
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        if status == "connected":
            if server.get("toolsError") is not None:
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            connected[name] = _McpTools(frozenset(tools), cast(str | None, plugin))
        elif tools or status not in ("authenticationRequired", "failed", "cancelled"):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    if not names <= seen:
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    return connected


def shell_environment(search_path: str, scratch: Path) -> dict[str, str]:
    return {
        "PATH": search_path,
        "HOME": str(scratch),
        "SHELL": "/bin/bash",
        "TMPDIR": str(scratch),
    }


def _check_config(
    config: dict[str, object],
    shell: dict[str, str],
    disabled_features: tuple[str, ...] = PERSONAL_DISABLED,
) -> None:
    features = fields(config.get("features"))
    sandbox = fields(config.get("sandbox_workspace_write"))
    policy = fields(config.get("shell_environment_policy"))
    selected = {
        name: value
        for name, value in fields(policy.get("set")).items()
        if name.upper() in shell
    }
    if (
        config.get("approval_policy") != "never"
        or config.get("approvals_reviewer") != "user"
        or config.get("sandbox_mode") != "workspace-write"
        or sandbox.get("network_access") is not True
        or sandbox.get("writable_roots") != []
        or sandbox.get("exclude_slash_tmp") is not True
        or sandbox.get("exclude_tmpdir_env_var") is not False
        or config.get("web_search") != "live"
        or config.get("notify") != []
        or config.get("allow_login_shell") is not False
        or policy.get("inherit") != "none"
        or policy.get("include_only") != list(shell)
        or policy.get("filters") not in (None, {})
        or selected != shell
        or policy.get("experimental_use_profile") is not False
        or config.get("trust_repo_config", False) is not False
        or any(features.get(name) is not False for name in disabled_features)
        or any(
            features.get(name) is not True
            for name in PERSONAL_ENABLED
            if name not in disabled_features
        )
    ):
        raise ChatGPTRefused(ChatGPTFailure.CONFIG)


def _tool_names(value: object) -> frozenset[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or any(
        not isinstance(name, str) or not name for name in cast(list[object], value)
    ):
        raise ChatGPTRefused(ChatGPTFailure.CONFIG)
    return frozenset(cast(list[str], value))


@dataclass(frozen=True, repr=False)
class _OwnerServer:
    required: bool
    plugin: bool
    enabled_tools: frozenset[str] | None
    disabled_tools: frozenset[str]


def _owner_servers(
    names: frozenset[str],
    config: dict[str, object],
    origins: dict[str, object],
    *,
    plugins: bool,
    requested: frozenset[str],
) -> dict[str, _OwnerServer]:
    servers = fields(config.get("mcp_servers"))
    owner: dict[str, tuple[str, bool]] = {}
    sources: dict[str, set[str]] = {}
    other: set[str] = set()
    for key, origin in origins.items():
        section, _, path = key.partition(".")
        name, _, setting = path.partition(".")
        if section != "mcp_servers" or name not in names:
            continue
        source = fields(fields(origin).get("name")).get("type")
        if source == "user" or (plugins and source == "plugin"):
            sources.setdefault(name, set()).add(cast(str, source))
            if setting in ("command", "url"):
                owner[name] = setting, source == "plugin"
        else:
            other.add(name)
    apps = fields(servers.get(_APPS_SERVER))
    if (
        not requested
        and _APPS_SERVER in names
        and _APPS_SERVER not in other
        and apps.get("enabled") is not False
        and apps.get("required") is True
    ):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    enabled: dict[str, _OwnerServer] = {}
    for name in owner.keys() - other:
        if name == _APPS_SERVER:
            continue
        setting, plugin = owner[name]
        if not plugin and sources.get(name) != {"user"}:
            continue
        if requested and name not in requested:
            continue
        server = fields(servers[name])
        if server.get("enabled") is False:
            continue
        endpoint = server.get(setting)
        required = server.get("required", False)
        if (
            server.get("enabled") is not True
            or not isinstance(required, bool)
            or not isinstance(endpoint, str)
            or not endpoint
            or (server.get("command") is not None and server.get("url") is not None)
        ):
            raise ChatGPTRefused(ChatGPTFailure.CONFIG)
        enabled[name] = _OwnerServer(
            required or name in requested,
            plugin,
            _tool_names(server.get("enabled_tools")),
            _tool_names(server.get("disabled_tools")) or frozenset(),
        )
    if not requested <= enabled.keys():
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    return enabled


class _McpStartup:
    def __init__(self, servers: dict[str, _OwnerServer], *, plugins: bool) -> None:
        self.plugins = plugins
        self.servers = servers
        self.pending = set(servers)
        self.ready: set[str] = set()
        self.plugin_ids: dict[str, str] = {}
        self.thread_id: str | None = None

    def observe(self, notice: Notification) -> None:
        if notice.method != "mcpServer/startupStatus/updated":
            return
        params = fields(notice.params)
        name, status = params.get("name"), params.get("status")
        source = params.get("threadId")
        plugin = params.get("pluginId")
        if (
            not isinstance(name, str)
            or name not in self.pending
            or not _allowed_plugin(plugin, enabled=self.servers[name].plugin)
            or params.get("environmentId") not in (None, "local")
            or not isinstance(source, str)
            or self.thread_id not in (None, source)
            or status not in ("starting", "ready", "failed", "cancelled")
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        if (
            isinstance(plugin, str)
            and self.plugin_ids.setdefault(name, plugin) != plugin
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        self.thread_id = source
        if status == "starting":
            return
        self.pending.remove(name)
        if status == "ready":
            self.ready.add(name)
        elif self.servers[name].required:
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)

    async def inventory(
        self, call: StartupCall, thread_id: str, names: frozenset[str]
    ) -> dict[str, _McpTools]:
        if self.thread_id not in (None, thread_id):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        self.thread_id = thread_id
        listing: dict[str, object] = {"threadId": thread_id, "limit": SERVER_LIMIT}
        if self.servers:
            await call.wait_until(lambda: not self.pending)
            listing["detail"] = "toolsAndAuthOnly"
        enabled = frozenset(self.servers)
        inventory: dict[str, _McpTools] = {}
        named = self.servers.keys() != self.ready
        if named:
            for name in sorted(names):
                result = await call(
                    "mcpServerStatus/list", {**listing, "serverName": name}
                )
                inventory.update(
                    check_servers(
                        result,
                        frozenset({name}),
                        enabled=enabled,
                        team=call.team,
                        plugins=self.plugins,
                        named=True,
                    )
                )
        if not named or not call.team:
            complete = check_servers(
                await call("mcpServerStatus/list", listing),
                names,
                enabled=enabled,
                team=call.team,
                plugins=self.plugins,
            )
            if named and inventory != complete:
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            inventory = complete
        if inventory.keys() != self.ready:
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        for name, registration in inventory.items():
            server = self.servers[name]
            if server.plugin != (registration.plugin_id is not None) or (
                name in self.plugin_ids
                and self.plugin_ids[name] != registration.plugin_id
            ):
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            tools = registration.names
            if tools & server.disabled_tools or (
                server.enabled_tools is not None and not tools <= server.enabled_tools
            ):
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        return inventory


async def _skills(
    call: StartupCall, cwd: str, paths: tuple[Path, ...], *, plugins: bool
) -> tuple[tuple[str, Path], ...]:
    if not paths:
        return ()
    roots = [str(path.parent) for path in paths]
    if await call("skills/extraRoots/set", {"extraRoots": roots}) != {}:
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    listing = await call("skills/list", {"cwds": [cwd], "forceReload": True})
    entry = single_entry(listing.get("data"))
    skills = entry.get("skills")
    if entry.get("cwd") != cwd or not isinstance(skills, list):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    available: dict[str, str] = {}
    for raw in cast(list[object], skills):
        skill = fields(raw)
        path, name = skill.get("path"), skill.get("name")
        if (
            isinstance(path, str)
            and isinstance(name, str)
            and name
            and skill.get("enabled") is True
            and _allowed_plugin(skill.get("pluginId"), enabled=plugins)
        ):
            available[path] = name
    if any(str(path) not in available for path in paths):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    return tuple((available[str(path)], path) for path in paths)


async def start_chatgpt_thread(
    call: StartupCall,
    workspace: AgentWorkspace,
    scratch: Path,
    profile: CodexLaunchProfile | None,
    *,
    home: Path,
) -> ChatGPTThread:
    cwd = str(workspace.root)
    response = await call("config/read", {"cwd": cwd, "includeLayers": False})
    config = fields(response.get("config"))
    disabled = TEAM_DISABLED if call.team else workspace.disabled_features
    plugins = (
        not call.team
        and "plugins" not in disabled
        and fields(config.get("features")).get("plugins") is not False
    )
    _check_config(config, shell_environment(workspace.search_path, scratch), disabled)
    origins = fields(response.get("origins"))
    if any(
        key.partition(".")[0] in ("plugins", "hooks", "features", "apps", "skills")
        and fields(fields(origin).get("name")).get("type") == "project"
        for key, origin in origins.items()
    ):
        raise ChatGPTRefused(ChatGPTFailure.CONFIG)
    if workspace.mcp_servers and not workspace.mcp:
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    provider = "openai" if profile is None else MODEL_PROVIDER
    names = server_names(config, provider)
    if profile is not None and not matches_team_provider(config, profile):
        raise ChatGPTRefused(ChatGPTFailure.CONFIG)
    native = (
        workspace.video
        if workspace.video and workspace.video.mode == "native"
        else None
    )
    if native is not None:
        if (
            call.team
            or not workspace.mcp
            or workspace.mcp_servers
            or workspace.skills
            or workspace.images
            or workspace.media
        ):
            raise native_video.VideoRefused()
        native_video.require_profile(native, config, origins, disabled, names)
    servers = (
        _owner_servers(
            names,
            config,
            origins,
            plugins=plugins,
            requested=frozenset(workspace.mcp_servers),
        )
        if workspace.mcp is True and native is None
        else {}
    )
    mcp = _McpStartup(servers, plugins=plugins)
    overrides = {
        f"mcp_servers.{name}.enabled": False for name in sorted(names - servers.keys())
    }
    if not call.team and not workspace.mcp:
        overrides["features.apps"] = False
    if plugins:
        registrations = await plugin_servers(call, config.get("plugins", {}), home)
        if native is not None and _APPS_SERVER in registrations.servers:
            raise native_video.VideoRefused()
        if len(names | registrations.servers.keys()) > SERVER_LIMIT:
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        for identity in sorted(registrations.unavailable):
            overrides[f"plugins.{identity}.enabled"] = False
        for name, identity in registrations.servers.items():
            if name in servers and servers[name].plugin:
                mcp.plugin_ids[name] = identity
            else:
                overrides[f"plugins.{identity}.mcp_servers.{name}.enabled"] = False
    if any(
        server.plugin and name not in mcp.plugin_ids for name, server in servers.items()
    ):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    del config, response, origins
    skills = await _skills(call, cwd, workspace.skills, plugins=plugins)
    environment = {"environmentId": "local", "cwd": cwd, "runtimeWorkspaceRoots": [cwd]}
    params: dict[str, object] = {
        "config": overrides,
        "cwd": cwd,
        "ephemeral": True,
        "modelProvider": provider,
        "approvalPolicy": "never",
        "approvalsReviewer": "user",
        "sandbox": "workspace-write",
        "runtimeWorkspaceRoots": [cwd],
        "environments": [environment],
        "dynamicTools": [],
        "selectedCapabilityRoots": [],
        "useSearchMcp": False,
    }

    async def start(isolated: bool) -> tuple[str, str]:
        if isolated:
            params["isolatedDynamicTools"] = True
            params["config"] = {
                **overrides,
                "features.plugins": False,
                "features.apps": False,
            }
        started = await call("thread/start", params)
        if isolated and started.get("isolatedDynamicTools") is not True:
            raise native_video.VideoRefused()
        thread_id, model = ephemeral_thread(
            started, cwd, provider, personal=profile is None
        )
        if profile is not None and profile.model != model:
            raise ChatGPTRefused(ChatGPTFailure.THREAD)
        thread = fields(started.get("thread"))
        sandbox = fields(started.get("sandbox"))
        if (
            started.get("approvalPolicy") != "never"
            or started.get("activePermissionProfile") is not None
            or started.get("runtimeWorkspaceRoots") != [cwd]
            or thread.get("environments") != [environment]
            or thread.get("attachedToThreadId") is not None
            or sandbox.get("type") != "workspaceWrite"
            or sandbox.get("networkAccess") is not True
            or sandbox.get("writableRoots") != []
            or sandbox.get("excludeSlashTmp") is not True
            or sandbox.get("excludeTmpdirEnvVar") is not False
        ):
            raise ChatGPTRefused(ChatGPTFailure.THREAD)
        return thread_id, model

    images = workspace.images
    inspection = None
    if native is not None:
        startup = native_video.VideoStartup()
        call.observe = startup.observe
        params["config"] = {
            **overrides,
            **await native_video.inspection_settings(call),
        }
        inspection, _ = await start(False)
        await call.wait_until(lambda: startup.ready)
        if startup.thread != inspection:
            raise native_video.VideoRefused()
        images = await native_video.inspect_video(
            call, inspection, native, lambda rows: check_servers(rows, names)
        )
    call.observe = mcp.observe
    thread_id, model = await start(native is not None)
    if native is not None and thread_id == inspection:
        raise native_video.VideoRefused()
    inventory = await mcp.inventory(call, thread_id, names)
    if workspace.video is not None:
        plugins = False

    def observe_item(item: dict[str, object]) -> None:
        kind = item.get("type")
        if (
            item.get("scriptPath") is not None
            or not _allowed_plugin(item.get("pluginId"), enabled=plugins)
            or item.get("environmentId") not in (None, "local")
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        if kind in _NATIVE_ITEMS:
            return
        if kind == "plugin" and item.get("pluginId") is not None:
            return
        if kind == "sleep" and profile is None:
            identity = item.get("id")
            duration = item.get("durationMs")
            if (
                not isinstance(identity, str)
                or not identity
                or type(duration) is not int
                or not 0 <= duration < 2**64
            ):
                raise NativeItemRefused()
            return
        if profile is None and kind not in ("mcpToolCall", "pluginToolCall"):
            raise NativeItemRefused()
        server, tool = item.get("server"), item.get("tool")
        if (
            kind not in ("mcpToolCall", "pluginToolCall")
            or (kind == "pluginToolCall" and item.get("pluginId") is None)
            or not isinstance(server, str)
            or not isinstance(tool, str)
            or server not in inventory
            or tool not in inventory[server].names
            or item.get("pluginId") != inventory[server].plugin_id
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)

    return ChatGPTThread(
        thread_id,
        model,
        observe_item,
        max_messages=512,
        max_tools=1024,
        images=images,
        skills=skills,
    )


async def run_chatgpt_turn(
    rpc: AppServerRpc,
    *,
    home: Path,
    workspace: AgentWorkspace,
    scratch: Path,
    prompt: str,
    output_schema: dict[str, object],
    deadline: float,
    sink: EventSink,
    source_time: Callable[[], datetime],
    next_usage_stamp: Callable[[], UsageStamp],
    stop: asyncio.Event,
    profile: CodexLaunchProfile | None = None,
    authorize: Callable[[], Awaitable[None]] | None = None,
) -> ChatGPTTurn:
    if profile is not None and (
        workspace.disabled_features
        or workspace.media
        or workspace.mcp_servers
        or workspace.video
    ):
        raise ChatGPTRefused(ChatGPTFailure.CONFIG)
    call = StartupCall(rpc, deadline, stop, team=profile is not None)
    await initialize_app_server(
        rpc,
        StartupIdentity(
            CODEX_VERSION,
            "linux" if sys.platform == "linux" else "macos",
            home,
            "kora",
            "1",
            personal=profile is None,
        ),
        deadline=deadline,
        experimental_api=True,
        observe=call.observe_startup,
        before_write=call.running,
    )
    account = await call("account/read", {"refreshToken": False})
    if profile is not None:
        if (
            authorize is None
            or account.get("requiresOpenaiAuth") is not False
            or account.get("account", False) is not None
            or account.get("userId") is not None
        ):
            raise ChatGPTRefused(ChatGPTFailure.AUTH)
    elif (
        account.get("requiresOpenaiAuth") is not True
        or fields(account.get("account")).get("type") != "chatgpt"
    ):
        raise ChatGPTRefused(ChatGPTFailure.AUTH)
    del account
    video = workspace.video
    startup = start_chatgpt_thread(call, workspace, scratch, profile, home=home)
    if video is not None and video.mode == "native":
        thread = await call.while_running(startup)
        prompt += "\n\n" + video.description
    else:
        thread = await startup
    thread_id, model = thread.thread_id, thread.model

    def observe(notice: Notification) -> None:
        nonlocal model
        _observe_identity(notice, team=call.team)
        if notice.method == "model/rerouted":
            params = fields(notice.params)
            destination = params.get("toModel")
            if (
                params.get("threadId") != thread_id
                or not isinstance(destination, str)
                or MODEL_NAME.fullmatch(destination) is None
            ):
                raise ChatGPTRefused(ChatGPTFailure.THREAD)
            model = destination
            usage.reroute(model)
        if call.observe is not None:
            call.observe(notice)
        if notice.method in ("item/started", "item/completed"):
            params = fields(notice.params)
            item = fields(params.get("item"))
            if (
                item.get("type") in ("mcpToolCall", "sleep")
                or item.get("pluginId") is not None
            ) and params.get("threadId") != thread_id:
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
            thread.observe_item(item)

    usage = CodexUsageEvents(
        sink,
        message_id="codex-chatgpt-turn" if profile is None else "codex-team-turn",
        next_stamp=next_usage_stamp,
        check_deadline=lambda: rpc.check_deadline(deadline),
        billing_class="subscription" if profile is None else "api_key",
        model=model,
    )
    session = AppServerTurnSession(
        thread_id, max_messages=thread.max_messages, max_tools=thread.max_tools
    )

    async def dispatch() -> None:
        call.running()
        if video is not None:
            if not video.hashes or len(video.hashes) != len(thread.images):
                raise FrameDeliveryRefused()
            try:
                for path, digest in zip(thread.images, video.hashes, strict=True):
                    with path.open("rb") as stream:
                        if sha256(stream.read(MAX_IMAGE_BYTES + 1)).digest() != digest:
                            raise FrameDeliveryRefused()
            except OSError:
                raise FrameDeliveryRefused() from None
        if authorize is not None:
            await authorize()
        call.running()

    await session.run(
        rpc,
        prompt=media_prompt(prompt, workspace.media),
        deadline=deadline,
        output_schema=output_schema,
        stop=stop,
        observe=observe,
        images=thread.images,
        on_started=(lambda _: video.confirm()) if video is not None else None,
        skills=thread.skills,
        before_start_write=dispatch,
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
