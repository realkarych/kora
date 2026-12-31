import asyncio
import json
import sys
import traceback
from dataclasses import replace
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from typing import Literal

import pytest

from kora.plugins.harness.codex.app_server_rpc import RpcError, RpcFailure
from kora.plugins.harness.codex.app_server_turn import TurnError, TurnFailure
from kora.plugins.harness.codex.chatgpt import (
    ChatGPTFailure,
    ChatGPTRefused,
    ChatGPTTurn,
    run_chatgpt_turn,
)
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.personal import (
    PersonalTurnError,
    personal_launch,
    run_personal_turn,
)
from kora.plugins.harness.codex.personal_result import PersonalUsageSink
from kora.plugins.harness.codex.usage_events import UsageStamp
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.evidence import EvidenceScope
from tests.plugins.harness.codex.test_app_server_output import (
    SCHEMA,
    item,
    terminal_frame,
    terminal_params,
)
from tests.plugins.harness.codex.test_app_server_session import Clock
from tests.plugins.harness.codex.test_app_server_turn import (
    PROMPT,
    STARTED,
    TURN,
    completed,
    frame,
)
from tests.plugins.harness.codex.test_app_server_turn_stop import owned_tasks
from tests.plugins.harness.codex.test_app_server_usage import FIRST, SECOND, notice
from tests.plugins.harness.codex.test_chatgpt import HOME, WORK, reply, request
from tests.plugins.harness.codex.test_personal import local_closure
from tests.plugins.harness.codex.test_personal_result import prepare
from tests.plugins.harness.codex.test_selected_startup import (
    PRIVATE_CANARY,
    THREAD_ID,
    remaining_bytes,
)
from tests.plugins.harness.codex.wire_fixture import Wire, future_deadline, wire

SCRATCH = Path("/private/scratch")
PATH = "/opt/developer/bin:/usr/bin:/bin"
CODING = AgentWorkspace(WORK, (), (), PATH, False)
ENABLED = {"shell_tool", "unified_exec", "view_image", "code_mode_host"}
DISABLED = {
    "apps",
    "plugins",
    "hooks",
    "memories",
    "multi_agent",
    "shell_snapshot",
    "shell_snapshot_v2",
    "code_mode",
    "plugin_discovery_prefetch",
    "skill_mcp_dependency_install",
    "mcp_connection_sharing",
    "guardian_approval",
    "request_permissions_tool",
    "enable_mcp_apps",
}
LOCAL = {
    "environmentId": "local",
    "cwd": str(WORK),
    "runtimeWorkspaceRoots": [str(WORK)],
}
ANSWER = terminal_frame(terminal_params([item()], thread=THREAD_ID, turn=TURN))
SLEEP: dict[str, object] = {"id": "pause", "type": "sleep", "durationMs": 60_000}


def test_launch_gives_codex_only_the_profile_and_shell_a_private_home(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    scratch = root / "scratch"
    executable = root / "codex"
    coding = replace(CODING, root=WORK / 'dev "tree"')

    launch = personal_launch(executable, HOME, root, coding)
    pairs = tuple(zip(launch.argv, launch.argv[1:], strict=False))
    options = {value for flag, value in pairs if flag == "-c"}

    assert scratch.stat().st_mode & 0o777 == 0o700
    assert launch.argv[:3] == (str(executable), "--no-daemon", "app-server")
    assert {v.name: v.value for v in launch.environment} == {
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "PATH": PATH,
        "SHELL": "/bin/bash",
        "CODEX_HOME": str(HOME),
        "CODEX_SQLITE_HOME": str(root),
    }
    assert {value for flag, value in pairs if flag == "--disable"} == set()
    assert {value for flag, value in pairs if flag == "--enable"} == ENABLED
    assert {
        r'projects={"/fixture/work/dev \"tree\""={trust_level="untrusted"}}',
        'model_provider="openai"',
        'sandbox_mode="workspace-write"',
        "sandbox_workspace_write.network_access=true",
        "sandbox_workspace_write.writable_roots=[]",
        "sandbox_workspace_write.exclude_slash_tmp=true",
        "sandbox_workspace_write.exclude_tmpdir_env_var=false",
        'approval_policy="never"',
        'approvals_reviewer="user"',
        'web_search="live"',
        'shell_environment_policy.inherit="none"',
        'shell_environment_policy.include_only=["PATH", "HOME", "SHELL", "TMPDIR"]',
        f'shell_environment_policy.set.PATH="{PATH}"',
        f'shell_environment_policy.set.HOME="{scratch}"',
        "allow_login_shell=false",
        "notify=[]",
        "project_doc_max_bytes=32768",
        "skills.include_instructions=true",
    } <= options
    assert str(HOME) not in str(launch.argv)


def start(
    connection: Wire,
    sink: PersonalUsageSink,
    *,
    coding: AgentWorkspace = CODING,
    stop: asyncio.Event | None = None,
) -> asyncio.Task[ChatGPTTurn]:
    stamps = count(1)

    def stamp() -> UsageStamp:
        n = next(stamps)
        return UsageStamp(f"subscription-{n}", n)

    return connection.start(
        run_chatgpt_turn(
            connection.rpc,
            home=HOME,
            workspace=coding,
            prompt=PROMPT,
            output_schema=SCHEMA,
            deadline=future_deadline(),
            sink=sink,
            source_time=lambda: datetime(2026, 12, 26, tzinfo=UTC),
            next_usage_stamp=stamp,
            stop=stop if stop is not None else asyncio.Event(),
            scratch=SCRATCH,
        )
    )


def configuration(fault: str) -> dict[str, object]:
    features = dict.fromkeys(DISABLED, False) | dict.fromkeys(ENABLED, True)
    features["hooks"] = True
    features["plugins"] = True
    if fault == "inactive_extensions":
        features["apps"] = True
    return {
        "config": {
            "model_provider": "openai",
            "approval_policy": "never",
            "approvals_reviewer": "user",
            "sandbox_mode": "workspace-write",
            "sandbox_workspace_write": {
                "network_access": True,
                "writable_roots": ["/"] if fault == "roots" else [],
                "exclude_slash_tmp": True,
                "exclude_tmpdir_env_var": False,
            },
            "web_search": "live",
            "notify": [PRIVATE_CANARY] if fault == "notify" else [],
            "allow_login_shell": False,
            "shell_environment_policy": {
                "inherit": "all" if fault == "env" else "none",
                "include_only": ["*"]
                if fault == "wildcard"
                else ["PATH", "HOME", "SHELL", "TMPDIR"],
                "experimental_use_profile": False,
                "set": {
                    "OTHER": PRIVATE_CANARY,
                    **({"pATH": "/"} if fault == "alias" else {}),
                    "HOME": str(SCRATCH),
                    "TMPDIR": str(SCRATCH),
                    "SHELL": "/bin/bash",
                    "PATH": PATH,
                },
            },
            "features": features,
            "mcp_servers": {
                **(
                    {"codex_apps": {"command": PRIVATE_CANARY, "enabled": True}}
                    if fault == "app_request"
                    else {}
                ),
                "owner": {
                    "command": PRIVATE_CANARY,
                    "url": PRIVATE_CANARY if fault == "endpoint" else None,
                    "enabled": True,
                    "required": True,
                    "enabled_tools": "echo" if fault == "tools_config" else ["echo"],
                    "disabled_tools": ["echo"] if fault == "blocked" else [],
                },
                "optional": {"url": PRIVATE_CANARY, "enabled": True},
                "inactive": {"command": PRIVATE_CANARY, "enabled": False},
                "project": {"command": PRIVATE_CANARY, "enabled": True},
                "mixed": {"command": PRIVATE_CANARY, "args": ["run"], "enabled": True},
            },
        },
        "origins": {
            **(
                {"mcp_servers.codex_apps.command": {"name": {"type": "user"}}}
                if fault == "app_request"
                else {}
            ),
            "mcp_servers.owner.command": {
                "name": {"type": "plugin" if fault == "plugin" else "user"}
            },
            **(
                {
                    f"{fault.removeprefix('repo_')}.example.enabled": {
                        "name": {"type": "project"}
                    }
                }
                if fault.startswith("repo_")
                else {}
            ),
            "mcp_servers.owner.enabled_tools.0": {"name": {"type": "user"}},
            **(
                {"mcp_servers.owner.args": {"name": {"type": "sessionFlags"}}}
                if fault == "session_flags"
                else {}
            ),
            "mcp_servers.optional.url": {"name": {"type": "user"}},
            "mcp_servers.inactive.command": {"name": {"type": "user"}},
            "mcp_servers.project.command": {"name": {"type": "project"}},
            "mcp_servers.mixed.command": {"name": {"type": "user"}},
            "mcp_servers.mixed.args": {"name": {"type": "project"}},
        },
    }


def thread(fault: str) -> dict[str, object]:
    shared = {"cwd": str(WORK), "modelProvider": "openai", "model": "fixture"}
    return {
        **shared,
        "approvalPolicy": "never",
        "approvalsReviewer": "user",
        "runtimeWorkspaceRoots": [str(WORK)],
        "sandbox": {
            "type": "dangerFullAccess" if fault == "raw" else "workspaceWrite",
            "networkAccess": True,
            "writableRoots": ["/"] if fault == "extra" else [],
            "excludeTmpdirEnvVar": False,
            "excludeSlashTmp": True,
        },
        "thread": {
            **shared,
            "id": THREAD_ID,
            "ephemeral": True,
            "environments": [] if fault == "environment" else [LOCAL],
            "cliVersion": CODEX_VERSION,
            "path": None,
            "turns": [],
            "forkedFromId": None,
            "parentThreadId": None,
        },
    }


def mcp_update(
    name: str,
    status: str,
    *,
    thread_id: str = THREAD_ID,
    environment: str | None = None,
    plugin_id: str | None = None,
) -> bytes:
    params: dict[str, object] = {
        "threadId": thread_id,
        "name": name,
        "environmentId": environment,
        "status": status,
        "error": PRIVATE_CANARY if status == "failed" else None,
    }
    if plugin_id is not None:
        params["pluginId"] = plugin_id
    return frame(
        {
            "method": "mcpServer/startupStatus/updated",
            "params": params,
        }
    )


def server_status(
    disabled: set[str], fault: str, *, optional_failed: bool
) -> dict[str, dict[str, object]]:
    servers: dict[str, dict[str, object]] = {
        name: {"name": name, "runtimeStatus": "disabled", "tools": {}}
        for name in disabled
    }
    if "owner" not in disabled:
        servers["owner"] = {
            "name": "owner",
            "pluginId": "extra@local" if fault == "plugin" else None,
            "environmentId": "remote" if fault == "remote" else "local",
            "runtimeStatus": "starting" if fault == "unstable" else "connected",
            "tools": {"echo": {"name": "echo"}},
        }
        servers["optional"] = {
            "name": "optional",
            "runtimeStatus": "failed" if optional_failed else "connected",
            "tools": {},
            "toolsError": PRIVATE_CANARY if optional_failed else None,
        }
    if fault in disabled:
        servers[fault]["runtimeStatus"] = "connected"
    elif fault == "unlisted":
        servers["owner"]["tools"] = {"other": {"name": "other"}}
    elif fault == "mismatch":
        servers["owner"]["tools"] = {"echo": {"name": "other"}}
    elif fault == "failed_tools":
        servers["optional"]["tools"] = {"echo": {"name": "echo"}}
    elif fault == "missing":
        del servers["owner"]
    elif fault == "substituted":
        servers["owner"]["name"] = "unknown"
    elif fault == "unexpected":
        servers["optional"].update(runtimeStatus="connected", toolsError=None)
    elif fault == "inactive_extensions":
        servers["inactive"]["runtimeStatus"] = "notStarted"
        servers["codex_apps"] = {
            "name": "codex_apps",
            "runtimeStatus": "notStarted",
            "environmentId": None,
            "pluginId": None,
            "authStatus": "unknown",
            "tools": {},
            "resources": [],
            "resourceTemplates": [],
        }
        servers["extension"] = {
            "name": "extension",
            "runtimeStatus": "disabled",
            "environmentId": "local",
            "pluginId": "sample@local",
            "authStatus": "unsupported",
            "tools": {},
            "resources": [],
            "resourceTemplates": [],
        }
    elif fault == "owner_not_started":
        servers["owner"].update(runtimeStatus="notStarted", tools={})
    elif fault == "catalog_error":
        servers["owner"].update(tools={}, toolsError=PRIVATE_CANARY)
    elif fault == "optional_not_started":
        servers["optional"]["runtimeStatus"] = "notStarted"
    elif fault == "plugin_collision":
        servers["owner"]["pluginId"] = "sample@local"
    return servers


async def startup(
    connection: Wire,
    coding: AgentWorkspace = CODING,
    *,
    fault: str = "",
    optional_failed: bool = False,
) -> None:
    ids = count(1)

    async def respond(value: object) -> None:
        await connection.send(reply(next(ids), value))

    init = await request(connection, "initialize")
    assert init["capabilities"] == {"experimentalApi": True}
    await respond(
        {
            "userAgent": f"kora/{CODEX_VERSION} (test)",
            "platformFamily": "unix",
            "platformOs": "linux" if sys.platform == "linux" else "macos",
            "codexHome": str(HOME),
        }
    )
    await request(connection, "initialized")
    assert await request(connection, "account/read") == {"refreshToken": False}
    account = {"type": "apiKey" if fault == "auth" else "chatgpt"}
    await respond({"requiresOpenaiAuth": True, "account": account})
    if fault == "auth":
        return
    assert await request(connection, "config/read") == {
        "cwd": str(WORK),
        "includeLayers": False,
    }
    await respond(configuration(fault))
    if fault in (
        "env",
        "hooks",
        "repo_plugins",
        "repo_apps",
        "repo_skills",
        "missing_request",
        "session_flags",
        "app_request",
        "notify",
        "roots",
        "wildcard",
        "alias",
        "tools_config",
        "endpoint",
    ):
        return
    assert await request(connection, "plugin/installed") == {"cwds": []}
    if fault == "plugin":
        summary = {
            "id": "extra@local",
            "name": "extra",
            "enabled": True,
            "installed": True,
        }
        await respond(
            {
                "marketplaces": [
                    {"name": "local", "path": "/market", "plugins": [summary]}
                ]
            }
        )
        assert await request(connection, "plugin/read") == {
            "pluginName": "extra",
            "marketplacePath": "/market",
        }
        await respond(
            {
                "plugin": {
                    "marketplaceName": "local",
                    "marketplacePath": "/market",
                    "summary": summary,
                    "mcpServers": ["owner"],
                }
            }
        )
    else:
        await respond({"marketplaces": []})
    if coding.skills:
        assert await request(connection, "skills/extraRoots/set") == {
            "extraRoots": [str(path.parent) for path in coding.skills]
        }
        await respond({})
        assert await request(connection, "skills/list") == {
            "cwds": [str(WORK)],
            "forceReload": True,
        }
        skills = [
            {
                "name": "review",
                "path": str(path),
                "enabled": fault != "skill",
                "pluginId": "extra@local" if fault == "plugin" else None,
            }
            for path in coding.skills
        ]
        await respond({"data": [{"cwd": str(WORK), "skills": skills, "errors": []}]})
        if fault == "skill":
            return
    disabled = {"project", "mixed", "inactive"}
    if not coding.mcp:
        disabled.update(("owner", "optional"))
    assert await request(connection, "thread/start") == {
        "cwd": str(WORK),
        "ephemeral": True,
        "modelProvider": "openai",
        "approvalPolicy": "never",
        "approvalsReviewer": "user",
        "sandbox": "workspace-write",
        "runtimeWorkspaceRoots": [str(WORK)],
        "environments": [LOCAL],
        "config": {
            **{f"mcp_servers.{name}.enabled": False for name in disabled},
            **({} if coding.mcp else {"features.apps": False}),
        },
        "dynamicTools": [],
        "selectedCapabilityRoots": [],
        "useSearchMcp": False,
    }
    if coding.mcp:
        owner_plugin = "extra@local" if fault == "plugin" else None
        await connection.send(
            mcp_update("owner", "starting", plugin_id=owner_plugin),
            mcp_update(
                "owner",
                "failed" if fault == "required" else "ready",
                plugin_id=owner_plugin,
            ),
            mcp_update("optional", "starting"),
        )
    await respond(thread(fault))
    if fault in ("environment", "extra", "raw", "required"):
        return
    optional_failed = optional_failed or fault in (
        "failed_tools",
        "unexpected",
        "wrong_named_server",
        "extra_active",
        "paged",
    )
    if coding.mcp:
        if fault == "pending":
            return
        await connection.send(
            mcp_update("optional", "failed" if optional_failed else "ready")
        )
    listing = {
        "threadId": THREAD_ID,
        "limit": 128,
        **({"detail": "toolsAndAuthOnly"} if coding.mcp else {}),
    }
    servers = server_status(disabled, fault, optional_failed=optional_failed)
    if optional_failed:
        for name in sorted(servers):
            assert await request(connection, "mcpServerStatus/list") == {
                **listing,
                "serverName": name,
            }
            row = servers["mixed"] if fault == "wrong_named_server" else servers[name]
            await respond(
                {"data": [row], "nextCursor": "more" if fault == "paged" else None}
            )
            if fault in ("wrong_named_server", "paged") or (
                fault == "failed_tools" and name == "optional"
            ):
                return
    if fault == "extra_active":
        servers["codex_apps"] = {
            "name": "codex_apps",
            "runtimeStatus": "connected",
            "tools": {"unknown": {"name": "unknown"}},
        }
    assert await request(connection, "mcpServerStatus/list") == listing
    await respond({"data": list(servers.values()), "nextCursor": None})
    if fault and fault not in ("plugin", "inactive_extensions", "optional_not_started"):
        return
    prompt = PROMPT
    if coding.media:
        prompt += "\n\nRead-only local attachments (JSON)\n" + json.dumps(
            [{"path": str(path), "mime": "video/mp4"} for path in coding.media]
        )
    assert await request(connection, "turn/start") == {
        "threadId": THREAD_ID,
        "outputSchema": SCHEMA,
        "input": [
            {"type": "text", "text": prompt},
            *({"type": "localImage", "path": str(path)} for path in coding.images),
            *(
                {"type": "skill", "name": "review", "path": str(path)}
                for path in coding.skills
            ),
        ],
    }
    await respond(STARTED)


def observed(
    value: dict[str, object], *, started: bool = False, thread_id: str = THREAD_ID
) -> bytes:
    return frame(
        {
            "method": "item/started" if started else "item/completed",
            "params": {"threadId": thread_id, "turnId": TURN, "item": value},
        }
    )


def tokens(counts: dict[str, object]) -> bytes:
    usage = notice(counts, thread_id=THREAD_ID, turn_id=TURN)
    return frame({"method": usage.method, "params": usage.params})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "notifications",
    [
        (observed(SLEEP, started=True),),
        (observed(SLEEP),),
        (observed(SLEEP, started=True), observed(SLEEP)),
    ],
    ids=["started", "completed", "both"],
)
async def test_native_sleep_preserves_the_answer_and_later_usage(
    notifications: tuple[bytes, ...],
) -> None:
    sink = PersonalUsageSink()
    async with wire() as connection:
        task = start(connection, sink)
        await startup(connection)

        await connection.send(tokens(FIRST), *notifications, tokens(SECOND), ANSWER)
        result = prepare(await task, sink.ledger)

    assert result.summary == {"ok": True}
    (row,) = result.usage
    assert (row.input_tokens, row.output_tokens) == (95, 30)
    assert not owned_tasks()


@pytest.mark.asyncio
async def test_completed_sleep_cannot_replace_turn_completion() -> None:
    sink = PersonalUsageSink()
    async with wire() as connection:
        task = start(connection, sink)
        await startup(connection)

        await connection.send(tokens(FIRST), observed(SLEEP))
        connection.peer_writer.write_eof()
        with pytest.raises(RpcError) as refused:
            await task

    assert refused.value.reason is RpcFailure.DISCONNECTED
    assert sink.ledger.rows()[0].input_tokens == 50
    assert not owned_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attachments", "mcp"), [(True, True), (True, False), (False, False)]
)
async def test_agent_uses_native_tools_and_only_the_terminal_answer(
    *,
    attachments: bool,
    mcp: bool,
) -> None:
    sink = PersonalUsageSink()
    coding = CODING
    if attachments:
        coding = replace(
            coding,
            images=(Path("/uploads/one.png"), Path("/uploads/two.jpg")),
            skills=(WORK / "skills" / "reviewer" / "SKILL.md",),
            mcp=mcp,
        )
    frames = [tokens(FIRST)]
    for i in range(70):
        tool = {"id": f"cmd-{i}", "type": "commandExecution", "command": PRIVATE_CANARY}
        frames.extend(
            (
                observed({**tool, "status": "inProgress"}, started=True),
                observed({**tool, "status": "completed", "exitCode": 0}),
                observed(
                    {**item(PRIVATE_CANARY), "id": f"note-{i}", "phase": "commentary"}
                ),
            )
        )
    frames.extend(
        [
            observed({"id": "patch", "type": "fileChange", "status": "completed"}),
            observed({"id": "search", "type": "webSearch"}),
            observed({"id": "image", "type": "imageView"}),
        ]
    )
    if mcp:
        call: dict[str, object] = {
            "id": "call",
            "type": "mcpToolCall",
            "server": "owner",
            "tool": "echo",
        }
        frames.extend((observed(call, started=True), observed(call)))
    async with wire() as connection:
        task = start(connection, sink, coding=coding)
        await startup(connection, coding)

        await connection.send(*frames, tokens(SECOND), tokens(SECOND), ANSWER)
        turn = await task
        result = prepare(turn, sink.ledger)

    assert result.summary == {"ok": True}
    assert PRIVATE_CANARY not in str(result.session)
    (row,) = result.usage
    assert row.model == "fixture"
    assert row.billing_class == "subscription"
    assert row.input_tokens == 95
    assert row.output_tokens == 30
    assert not owned_tasks()


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("auth", ChatGPTFailure.AUTH),
        ("hooks", ChatGPTFailure.CONFIG),
        ("roots", ChatGPTFailure.CONFIG),
        ("notify", ChatGPTFailure.CONFIG),
        ("env", ChatGPTFailure.CONFIG),
        ("wildcard", ChatGPTFailure.CONFIG),
        ("alias", ChatGPTFailure.CONFIG),
        ("tools_config", ChatGPTFailure.CONFIG),
        ("endpoint", ChatGPTFailure.CONFIG),
        ("skill", ChatGPTFailure.TOOLS),
        ("raw", ChatGPTFailure.THREAD),
        ("extra", ChatGPTFailure.THREAD),
        ("environment", ChatGPTFailure.THREAD),
        ("owner", ChatGPTFailure.TOOLS),
        ("project", ChatGPTFailure.TOOLS),
        ("mixed", ChatGPTFailure.TOOLS),
        ("inactive", ChatGPTFailure.TOOLS),
        ("required", ChatGPTFailure.TOOLS),
        ("blocked", ChatGPTFailure.TOOLS),
        ("unlisted", ChatGPTFailure.TOOLS),
        ("mismatch", ChatGPTFailure.TOOLS),
        ("failed_tools", ChatGPTFailure.TOOLS),
        ("missing", ChatGPTFailure.TOOLS),
        ("substituted", ChatGPTFailure.TOOLS),
        ("unexpected", ChatGPTFailure.TOOLS),
        ("extra_active", ChatGPTFailure.TOOLS),
        ("plugin_collision", ChatGPTFailure.TOOLS),
        ("owner_not_started", ChatGPTFailure.TOOLS),
        ("catalog_error", ChatGPTFailure.TOOLS),
        ("wrong_named_server", ChatGPTFailure.TOOLS),
        ("paged", ChatGPTFailure.TOOLS),
        ("unstable", ChatGPTFailure.TOOLS),
        ("remote", ChatGPTFailure.TOOLS),
        ("repo_plugins", ChatGPTFailure.CONFIG),
        ("repo_apps", ChatGPTFailure.CONFIG),
        ("repo_skills", ChatGPTFailure.CONFIG),
        ("unsupported_media", ChatGPTFailure.TOOLS),
        ("missing_request", ChatGPTFailure.TOOLS),
        ("session_flags", ChatGPTFailure.TOOLS),
        ("app_request", ChatGPTFailure.TOOLS),
    ],
)
@pytest.mark.asyncio
async def test_coding_fails_closed_before_sending_the_prompt(
    fault: str, reason: ChatGPTFailure
) -> None:
    coding = replace(
        CODING,
        skills=(WORK / "skills" / "reviewer" / "SKILL.md",),
        mcp=fault != "owner",
        disabled_features=("hooks",) if fault == "hooks" else (),
        mcp_servers={
            "missing_request": ("project",),
            "session_flags": ("owner",),
            "app_request": ("codex_apps",),
        }.get(fault, ()),
        media=(Path("/staged/private.unknown"),)
        if fault == "unsupported_media"
        else (),
    )
    async with wire() as connection:
        task = start(connection, PersonalUsageSink(), coding=coding)

        await startup(connection, coding, fault=fault)
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is reason
        assert PRIVATE_CANARY not in "".join(traceback.format_exception(refused.value))
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("mcp", [False, True])
async def test_inactive_extension_metadata_grants_no_tools(mcp: bool) -> None:
    coding = replace(CODING, mcp=mcp)
    async with wire() as connection:
        task = start(connection, PersonalUsageSink(), coding=coding)

        await startup(connection, coding, fault="inactive_extensions")
        if mcp:
            await connection.send(
                observed(
                    {
                        "id": "call",
                        "type": "mcpToolCall",
                        "server": "owner",
                        "tool": "echo",
                    }
                )
            )
        await connection.send(ANSWER)
        turn = await task

    assert turn.result.output is not None
    assert not owned_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize("mcp", [False, True])
@pytest.mark.parametrize(
    "activity",
    [
        mcp_update("codex_apps", "starting"),
        mcp_update("extension", "ready"),
        observed({"type": "mcpToolCall", "server": "codex_apps", "tool": "echo"}),
        observed({"type": "pluginToolCall", "pluginId": "sample@local"}),
        observed(
            {
                "type": "mcpToolCall",
                "server": "extension",
                "pluginId": "sample@local",
                "tool": "echo",
            },
            started=True,
        ),
        observed(
            {
                "type": "mcpToolCall",
                "server": "owner",
                "pluginId": "sample@local",
                "tool": "echo",
            }
        ),
    ],
)
async def test_unverified_mcp_activity_after_inventory_is_refused(
    mcp: bool, activity: bytes
) -> None:
    coding = replace(CODING, mcp=mcp)
    async with wire() as connection:
        task = start(connection, PersonalUsageSink(), coding=coding)
        await startup(connection, coding, fault="inactive_extensions")

        await connection.send(activity, ANSWER)
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""
        assert not owned_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["", "optional_not_started"])
async def test_optional_failure_uses_named_status_and_keeps_healthy_tools(
    fault: str,
) -> None:
    coding = replace(CODING, mcp=True)
    call = observed(
        {"id": "call", "type": "mcpToolCall", "server": "owner", "tool": "echo"}
    )
    async with wire() as connection:
        task = start(connection, PersonalUsageSink(), coding=coding)

        await startup(connection, coding, optional_failed=True, fault=fault)
        await connection.send(call, ANSWER)
        turn = await task

        assert turn.result.output is not None
        assert await remaining_bytes(connection) == b""


class WatchedStop(asyncio.Event):
    def __init__(self) -> None:
        super().__init__()
        self.watched = asyncio.Event()

    async def wait(self) -> Literal[True]:
        self.watched.set()
        return await super().wait()


@pytest.mark.parametrize("interruption", ["stop", "cancel", "deadline"])
@pytest.mark.asyncio
async def test_discovery_waits_for_every_enabled_server_before_listing(
    interruption: str,
) -> None:
    coding = replace(CODING, mcp=True)
    clock, stop = Clock(), WatchedStop()
    async with wire(clock=clock.now) as connection:
        task = start(connection, PersonalUsageSink(), coding=coding, stop=stop)
        await startup(connection, coding, fault="pending")
        await stop.watched.wait()

        if interruption == "stop":
            stop.set()
        elif interruption == "cancel":
            task.cancel()
        else:
            clock.value = float("inf")
            await connection.send(mcp_update("optional", "failed"))
        with pytest.raises((RpcError, TurnError, asyncio.CancelledError)) as refused:
            await task

        if interruption == "cancel":
            assert isinstance(refused.value, asyncio.CancelledError)
        else:
            assert isinstance(refused.value, (TurnError, RpcError))
            assert refused.value.reason is (
                TurnFailure.STOP_BEFORE_START
                if interruption == "stop"
                else RpcFailure.DEADLINE
            )
        assert await remaining_bytes(connection) == b""
        assert not owned_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        frame(
            {
                "method": "mcpServer/startupStatus/updated",
                "params": {
                    "serverName": "optional",
                    "status": "ready",
                    "threadId": THREAD_ID,
                },
            }
        ),
        mcp_update("optional", "ready", thread_id="other"),
        mcp_update("optional", "ready", environment="other"),
        mcp_update("codex_apps", "ready"),
        frame(
            {
                "method": "mcpServer/startupStatus/updated",
                "params": {
                    "name": "optional",
                    "status": "ready",
                    "threadId": THREAD_ID,
                    "pluginId": "sample@local",
                },
            }
        ),
        mcp_update("project", "starting"),
        mcp_update("inactive", "ready"),
        mcp_update("unknown", "ready"),
        mcp_update("optional", "unknown"),
    ],
)
async def test_invalid_startup_updates_refuse_discovery(message: bytes) -> None:
    coding = replace(CODING, mcp=True)
    async with wire() as connection:
        task = start(connection, PersonalUsageSink(), coding=coding)
        await startup(connection, coding, fault="pending")

        await connection.send(message)
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""
        assert not owned_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server", "tool", "thread_id"),
    [
        ("owner", "echo", "other"),
        ("owner", "other", THREAD_ID),
        ("optional", "echo", THREAD_ID),
        ("inactive", "echo", THREAD_ID),
        ("project", "echo", THREAD_ID),
        ("mixed", "echo", THREAD_ID),
        ("unknown", "echo", THREAD_ID),
    ],
)
async def test_native_mcp_calls_require_a_discovered_tool_on_that_server(
    server: str, tool: str, thread_id: str
) -> None:
    coding = replace(CODING, mcp=True)
    call: dict[str, object] = {
        "id": "call",
        "type": "mcpToolCall",
        "server": server,
        "tool": tool,
    }
    async with wire() as connection:
        task = start(connection, PersonalUsageSink(), coding=coding)
        await startup(connection, coding, optional_failed=server == "optional")

        await connection.send(observed(call, started=True, thread_id=thread_id))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""


@pytest.mark.parametrize(
    ("message", "failure"),
    [
        (observed({"type": "mcpToolCall", "server": "owner"}), ChatGPTFailure.TOOLS),
        (observed({"type": "dynamicToolCall"}), ChatGPTFailure.TOOLS),
        (observed({"type": "sleep", "id": "pause"}), ChatGPTFailure.TOOLS),
        (observed({**SLEEP, "id": ""}), ChatGPTFailure.TOOLS),
        (observed({**SLEEP, "durationMs": -1}), ChatGPTFailure.TOOLS),
        (observed({**SLEEP, "durationMs": True}), ChatGPTFailure.TOOLS),
        (observed({**SLEEP, "durationMs": 2**64}), ChatGPTFailure.TOOLS),
        (observed({**SLEEP, "pluginId": ""}), ChatGPTFailure.TOOLS),
        (
            observed({**SLEEP, "pluginId": "sample", "environmentId": "remote"}),
            ChatGPTFailure.TOOLS,
        ),
        (observed(SLEEP, thread_id="other"), ChatGPTFailure.TOOLS),
        (
            terminal_frame(terminal_params([SLEEP], thread=THREAD_ID, turn=TURN)),
            TurnFailure.INVALID_COMPLETION,
        ),
        (
            observed(
                {
                    "type": "commandExecution",
                    "id": "cmd",
                    "status": "completed",
                    "scriptPath": PRIVATE_CANARY,
                }
            ),
            ChatGPTFailure.TOOLS,
        ),
        (frame({"method": "model/rerouted", "params": {}}), ChatGPTFailure.THREAD),
        (frame({"method": "account/updated", "params": {}}), ChatGPTFailure.AUTH),
        (
            frame({"id": 0, "method": "item/tool/call", "params": {}}),
            RpcFailure.SERVER_REQUEST,
        ),
        (
            frame(
                {
                    "id": 0,
                    "method": "item/commandExecution/requestApproval",
                    "params": {},
                }
            ),
            RpcFailure.SERVER_REQUEST,
        ),
        (
            terminal_frame(
                terminal_params([item(), item()], thread=THREAD_ID, turn=TURN)
            ),
            TurnFailure.INVALID_COMPLETION,
        ),
    ],
)
@pytest.mark.asyncio
async def test_native_turn_refuses_unexpected_activity_without_a_reply(
    message: bytes, failure: ChatGPTFailure | RpcFailure | TurnFailure
) -> None:
    async with wire() as connection:
        task = start(connection, PersonalUsageSink())
        await startup(connection)

        await connection.send(message)
        with pytest.raises((ChatGPTRefused, RpcError, TurnError)) as refused:
            await task

        assert refused.value.reason is failure
        assert PRIVATE_CANARY not in "".join(traceback.format_exception(refused.value))
        assert await remaining_bytes(connection) == b""
        assert not owned_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "activity",
    [{"id": "cmd", "type": "commandExecution", "status": "inProgress"}, SLEEP],
)
async def test_stop_interrupts_the_original_turn_and_keeps_observed_usage(
    activity: dict[str, object],
) -> None:
    sink, stop = PersonalUsageSink(), asyncio.Event()
    async with wire() as connection:
        task = start(connection, sink, stop=stop)
        await startup(connection)
        await connection.send(tokens(FIRST), observed(activity, started=True))

        stop.set()
        interrupt = await request(connection, "turn/interrupt")
        await connection.send(
            reply(8, {}), completed(thread=THREAD_ID, status="interrupted")
        )
        turn = await task

    assert interrupt == {"threadId": THREAD_ID, "turnId": TURN}
    assert turn.result.data.subtype == "codex_interrupted"
    assert turn.result.output is None
    assert turn.tokens is not None
    assert turn.tokens.input_tokens == 50
    assert len(sink.ledger.rows()) == 1
    assert not owned_tasks()


@pytest.mark.asyncio
async def test_cancellation_during_interrupt_releases_the_reader() -> None:
    stop = asyncio.Event()
    async with wire() as connection:
        task = start(connection, PersonalUsageSink(), stop=stop)
        await startup(connection)
        stop.set()
        await request(connection, "turn/interrupt")

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not owned_tasks()
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
async def test_expiry_does_not_accept_an_answer_or_leak_tasks() -> None:
    clock = Clock()
    async with wire(clock=clock.now) as connection:
        task = start(connection, PersonalUsageSink())
        await startup(connection)

        clock.value = float("inf")
        await connection.send(ANSWER)
        with pytest.raises(RpcError) as refused:
            await task

    assert refused.value.reason is RpcFailure.DEADLINE
    assert not owned_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [False, True])
async def test_coding_preflight_closes_without_launch(
    tmp_path: Path, stopped: bool
) -> None:
    stop = asyncio.Event()
    if stopped:
        stop.set()
    sink = PersonalUsageSink()
    closure = local_closure(tmp_path.resolve())

    with pytest.raises(PersonalTurnError) as refused:
        await run_personal_turn(
            executable=tmp_path / "absent",
            prompt=PRIVATE_CANARY,
            output_schema={"type": "object"},
            sink=sink,
            deadline=asyncio.get_running_loop().time(),
            stop=stop,
            worktree=CODING,
            closure=closure,
        )

    assert str(refused.value) == (
        "turn_stop_before_start" if stopped else "rpc_deadline"
    )
    assert closure.evidence is not None
    assert closure.evidence.runtime is not None
    assert closure.evidence.runtime.scope == EvidenceScope.NO_RUNNER_STARTED
    assert not sink.ledger.rows()


@pytest.mark.asyncio
async def test_personal_plugin_skill_and_discovered_local_mcp_tool() -> None:
    coding = replace(
        CODING,
        skills=(WORK / "plugin/SKILL.md",),
        media=(Path('/staged/a"b.mp4'), Path("/staged/video.MP4")),
        mcp=True,
        mcp_servers=("owner", "optional"),
    )
    plugin = {"pluginId": "extra@local", "environmentId": "local"}
    async with wire() as connection:
        task = start(connection, PersonalUsageSink(), coding=coding)
        await startup(connection, coding, fault="plugin")

        await connection.send(
            observed({**plugin, "type": "plugin", "id": "plugin"}),
            observed(
                {
                    **plugin,
                    "type": "mcpToolCall",
                    "id": "call",
                    "server": "owner",
                    "tool": "echo",
                }
            ),
            ANSWER,
        )
        turn = await task

    assert turn.model == "fixture"
    assert not owned_tasks()
