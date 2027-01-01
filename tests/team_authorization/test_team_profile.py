import asyncio
import json
import secrets
import stat
from itertools import count
from pathlib import Path

import pytest

from kora.plugins.harness.codex.app_server_rpc import AppServerRpc
from kora.plugins.harness.codex.app_server_turn import TurnError, TurnFailure
from kora.plugins.harness.codex.chatgpt import DISABLED_FEATURES, ChatGPTRefused
from kora.plugins.harness.codex.launch_configuration import (
    CODEX_VERSION,
    MODEL_PROVIDER,
    PROVIDER_KEY,
    CodexLaunchProfile,
)
from kora.plugins.harness.codex.team import TeamTurnRefused, team_turn
from kora.plugins.runtime.local.team_codex import MODEL, SANDBOX, isolated_launch
from kora.plugins.runtime.local.team_pi import agent_ready, isolated_pi_launch
from kora.protocols.agent_session_snapshot import checked_structured_output
from kora.protocols.lifetime import ProcessDomain
from kora.protocols.time import SystemClock
from kora.runner.filesystem import FilesystemError
from tests.api.support import storage_dir
from tests.plugins.harness.codex.test_app_server_output import (
    item,
    terminal_frame,
    terminal_params,
)
from tests.plugins.harness.codex.test_app_server_turn import STARTED, TURN, frame
from tests.plugins.harness.codex.test_app_server_turn_stop import owned_tasks
from tests.plugins.harness.codex.test_app_server_usage import FIRST, notice
from tests.plugins.harness.codex.test_chatgpt import HOME, WORK, reply, request
from tests.plugins.harness.codex.test_selected_startup import THREAD_ID, remaining_bytes
from tests.plugins.harness.codex.wire_fixture import Wire, future_deadline, wire

__all__ = ["storage_dir"]

PROFILE = CodexLaunchProfile(MODEL, "http://127.0.0.1:8081/v1", "read-only")


def test_offline_process_uses_only_its_private_paths_and_credential() -> None:
    root = Path("/private/team/data")
    binary = root.parent / "codex"
    credential = secrets.token_urlsafe(32)

    launch = isolated_launch(binary, root, 8081, credential, "marker")
    env = {row.name: row.value for row in launch.environment}
    with pytest.raises(TeamTurnRefused):
        isolated_launch(binary, root, 65536, credential, "marker")

    assert launch.executable == SANDBOX
    assert launch.argv[0] == SANDBOX
    assert credential not in str(launch.argv)
    assert "localhost:8081" in launch.argv[6]
    assert "(deny default)" in launch.argv[6]
    assert env == {
        "HOME": str(root / "home"),
        "CODEX_HOME": str(root / "codex"),
        "CODEX_SQLITE_HOME": str(root),
        "TMPDIR": str(root / "tmp"),
        "SHELL": "/bin/bash",
        "PATH": "/usr/bin:/bin",
        "CODEX_EXEC_SERVER_URL": "none",
        "KORA_TEAM_PROCESS": "marker",
        PROVIDER_KEY: credential,
    }


def test_pi_uses_a_private_provider_and_no_tools_or_discovery(
    storage_dir: Path,
) -> None:
    binary = storage_dir.parent / "pi"
    credential = secrets.token_urlsafe(32)
    agent = storage_dir / "agent"

    launch = isolated_pi_launch(binary, storage_dir, 8081, credential, "marker")
    env = {row.name: row.value for row in launch.environment}
    models = agent / "models.json"

    assert launch.domain is ProcessDomain.DETACHED
    assert launch.executable == launch.argv[0] == SANDBOX
    assert credential not in str(launch.argv)
    assert '(allow network-outbound (remote tcp "localhost:8081"))' in launch.argv[6]
    assert launch.argv[6].count("network") == 1
    assert "(deny default)" in launch.argv[6]
    assert "/private/etc/codex" not in launch.argv[6]
    assert launch.argv[7:-1] == (
        str(binary),
        "--offline",
        "--mode",
        "json",
        "--print",
        "--model",
        f"kora-team/{MODEL}",
        "--no-session",
        "--no-approve",
        "--no-tools",
        "--no-mcp",
        "--no-extensions",
        "--no-skills",
        "--no-context-files",
        "--no-prompt-templates",
        "--no-themes",
        "--system-prompt",
    )
    assert env == {
        "HOME": str(storage_dir / "home"),
        "TMPDIR": str(storage_dir / "tmp"),
        "PATH": "/usr/bin:/bin",
        "KORA_TEAM_PROCESS": "marker",
        "PI_CODING_AGENT_DIR": str(agent),
        "KORA_PI_API_KEY": credential,
    }
    assert list(agent.iterdir()) == [models]
    assert stat.S_IMODE(models.stat().st_mode) == 0o600
    assert json.loads(models.read_bytes()) == {
        "providers": {
            "kora-team": {
                "api": "openai-responses",
                "baseUrl": "http://127.0.0.1:8081/v1",
                "apiKey": "$KORA_PI_API_KEY",
                "models": [{"id": MODEL}],
            }
        }
    }
    assert not agent_ready(agent, 8081)


@pytest.mark.parametrize("port", [True, 0, 1023, 65536])
def test_pi_rejects_invalid_ports_before_configuration(
    storage_dir: Path, port: int
) -> None:
    binary = storage_dir.parent / "pi"

    with pytest.raises(TeamTurnRefused):
        isolated_pi_launch(binary, storage_dir, port, "offline", "marker")

    assert not list(storage_dir.iterdir())


@pytest.mark.parametrize("name", ["auth.json", "models-store.json"])
def test_pi_rechecks_a_ready_profile_during_a_native_store_lock(
    storage_dir: Path, name: str
) -> None:
    isolated_pi_launch(
        storage_dir.parent / "pi", storage_dir, 8081, "offline", "marker"
    )
    agent = storage_dir / "agent"
    for store in ("auth.json", "models-store.json"):
        (agent / store).write_bytes(b"{}")
        (agent / store).chmod(0o600)
    lock = agent / f"{name}.lock"
    assert agent_ready(agent, 8081)

    lock.mkdir()
    held = agent_ready(agent, 8081)
    (lock / "unexpected").touch()
    with pytest.raises(TeamTurnRefused):
        agent_ready(agent, 8081)
    (lock / "unexpected").unlink()
    (agent / name).write_bytes(b"[]")
    with pytest.raises(TeamTurnRefused):
        agent_ready(agent, 8081)

    assert held


@pytest.mark.parametrize(
    "fault", ["auth.json", "models-store.json", "models.json", "settings.json", "link"]
)
def test_pi_rejects_changes_to_the_private_profile(
    storage_dir: Path, fault: str
) -> None:
    isolated_pi_launch(
        storage_dir.parent / "pi", storage_dir, 8081, "offline", "marker"
    )
    agent = storage_dir / "agent"
    for store in ("auth.json", "models-store.json"):
        (agent / store).write_bytes(b"{}")
        (agent / store).chmod(0o600)
    assert agent_ready(agent, 8081)

    if fault == "link":
        (agent / "auth.json").unlink()
        (agent / "auth.json").symlink_to("models-store.json")
    else:
        (agent / fault).write_bytes(b"[]")

    with pytest.raises((TeamTurnRefused, FilesystemError, OSError)):
        agent_ready(agent, 8081)


async def prepare(connection: Wire, fault: str) -> None:
    await request(connection, "initialize")
    await connection.send(
        reply(
            1,
            {
                "userAgent": f"kora/{CODEX_VERSION} (test)",
                "platformFamily": "unix",
                "platformOs": "macos",
                "codexHome": str(HOME),
            },
        )
    )
    await request(connection, "initialized")
    assert await request(connection, "account/read") == {"refreshToken": False}
    await connection.send(
        reply(
            2,
            {
                "requiresOpenaiAuth": False,
                "account": {"type": "chatgpt"} if fault == "personal" else None,
            },
        )
    )
    if fault == "personal":
        return
    await request(connection, "config/read")
    provider = {
        "base_url": PROFILE.base_url if fault != "url" else "https://provider.invalid",
        "env_key": PROVIDER_KEY if fault != "key" else "OTHER_KEY",
        "wire_api": "responses",
        "requires_openai_auth": False,
        "supports_websockets": False,
        "credential_file": "foreign" if fault == "file" else None,
    }
    features = dict.fromkeys(DISABLED_FEATURES, False)
    features["shell_tool"] = fault == "tool"
    await connection.send(
        reply(
            3,
            {
                "config": {
                    "model": MODEL,
                    "model_provider": MODEL_PROVIDER,
                    "model_providers": {MODEL_PROVIDER: provider},
                    "features": features,
                    "web_search": "disabled",
                    "mcp_servers": {},
                    "sandbox_mode": "read-only",
                    "approval_policy": "on-request",
                    "shell_environment_policy": {"inherit": "none"},
                    "notify": [],
                }
            },
        )
    )
    if fault in ("url", "key", "file", "tool"):
        return
    params = await request(connection, "thread/start")
    assert params["environments"] == []
    shared = {"model": MODEL, "modelProvider": MODEL_PROVIDER, "cwd": str(WORK)}
    await connection.send(
        reply(
            4,
            {
                **shared,
                "approvalPolicy": "on-request",
                "approvalsReviewer": "user",
                "sandbox": {"type": "readOnly", "networkAccess": fault == "network"},
                "runtimeWorkspaceRoots": [],
                "instructionSources": [],
                "thread": {
                    **shared,
                    "id": THREAD_ID,
                    "ephemeral": True,
                    "environments": [],
                    "cliVersion": CODEX_VERSION,
                    "path": None,
                    "turns": [],
                    "forkedFromId": None,
                    "parentThreadId": None,
                },
            },
        )
    )
    if fault == "network":
        return
    await request(connection, "mcpServerStatus/list")
    await connection.send(
        reply(
            5,
            {
                "data": [{"name": "unexpected"}] if fault == "mcp" else [],
                "nextCursor": None,
            },
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "personal",
        "url",
        "key",
        "file",
        "tool",
        "network",
        "mcp",
        "reroute",
        "stop",
        "ok",
    ],
)
async def test_only_a_verified_team_thread_receives_input(fault: str) -> None:
    stop = asyncio.Event()
    authorized = asyncio.Event()

    async def authorize() -> None:
        authorized.set()

    async with wire() as connection:
        task = connection.start(
            team_turn(
                connection.rpc,
                PROFILE,
                home=HOME,
                workspace=WORK,
                prompt="Classify",
                schema={"type": "object"},
                deadline=future_deadline(),
                stop=stop,
                clock=SystemClock(),
                confirm=lambda: True,
                authorize=authorize,
            )
        )
        await prepare(connection, fault)

        if fault not in ("ok", "reroute", "stop"):
            with pytest.raises((TeamTurnRefused, ChatGPTRefused)):
                await task

            assert not authorized.is_set()
            return
        await request(connection, "turn/start")
        if fault == "stop":
            stop.set()
            with pytest.raises(TurnError) as stopped:
                await task

            assert authorized.is_set()
            assert stopped.value.reason is TurnFailure.STOP_BEFORE_START
            assert await remaining_bytes(connection) == b""
            assert not owned_tasks()
            return
        await connection.send(reply(6, STARTED))
        if fault == "reroute":
            await connection.send(frame({"method": "model/rerouted", "params": {}}))

            with pytest.raises(TeamTurnRefused):
                await task
            return
        usage = notice(FIRST, thread_id=THREAD_ID, turn_id=TURN)
        await connection.send(
            frame({"method": usage.method, "params": usage.params}),
            terminal_frame(
                terminal_params([item('{"ok":true}')], thread=THREAD_ID, turn=TURN)
            ),
        )
        result = await task

        assert authorized.is_set()
        assert result.billing_class == "api_key"
        assert result.usage[0].model == MODEL
        assert result.usage[0].output_tokens == 10
        assert checked_structured_output(result).value == {"ok": True}


@pytest.mark.asyncio
async def test_revocation_while_completing_a_buffered_notice_blocks_dispatch() -> None:
    pending = asyncio.Event()
    revoked = asyncio.Event()
    authorized = asyncio.Event()

    class Reader:
        def __init__(self, source: asyncio.StreamReader) -> None:
            self.source = source
            self.frames = 0

        async def readline(self) -> bytes:
            return await self.source.readline()

        async def read(self, size: int, /) -> bytes:
            self.frames += 1
            if self.frames == 6:
                pending.set()
                await revoked.wait()
                return b"{}}\n"
            line = await self.readline()
            if self.frames == 5:
                line += b'{"method":"progress","params":'
            assert len(line) < size
            return line

    async def authorize() -> None:
        authorized.set()
        if revoked.is_set():
            raise TeamTurnRefused()

    async with wire() as connection:
        rpc = AppServerRpc(
            Reader(connection.reader),
            connection.writer,
            clock=asyncio.get_running_loop().time,
            next_request_id=count(1).__next__,
            max_messages=20,
            max_frame_bytes=8192,
        )
        task = connection.start(
            team_turn(
                rpc,
                PROFILE,
                home=HOME,
                workspace=WORK,
                prompt="Must not leave",
                schema={"type": "object"},
                deadline=future_deadline(),
                stop=asyncio.Event(),
                clock=SystemClock(),
                confirm=lambda: True,
                authorize=authorize,
            )
        )
        await prepare(connection, "ok")
        await pending.wait()
        assert not authorized.is_set()

        revoked.set()
        with pytest.raises(TeamTurnRefused):
            await task
        connection.writer.write_eof()
        remainder = await connection.peer_reader.read()

        assert authorized.is_set()
        assert remainder == b""
