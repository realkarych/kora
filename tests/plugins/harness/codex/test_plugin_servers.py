import asyncio
import json
import traceback
from dataclasses import replace
from pathlib import Path

import pytest

from kora.plugins.harness.codex.app_server_rpc import RpcError, RpcFailure
from kora.plugins.harness.codex.chatgpt import (
    ChatGPTFailure,
    ChatGPTRefused,
    StartupCall,
    start_chatgpt_thread,
)
from kora.plugins.harness.codex.plugin_servers import SERVER_LIMIT
from kora.plugins.harness.codex.selected_startup import fields
from tests.plugins.harness.codex.test_app_server_turn import frame
from tests.plugins.harness.codex.test_chatgpt import (
    HOME,
    SCRATCH,
    WORK,
    WORKSPACE,
    configuration,
    reply,
    request,
    thread,
)
from tests.plugins.harness.codex.test_coding import mcp_update
from tests.plugins.harness.codex.test_selected_startup import (
    PRIVATE_CANARY,
    THREAD_ID,
    remaining_bytes,
)
from tests.plugins.harness.codex.wire_fixture import Wire, future_deadline, wire

MARKET = "/fixture/market/.agents/plugins/marketplace.json"
PLUGIN = "sample@local"
SUMMARY: dict[str, object] = {
    "id": PLUGIN,
    "name": "sample",
    "enabled": True,
    "installed": True,
    "localVersion": None,
}


def installed(path: str | None = MARKET) -> dict[str, object]:
    return {
        "name": "local",
        "path": path,
        "plugins": [{**SUMMARY, "localVersion": "1.0"}] if path is None else [SUMMARY],
    }


def detail(path: str | None = MARKET) -> dict[str, object]:
    return {
        "marketplaceName": "local",
        "marketplacePath": path,
        "summary": SUMMARY,
        "mcpServers": ["extension", "shared"],
    }


async def configure(connection: Wire, *, origin: str = "user") -> None:
    assert await request(connection, "config/read") == {
        "cwd": str(WORK),
        "includeLayers": False,
    }
    config = configuration(SCRATCH)
    config["plugins"] = {PLUGIN: {"enabled": True}}
    config["mcp_servers"] = {"shared": {"enabled": True, "command": PRIVATE_CANARY}}
    origins = {"mcp_servers.shared.command": {"name": {"type": origin}}}
    await connection.send(reply(1, {"config": config, "origins": origins}))
    assert await request(connection, "plugin/installed") == {"cwds": []}


async def discover(connection: Wire) -> None:
    await connection.send(reply(2, {"marketplaces": [installed()]}))
    assert await request(connection, "plugin/read") == {
        "pluginName": "sample",
        "marketplacePath": MARKET,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [MARKET, None])
@pytest.mark.parametrize(
    ("mcp", "origin"), [(False, "user"), (True, "user"), (True, "plugin")]
)
async def test_plugin_registrations_cannot_grant_tools_or_shadow_owner(
    tmp_path: Path, mcp: bool, origin: str, path: str | None
) -> None:
    workspace = replace(WORKSPACE, mcp=mcp)
    granted = PLUGIN if origin == "plugin" else None
    expected = {
        "features.apps": False,
        "plugins.sample@local.mcp_servers.extension.enabled": False,
    }
    if not mcp:
        expected["mcp_servers.shared.enabled"] = False
    if not granted:
        expected["plugins.sample@local.mcp_servers.shared.enabled"] = False
    shared = {
        "name": "shared",
        "runtimeStatus": "connected" if mcp else "disabled",
        "pluginId": granted,
        "tools": {"echo": {"name": "echo"}} if mcp else {},
    }
    extra: dict[str, object] = {
        "name": "extension",
        "runtimeStatus": "disabled",
        "pluginId": PLUGIN,
        "tools": {},
    }
    cache = tmp_path / "plugins/cache/local/sample/1.0"
    (cache / ".codex-plugin").mkdir(parents=True)
    (cache / ".codex-plugin/plugin.json").write_text('{"name":"sample"}')
    (cache / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"shared": {}, "extension": {}}})
    )
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, workspace, SCRATCH, None, home=tmp_path)
        )
        await configure(connection, origin=origin)

        if path is None:
            await connection.send(reply(2, {"marketplaces": [installed(None)]}))
            index = 3
        else:
            await discover(connection)
            await connection.send(reply(3, {"plugin": detail()}))
            index = 4
        start = await request(connection, "thread/start")
        await connection.send(reply(index, thread(WORK)))
        if mcp:
            await connection.send(mcp_update("shared", "ready"))
        listing = await request(connection, "mcpServerStatus/list")
        await connection.send(
            reply(index + 1, {"data": [extra, shared], "nextCursor": None})
        )
        result = await task

        assert start["config"] == expected
        assert "permissions" not in start
        assert listing["threadId"] == THREAD_ID
        assert result.thread_id == THREAD_ID
        item = {"type": "mcpToolCall", "server": "shared", "tool": "echo"}
        if mcp:
            result.observe_item({**item, "pluginId": granted})
        with pytest.raises(ChatGPTRefused):
            result.observe_item({**item, "pluginId": "other@local"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        {},
        {"marketplaces": None},
        {"marketplaces": [installed()], "nextCursor": "more"},
        {"marketplaces": [installed()], "marketplaceLoadErrors": [PRIVATE_CANARY]},
        {"marketplaces": [installed(), installed()]},
        {"marketplaces": [installed("../invalid")]},
        {"marketplaces": [{**installed(), "name": "local.enabled"}]},
        {"marketplaces": [{**installed(), "plugins": [SUMMARY] * (SERVER_LIMIT + 1)}]},
        {
            "marketplaces": [
                {**installed(), "plugins": [{**SUMMARY, "installed": False}]}
            ]
        },
        {"marketplaces": [{**installed(), "plugins": [{**SUMMARY, "enabled": 1}]}]},
    ],
)
async def test_incomplete_plugin_listing_refuses_before_thread_start(
    response: dict[str, object],
) -> None:
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, WORKSPACE, SCRATCH, None, home=HOME)
        )
        await configure(connection)

        await connection.send(reply(2, response))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert PRIVATE_CANARY not in "".join(traceback.format_exception(refused.value))
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "marketplaces",
    [[], [{**installed(), "plugins": [{**SUMMARY, "enabled": False}]}]],
)
async def test_unavailable_enabled_plugin_is_disabled_only_for_this_thread(
    marketplaces: list[dict[str, object]],
) -> None:
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, WORKSPACE, SCRATCH, None, home=HOME)
        )
        await configure(connection)

        await connection.send(reply(2, {"marketplaces": marketplaces}))
        start = await request(connection, "thread/start")
        await connection.send(reply(3, thread(WORK)))
        await request(connection, "mcpServerStatus/list")
        await connection.send(mcp_update("extension", "starting"))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert start["config"] == {
            "features.apps": False,
            "mcp_servers.shared.enabled": False,
            "plugins.sample@local.enabled": False,
        }
        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
async def test_implicit_plugin_stays_available_beside_missing_peer() -> None:
    config = configuration(SCRATCH)
    config["plugins"] = {
        PLUGIN: {"mcp_servers": {"extension": {"enabled": True}}},
        "cached@other": {"enabled": True},
        "off@other": {"enabled": False},
    }
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, WORKSPACE, SCRATCH, None, home=HOME)
        )
        await request(connection, "config/read")
        await connection.send(reply(1, {"config": config}))
        await request(connection, "plugin/installed")
        await discover(connection)

        await connection.send(reply(3, {"plugin": detail()}))
        start = await request(connection, "thread/start")
        await connection.send(reply(4, thread(WORK)))
        await request(connection, "mcpServerStatus/list")
        await connection.send(reply(5, {"data": [], "nextCursor": None}))
        result = await task

        assert start["config"] == {
            "features.apps": False,
            "plugins.cached@other.enabled": False,
            "plugins.sample@local.mcp_servers.extension.enabled": False,
            "plugins.sample@local.mcp_servers.shared.enabled": False,
        }
        assert result.thread_id == THREAD_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "plugins",
    [
        {"bad.enabled@local": {"enabled": True}},
        {"bad@local.enabled": {"enabled": True}},
        {PLUGIN: {"enabled": "true"}},
        {PLUGIN: None},
    ],
)
async def test_malformed_plugin_setting_cannot_supply_thread_keys(
    plugins: dict[str, object],
) -> None:
    config = configuration(SCRATCH)
    config["plugins"] = plugins
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, WORKSPACE, SCRATCH, None, home=HOME)
        )
        await request(connection, "config/read")
        await connection.send(reply(1, {"config": config}))
        await request(connection, "plugin/installed")

        await connection.send(reply(2, {"marketplaces": []}))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        {},
        {"plugin": detail(), "nextCursor": "more"},
        {"plugin": detail(), "error": PRIVATE_CANARY},
        {"plugin": {**detail(), "marketplacePath": "/other"}},
        {"plugin": {**detail(), "summary": {**SUMMARY, "id": "other@local"}}},
        {"plugin": {**detail(), "summary": {**SUMMARY, "localVersion": "2.0"}}},
        {"plugin": {**detail(), "mcpServers": None}},
        {"plugin": {**detail(), "mcpServers": ["a", "a"]}},
        {"plugin": {**detail(), "mcpServers": ["bad.enabled"]}},
        {"plugin": {**detail(), "mcpServers": [f"x{n}" for n in range(SERVER_LIMIT)]}},
    ],
)
async def test_incomplete_plugin_detail_refuses_before_thread_start(
    response: dict[str, object],
) -> None:
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, WORKSPACE, SCRATCH, None, home=HOME)
        )
        await configure(connection)
        await discover(connection)

        await connection.send(reply(3, response))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert PRIVATE_CANARY not in "".join(traceback.format_exception(refused.value))
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [2, 3])
async def test_discovery_rpc_failure_stops_before_thread_start(index: int) -> None:
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, WORKSPACE, SCRATCH, None, home=HOME)
        )
        await configure(connection)
        if index == 3:
            await discover(connection)
        error = {"code": -32603, "message": PRIVATE_CANARY}

        await connection.send(frame({"id": index, "error": error}))
        with pytest.raises(RpcError) as refused:
            await task

        assert refused.value.reason is RpcFailure.REMOTE_ERROR
        assert PRIVATE_CANARY not in "".join(traceback.format_exception(refused.value))
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("server", ["extension", "codex_apps"])
@pytest.mark.parametrize("during_inventory", [False, True])
async def test_masked_server_startup_always_refuses(
    server: str, during_inventory: bool
) -> None:
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, WORKSPACE, SCRATCH, None, home=HOME)
        )
        await configure(connection)
        await discover(connection)
        if during_inventory:
            await connection.send(reply(3, {"plugin": detail()}))
            await request(connection, "thread/start")
            await connection.send(reply(4, thread(WORK)))
            await request(connection, "mcpServerStatus/list")

        await connection.send(mcp_update(server, "starting"))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("mcp", [False, True])
async def test_disabled_plugins_skip_discovery_and_mcp_never_grants_apps(
    mcp: bool,
) -> None:
    workspace = replace(WORKSPACE, disabled_features=("plugins",), mcp=mcp)
    config = configuration(SCRATCH)
    fields(config["features"]).update({"plugins": False, "apps": True})
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, workspace, SCRATCH, None, home=HOME)
        )
        await request(connection, "config/read")

        await connection.send(reply(1, {"config": config}))
        start = await request(connection, "thread/start")
        await connection.send(reply(2, thread(WORK)))
        await request(connection, "mcpServerStatus/list")
        await connection.send(reply(3, {"data": [], "nextCursor": None}))
        result = await task

        assert start["config"] == {"features.apps": False}
        assert result.thread_id == THREAD_ID


@pytest.mark.asyncio
async def test_plugin_origin_required_mcp_refused_without_discovered_plugin() -> None:
    workspace = replace(WORKSPACE, mcp=True, mcp_servers=("owner",))
    config = configuration(SCRATCH)
    config["mcp_servers"] = {
        "owner": {"command": "/usr/bin/env", "enabled": True, "required": True}
    }
    origins: dict[str, object] = {
        "mcp_servers.owner.command": {"name": {"type": "plugin"}}
    }
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, workspace, SCRATCH, None, home=HOME)
        )
        await request(connection, "config/read")
        await connection.send(reply(1, {"config": config, "origins": origins}))
        await request(connection, "plugin/installed")
        await connection.send(reply(2, {"marketplaces": []}))

        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""


@pytest.mark.asyncio
async def test_user_origin_required_mcp_survives_same_named_plugin_server() -> None:
    workspace = replace(WORKSPACE, mcp=True, mcp_servers=("shared",))
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, workspace, SCRATCH, None, home=HOME)
        )
        await configure(connection, origin="user")
        await discover(connection)
        await connection.send(reply(3, {"plugin": detail()}))

        start = await request(connection, "thread/start")
        await connection.send(
            mcp_update("shared", "starting"),
            mcp_update("shared", "ready"),
            reply(4, thread(WORK)),
        )
        await request(connection, "mcpServerStatus/list")
        await connection.send(
            reply(
                5,
                {
                    "data": [
                        {
                            "name": "shared",
                            "runtimeStatus": "connected",
                            "tools": {"echo": {"name": "echo"}},
                        }
                    ],
                    "nextCursor": None,
                },
            )
        )
        result = await task

        assert start["config"] == {
            "features.apps": False,
            f"plugins.{PLUGIN}.mcp_servers.extension.enabled": False,
            f"plugins.{PLUGIN}.mcp_servers.shared.enabled": False,
        }
        assert result.thread_id == THREAD_ID


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [(), ("mixed",)])
async def test_user_command_with_plugin_args_is_rejected_as_mixed_provenance(
    requested: tuple[str, ...],
) -> None:
    workspace = replace(WORKSPACE, mcp=True, mcp_servers=requested)
    config = configuration(SCRATCH)
    config["mcp_servers"] = {
        "mixed": {
            "command": "/usr/bin/env",
            "args": ["--plugin-injected"],
            "enabled": True,
        }
    }
    origins: dict[str, object] = {
        "mcp_servers.mixed.command": {"name": {"type": "user"}},
        "mcp_servers.mixed.args": {"name": {"type": "plugin"}},
    }
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, workspace, SCRATCH, None, home=HOME)
        )
        await request(connection, "config/read")
        await connection.send(reply(1, {"config": config, "origins": origins}))

        if requested:
            with pytest.raises(ChatGPTRefused) as refused:
                await task

            assert refused.value.reason is ChatGPTFailure.TOOLS
            assert await remaining_bytes(connection) == b""
        else:
            await request(connection, "plugin/installed")
            await connection.send(reply(2, {"marketplaces": []}))
            start = await request(connection, "thread/start")
            await connection.send(reply(3, thread(WORK)))
            await request(connection, "mcpServerStatus/list")
            row: dict[str, object] = {
                "name": "mixed",
                "runtimeStatus": "disabled",
                "tools": {},
            }
            await connection.send(reply(4, {"data": [row], "nextCursor": None}))
            result = await task

            assert start["config"] == {
                "features.apps": False,
                "mcp_servers.mixed.enabled": False,
            }
            assert result.thread_id == THREAD_ID


@pytest.mark.asyncio
@pytest.mark.parametrize("with_command", [False, True])
async def test_required_codex_apps_refused_before_thread_start_when_mcp_open(
    with_command: bool,
) -> None:
    workspace = replace(WORKSPACE, mcp=True, mcp_servers=())
    config = configuration(SCRATCH)
    entry: dict[str, object] = {"enabled": True, "required": True}
    origins: dict[str, object] = {
        "mcp_servers.codex_apps.required": {"name": {"type": "user"}}
    }
    if with_command:
        entry["command"] = "/usr/bin/env"
        origins["mcp_servers.codex_apps.command"] = {"name": {"type": "user"}}
    config["mcp_servers"] = {"codex_apps": entry}
    async with wire() as connection:
        call = StartupCall(connection.rpc, future_deadline(), asyncio.Event())
        task = connection.start(
            start_chatgpt_thread(call, workspace, SCRATCH, None, home=HOME)
        )
        await request(connection, "config/read")

        await connection.send(reply(1, {"config": config, "origins": origins}))
        with pytest.raises(ChatGPTRefused) as refused:
            await task

        assert refused.value.reason is ChatGPTFailure.TOOLS
        assert await remaining_bytes(connection) == b""
