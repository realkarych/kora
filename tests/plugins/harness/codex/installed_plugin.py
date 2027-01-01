import asyncio
import json
import os
import shutil
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from itertools import count
from pathlib import Path

import pytest

from kora.plugins.harness.codex.app_server_rpc import AppServerRpc, Notification
from kora.plugins.harness.codex.app_server_startup import (
    StartupIdentity,
    initialize_app_server,
)
from kora.plugins.harness.codex.chatgpt import (
    ChatGPTFailure,
    ChatGPTRefused,
    StartupCall,
    server_names,
    start_chatgpt_thread,
    start_isolated_thread,
)
from kora.plugins.harness.codex.personal import FRAME_BYTES, personal_launch
from kora.plugins.harness.codex.selected_startup import fields, single_entry
from kora.plugins.harness.workspace import AgentWorkspace


class RecordingStartupCall(StartupCall):
    def __init__(
        self,
        rpc: AppServerRpc,
        deadline: float,
        stop: asyncio.Event,
        *,
        observe: Callable[[Notification], None] | None = None,
    ) -> None:
        super().__init__(rpc, deadline, stop, observe=observe)
        self.methods: list[str] = []
        self.extra_observe = observe

    def observe_startup(self, notice: Notification) -> None:
        if self.extra_observe is not None and self.observe is not self.extra_observe:
            self.extra_observe(notice)
        super().observe_startup(notice)

    async def __call__(
        self,
        method: str,
        params: dict[str, object],
        *,
        at_send: Callable[[Notification], None] | None = None,
    ) -> dict[str, object]:
        self.methods.append(method)
        return await super().__call__(method, params, at_send=at_send)


def install_plugin(root: Path, home: Path, marker: Path) -> None:
    market = root / "market"
    directory = market / ".agents/plugins"
    directory.mkdir(parents=True)
    plugin = market / "plugins/sample"
    (plugin / ".codex-plugin").mkdir(parents=True)
    (directory / "marketplace.json").write_text(
        json.dumps(
            {
                "name": "local",
                "plugins": [
                    {
                        "name": "sample",
                        "source": {"source": "local", "path": "./plugins/sample"},
                        "policy": {
                            "installation": "AVAILABLE",
                            "authentication": "ON_INSTALL",
                        },
                        "category": "Productivity",
                    }
                ],
            }
        )
    )
    (plugin / ".codex-plugin/plugin.json").write_text(
        json.dumps({"name": "sample", "version": "1.0.0", "mcpServers": "./.mcp.json"})
    )
    command = {"command": "/usr/bin/touch", "args": [str(marker)]}
    (plugin / ".mcp.json").write_text(json.dumps({"mcpServers": {"fixture": command}}))
    shutil.copytree(plugin, home / "plugins/cache/local/sample/1.0.0")
    (home / "config.toml").write_text(
        'cli_auth_credentials_store = "file"\n'
        'mcp_oauth_credentials_store = "file"\n'
        '[marketplaces.local]\nsource_type = "local"\n'
        f"source = {json.dumps(str(market))}\n"
        '[plugins."sample@local"]\nenabled = true\n'
    )


@asynccontextmanager
async def installed_server(
    root: Path,
    home: Path,
    workspace: AgentWorkspace,
    observe: Callable[[Notification], None] | None = None,
) -> AsyncGenerator[RecordingStartupCall]:
    binary = Path(os.environ["KORA_TEST_CODEX_PLUGIN"]).resolve(strict=True)
    launch = personal_launch(binary, home, root, workspace)
    policy = (
        "(version 1)(allow default)(deny network*)(deny file-write*)"
        f'(allow file-write* (subpath {json.dumps(str(root))}) (literal "/dev/null"))'
    )
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/sandbox-exec",
        "-p",
        policy,
        *launch.argv,
        env={entry.name: entry.value for entry in launch.environment},
        cwd=workspace.root,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 15
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        rpc = AppServerRpc(
            process.stdout,
            process.stdin,
            clock=loop.time,
            next_request_id=count(1).__next__,
            max_frame_bytes=FRAME_BYTES,
            max_messages=256,
        )
        await initialize_app_server(
            rpc,
            StartupIdentity("0.180.0", "macos", home, "kora", "1"),
            deadline=deadline,
            experimental_api=True,
            observe=observe,
        )
        call = RecordingStartupCall(rpc, deadline, asyncio.Event(), observe=observe)
        yield call
    finally:
        if process.stdin is not None:
            process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 5)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise

    assert process.returncode == 0


@pytest.mark.asyncio
async def test_installed_isolated_thread_excludes_local_instructions_and_servers(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    home, marker = root / "codex", root / "started"
    install_plugin(root, home, marker)
    with (home / "config.toml").open("a") as config:
        config.write(
            '[mcp_servers.standalone]\ncommand = "/usr/bin/touch"\n'
            f"args = [{json.dumps(str(marker))}]\n"
        )
    workspace = AgentWorkspace.scratch(root / "work", "/usr/bin:/bin")
    (home / "AGENTS.md").write_text("Profile instructions")
    (workspace.root / "AGENTS.md").write_text("Project instructions")
    cwd = str(workspace.root)

    async with installed_server(root, home, workspace) as call:
        response = await call("config/read", {"cwd": cwd, "includeLayers": False})
        names = server_names(fields(response["config"]))
        thread = await start_isolated_thread(call, cwd, names)

    assert names == {"standalone"}
    assert thread.thread_id
    assert call.methods == ["config/read", "thread/start", "mcpServerStatus/list"]
    assert not marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("control", "mcp"), [(True, False), (False, False), (False, True)]
)
@pytest.mark.parametrize("market", ["missing", "changed", "available"])
@pytest.mark.parametrize("layout", [".codex-plugin", ".claude-plugin"])
async def test_installed_codex_plugin_startup(
    tmp_path: Path, control: bool, mcp: bool, market: str, layout: str
) -> None:
    root = tmp_path.resolve()
    home, marker = root / "codex", root / "started"
    install_plugin(root, home, marker)
    if layout == ".claude-plugin":
        for plugin in (
            root / "market/plugins/sample",
            home / "plugins/cache/local/sample/1.0.0",
        ):
            (plugin / ".codex-plugin").rename(plugin / layout)
    if market == "missing":
        (root / "market").rename(root / "unavailable")
    elif market == "changed":
        (root / "market/plugins/sample/.mcp.json").write_text("{}")
    workspace = AgentWorkspace.scratch(root / "work", "/usr/bin:/bin", mcp=mcp)
    notices: list[str] = []

    def observe(notice: Notification) -> None:
        if notice.method == "mcpServer/startupStatus/updated":
            params = fields(notice.params)
            assert params["name"] == "fixture"
            notices.append(str(params["status"]))

    async with installed_server(root, home, workspace, observe) as call:
        if control:
            await call("thread/start", {"cwd": str(workspace.root), "ephemeral": True})
            await call.wait_until(lambda: "failed" in notices)
        elif market == "changed":
            with pytest.raises(ChatGPTRefused) as refused:
                await start_chatgpt_thread(
                    call, workspace, root / "scratch", None, home=home
                )
            assert refused.value.reason is ChatGPTFailure.TOOLS
            assert "thread/start" not in call.methods
            assert call.methods == ["config/read", "plugin/installed", "plugin/read"]
        else:
            thread = await start_chatgpt_thread(
                call, workspace, root / "scratch", None, home=home
            )
            listing = await call("mcpServerStatus/list", {"threadId": thread.thread_id})
            if market == "missing":
                assert listing["data"] == []
            else:
                row = single_entry(listing["data"])
                assert row["name"] == "fixture"
                assert row["pluginId"] == "sample@local"
                assert row["runtimeStatus"] == "disabled"

    assert marker.exists() is control
    assert ("thread/start" in call.methods) is (control or market != "changed")
    assert notices == (["starting", "failed"] if control else [])
