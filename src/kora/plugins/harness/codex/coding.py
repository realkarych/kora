import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from kora.ir.json import JsonObject
from kora.plugins.harness.codex.app_server_rpc import Notification
from kora.plugins.harness.codex.chatgpt import (
    DISABLED_FEATURES,
    SERVER_LIMIT,
    ChatGPTFailure,
    ChatGPTRefused,
    ChatGPTThread,
    ChatGPTTurn,
    StartupCall,
    check_servers,
    ephemeral_thread,
    server_names,
)
from kora.plugins.harness.codex.personal import (
    TURN_FAILURES,
    PersonalTurnError,
    app_server_launch,
    personal_process,
    run_gated_chatgpt_turn,
    shell_environment,
    verified_copy,
    verify_binary,
)
from kora.plugins.harness.codex.personal_closure import PersonalClosure
from kora.plugins.harness.codex.personal_result import PersonalUsageSink
from kora.plugins.harness.codex.selected_startup import fields, single_entry
from kora.plugins.harness.coding import CodingWorkspace
from kora.protocols.lifetime import ProcessLaunch

CODEX_HOST_NAME = "codex-code-mode-host"
CODEX_HOST_BYTES = 59678976
CODEX_HOST_SHA256 = "688664cd7a94fd10e14f5620356fef2114141ddd419e0da50c7d6aacffd332cf"
_ENABLED = ("shell_tool", "unified_exec", "view_image", "code_mode_host")
_DISABLED = (
    *(name for name in DISABLED_FEATURES if name not in _ENABLED),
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


def verify_coding_host(source: Path, root: Path | None = None) -> None:
    verify_binary(
        source.with_name(CODEX_HOST_NAME),
        root / CODEX_HOST_NAME if root is not None else None,
        CODEX_HOST_BYTES,
        CODEX_HOST_SHA256,
    )


def _coding_copy(source: Path, root: Path) -> Path:
    verify_coding_host(source, root)
    return verified_copy(source, root)


def coding_launch(
    executable: Path, home: Path, root: Path, *, coding: CodingWorkspace, scratch: Path
) -> ProcessLaunch:
    scratch.mkdir(mode=0o700)
    project = json.dumps(str(coding.root), ensure_ascii=False)
    shell = shell_environment(coding.search_path, scratch)
    options = (
        "projects={" + project + '={trust_level="trusted"}}',
        'model_provider="openai"',
        'approval_policy="never"',
        'approvals_reviewer="user"',
        'sandbox_mode="workspace-write"',
        "sandbox_workspace_write.network_access=true",
        "sandbox_workspace_write.writable_roots=[]",
        "sandbox_workspace_write.exclude_slash_tmp=true",
        "sandbox_workspace_write.exclude_tmpdir_env_var=false",
        'web_search="live"',
        "project_doc_max_bytes=32768",
        "include_environment_context=true",
        "include_apps_instructions=false",
        "skills.include_instructions=true",
        "skills.bundled.enabled=false",
        "allow_login_shell=false",
        'shell_environment_policy.inherit="none"',
        "shell_environment_policy.include_only=" + json.dumps(list(shell)),
        "shell_environment_policy.experimental_use_profile=false",
        *(
            f"shell_environment_policy.set.{key}="
            + json.dumps(value, ensure_ascii=False)
            for key, value in shell.items()
        ),
        "notify=[]",
        "analytics.enabled=false",
        'history.persistence="none"',
    )
    argv = (
        str(executable),
        "--no-daemon",
        "app-server",
        "--listen",
        "stdio://",
        "--strict-config",
        "--log-dir",
        str(root),
        *(arg for value in options for arg in ("-c", value)),
        *(arg for name in _DISABLED for arg in ("--disable", name)),
        *(arg for name in _ENABLED for arg in ("--enable", name)),
    )
    return app_server_launch(
        executable,
        home,
        root,
        argv=argv,
        search_path=coding.search_path,
        scratch=scratch,
    )


def _check_config(config: dict[str, object], shell: dict[str, str]) -> None:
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
        or any(features.get(name) is not False for name in _DISABLED)
        or any(features.get(name) is not True for name in _ENABLED)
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
    enabled_tools: frozenset[str] | None
    disabled_tools: frozenset[str]


def _owner_servers(
    names: frozenset[str], config: dict[str, object], origins: dict[str, object]
) -> dict[str, _OwnerServer]:
    servers = fields(config.get("mcp_servers"))
    owner: dict[str, str] = {}
    other: set[str] = set()
    for key, origin in origins.items():
        section, _, path = key.partition(".")
        name, _, setting = path.partition(".")
        if section != "mcp_servers" or name not in names:
            continue
        if fields(fields(origin).get("name")).get("type") != "user":
            other.add(name)
        elif setting in ("command", "url"):
            owner[name] = setting
    enabled: dict[str, _OwnerServer] = {}
    for name in owner.keys() - other:
        server = fields(servers[name])
        if server.get("enabled") is False:
            continue
        endpoint = server.get(owner[name])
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
            required,
            _tool_names(server.get("enabled_tools")),
            _tool_names(server.get("disabled_tools")) or frozenset(),
        )
    return enabled


class _McpStartup:
    def __init__(self, servers: dict[str, _OwnerServer]) -> None:
        self.servers = servers
        self.pending = set(servers)
        self.ready: set[str] = set()
        self.thread_id: str | None = None

    def observe(self, notice: Notification) -> None:
        if notice.method != "mcpServer/startupStatus/updated":
            return
        params = fields(notice.params)
        name, status = params.get("name"), params.get("status")
        source = params.get("threadId")
        if (
            not isinstance(name, str)
            or name not in self.pending
            or params.get("environmentId") not in (None, "local")
            or not isinstance(source, str)
            or self.thread_id not in (None, source)
            or status not in ("starting", "ready", "failed", "cancelled")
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
    ) -> dict[str, frozenset[str]]:
        if self.thread_id not in (None, thread_id):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        self.thread_id = thread_id
        listing: dict[str, object] = {"threadId": thread_id, "limit": SERVER_LIMIT}
        if self.servers:
            await call.wait_until(lambda: not self.pending)
            listing["detail"] = "toolsAndAuthOnly"
        enabled = frozenset(self.servers)
        inventory: dict[str, frozenset[str]]
        if self.servers.keys() == self.ready:
            inventory = check_servers(
                await call("mcpServerStatus/list", listing), names, enabled=enabled
            )
        else:
            inventory = {}
            for name in sorted(names):
                result = await call(
                    "mcpServerStatus/list", {**listing, "serverName": name}
                )
                inventory.update(
                    check_servers(result, frozenset({name}), enabled=enabled)
                )
        if inventory.keys() != self.ready:
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        for name, tools in inventory.items():
            server = self.servers[name]
            if tools & server.disabled_tools or (
                server.enabled_tools is not None and not tools <= server.enabled_tools
            ):
                raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        return inventory


async def _skills(
    call: StartupCall, cwd: str, paths: tuple[Path, ...]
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
            and skill.get("pluginId") is None
        ):
            available[path] = name
    if any(str(path) not in available for path in paths):
        raise ChatGPTRefused(ChatGPTFailure.TOOLS)
    return tuple((available[str(path)], path) for path in paths)


async def start_coding_thread(
    call: StartupCall, cwd: str, *, coding: CodingWorkspace, scratch: Path
) -> ChatGPTThread:
    if cwd != str(coding.root):
        raise ChatGPTRefused(ChatGPTFailure.THREAD)
    response = await call("config/read", {"cwd": cwd, "includeLayers": False})
    config = fields(response.get("config"))
    _check_config(config, shell_environment(coding.search_path, scratch))
    names = server_names(config)
    servers = (
        _owner_servers(names, config, fields(response.get("origins")))
        if coding.mcp is True
        else {}
    )
    del config, response
    skills = await _skills(call, cwd, coding.skills)
    mcp = _McpStartup(servers)
    call.observe = mcp.observe
    environment = {"environmentId": "local", "cwd": cwd, "runtimeWorkspaceRoots": [cwd]}
    started = await call(
        "thread/start",
        {
            "config": {
                f"mcp_servers.{name}.enabled": False
                for name in sorted(names - servers.keys())
            },
            "cwd": cwd,
            "ephemeral": True,
            "modelProvider": "openai",
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "sandbox": "workspace-write",
            "runtimeWorkspaceRoots": [cwd],
            "environments": [environment],
            "dynamicTools": [],
            "selectedCapabilityRoots": [],
            "useSearchMcp": False,
        },
    )
    thread_id, model = ephemeral_thread(started, cwd, "openai")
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
    inventory = await mcp.inventory(call, thread_id, names)

    def observe_item(item: dict[str, object]) -> None:
        kind = item.get("type")
        if (
            item.get("scriptPath") is not None
            or item.get("pluginId") is not None
            or item.get("environmentId") not in (None, "local")
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)
        if kind in _NATIVE_ITEMS:
            return
        server, tool = item.get("server"), item.get("tool")
        if (
            kind != "mcpToolCall"
            or not isinstance(server, str)
            or not isinstance(tool, str)
            or server not in inventory
            or tool not in inventory[server]
        ):
            raise ChatGPTRefused(ChatGPTFailure.TOOLS)

    return ChatGPTThread(
        thread_id,
        model,
        observe_item,
        max_messages=512,
        max_tools=1024,
        images=coding.images,
        skills=skills,
    )


async def run_coding_turn(
    *,
    executable: Path,
    prompt: str,
    output_schema: JsonObject,
    sink: PersonalUsageSink,
    deadline: float,
    stop: asyncio.Event,
    closure: PersonalClosure | None = None,
    coding: CodingWorkspace,
) -> ChatGPTTurn:
    scratch: Path

    def build_launch(verified: Path, home: Path, root: Path) -> ProcessLaunch:
        nonlocal scratch
        scratch = root / "scratch"
        return coding_launch(verified, home, root, coding=coding, scratch=scratch)

    async def start_thread(call: StartupCall, cwd: str) -> ChatGPTThread:
        return await start_coding_thread(call, cwd, coding=coding, scratch=scratch)

    try:
        async with personal_process(
            executable=executable,
            profile=".codex",
            copy=_coding_copy,
            build_launch=build_launch,
            deadline=deadline,
            stop=stop,
            closure=closure,
            worktree=coding.root,
        ) as (gate, home, workspace):
            return await run_gated_chatgpt_turn(
                gate,
                home=home,
                workspace=workspace,
                prompt=prompt,
                output_schema=output_schema,
                sink=sink,
                deadline=deadline,
                stop=stop,
                closure=closure,
                start_thread=start_thread,
                max_messages=65_536,
            )
    except TURN_FAILURES as error:
        raise PersonalTurnError(error.reason.value) from None
