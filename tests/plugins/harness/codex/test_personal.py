import asyncio
import json
import os
import signal
import stat
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from kora.conformance.harness import ConformanceSink, Trace
from kora.harness import Claude, Codex, Pi
from kora.ir.json import JsonObject
from kora.plugins.harness.codex.chatgpt import (
    DISABLED_FEATURES,
    PERSONAL_ENABLED,
    SERVER_LIMIT,
    TEAM_DISABLED,
    ChatGPTRefused,
    check_servers,
)
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.personal import (
    FRAME_BYTES,
    PersonalClosure,
    PersonalTurnError,
    personal_launch,
    run_gated_chatgpt_turn,
    run_personal_turn,
)
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.evidence import (
    EvidenceScope,
    NormalCompletionQuiescence,
    TerminationReceipt,
)
from kora.protocols.harness import UsageEvent
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import GrantBinding
from kora.protocols.lifetime import new_operation_id
from kora.protocols.time import SystemClock
from kora.runner.filesystem import FilesystemError
from kora.runner.processes import GatedProcess, start_gated
from kora.runner.registry import FirstClosureRecord, RegistryHead, Retired
from tests.plugins.harness.codex.test_app_server_errors import detail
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
from tests.plugins.harness.codex.test_app_server_usage import FIRST, notice
from tests.plugins.harness.codex.test_chatgpt import configuration, thread
from tests.plugins.harness.codex.test_selected_startup import THREAD_ID
from tests.protocols.runtime_documents import ATTEMPT, grant, grant_snapshot
from tests.support.local_peers import identity_of

SERVER_STARTUP = """
import json, os, sys
assert not os.listdir()
def request(method):
    message = json.loads(sys.stdin.readline())
    assert message["method"] == method
    return message.get("params")
def send(key):
    sys.stdout.write(responses[key])
    sys.stdout.flush()
responses = json.loads(''.join(sys.argv[1:-1]))
request("initialize")
send("init")
request("initialized")
assert request("account/read") == {"refreshToken":False}
send("account")
request("config/read")
send("config")
assert request("plugin/installed") == {"cwds":[]}
send("plugins")
"""
WORKSPACE_STARTUP = (
    SERVER_STARTUP
    + """
start = request("thread/start")
assert start["config"] == {"features.apps":False}
assert start["environments"] == [{
    "environmentId":"local","cwd":os.getcwd(),"runtimeWorkspaceRoots":[os.getcwd()]
}]
assert start["sandbox"] == "workspace-write"
assert start["approvalPolicy"] == "never"
assert "baseInstructions" not in start
send("thread")
request("mcpServerStatus/list")
send("tools")
if sys.argv[-1] == "refuse_delivery":
    assert not sys.stdin.read()
    sys.exit(0)
params = request("turn/start")
assert params["input"] == [
    {"type":"text", "text":responses["prompt"]},
    *({"type":"localImage", "path":path} for path in responses["images"]),
]
for path in responses["images"]:
    with open(path, "rb") as stream:
        assert stream.read(2) == bytes.fromhex("ffd8")
assert params["outputSchema"] == responses["schema"]
"""
)
SERVER = (
    WORKSPACE_STARTUP
    + """
send("turn")
if responses["barrier"]:
    import time
    directory, parties = responses["barrier"]
    with open(os.path.join(directory, str(os.getpid())), "x"):
        pass
    deadline = time.monotonic() + 40
    while len(os.listdir(directory)) < parties:
        assert time.monotonic() < deadline
        time.sleep(0.01)
if sys.argv[-1] == "interrupt":
    request("turn/interrupt")
    send("interrupt")
elif sys.argv[-1] == "interrupted":
    send("interrupted")
elif sys.argv[-1] in ("complete", "stuck"):
    send("answer")
    if sys.argv[-1] == "stuck":
        import signal
        signal.pause()
assert not sys.stdin.read()
"""
)


class Sink(ConformanceSink):
    def __init__(self) -> None:
        super().__init__(16, Trace())
        self.used = asyncio.Event()

    def emit(self, kind: str, data: JsonObject) -> None:
        super().emit(kind, data)
        self.used.set()


def server(
    root: Path,
    home: Path,
    workspace: Path,
    mode: str,
    *,
    prompt: str = "first run",
    schema: JsonObject | None = None,
    answer: str = '{"id":1}',
    answer_frames: bytes | None = None,
    turn_reply: dict[str, object] | None = None,
    barrier: tuple[str, int] | None = None,
    error_code: str | None = None,
    images: tuple[Path, ...] = (),
    script: str = SERVER,
) -> GatedProcess:
    launch = personal_launch(
        Path(sys.executable),
        home,
        root,
        AgentWorkspace.scratch(workspace, "/usr/bin:/bin"),
    )
    usage = notice(FIRST, thread_id=THREAD_ID, turn_id=TURN)

    def reply(index: int, value: object) -> str:
        return frame({"id": index, "result": value}).decode()

    responses = {
        "barrier": barrier,
        "images": list(map(str, images)),
        "prompt": prompt,
        "schema": schema if schema is not None else {"type": "object"},
        "interrupted": completed(thread=THREAD_ID, status="interrupted").decode(),
        "init": reply(
            1,
            {
                "userAgent": f"kora/{CODEX_VERSION} (test)",
                "platformFamily": "unix",
                "platformOs": "linux" if sys.platform == "linux" else "macos",
                "codexHome": str(home),
            },
        ),
        "account": reply(
            2, {"requiresOpenaiAuth": True, "account": {"type": "chatgpt"}}
        ),
        "config": reply(3, {"config": configuration(root / "scratch")}),
        "plugins": reply(4, {"marketplaces": []}),
        "thread": reply(5, thread(workspace)),
        "tools": reply(6, {"data": [], "nextCursor": None}),
        "turn": reply(7, STARTED if turn_reply is None else turn_reply)
        + frame({"method": usage.method, "params": usage.params}).decode(),
        "answer": completed(
            thread=THREAD_ID, status="failed", error=detail(error_code)
        ).decode()
        if error_code is not None
        else terminal_frame(
            terminal_params([item(answer)], thread=THREAD_ID, turn=TURN)
        ).decode(),
        "interrupt": reply(8, {})
        + completed(thread=THREAD_ID, status="interrupted").decode(),
    }
    if answer_frames is not None:
        responses["answer"] = answer_frames.decode()
    encoded = json.dumps(responses)
    chunks = (encoded[index : index + 65536] for index in range(0, len(encoded), 65536))
    argv = (sys.executable, "-I", "-c", script, *chunks, mode)
    clock = SystemClock()
    descriptor = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return start_gated(
            launch.model_copy(update={"argv": argv}),
            new_operation_id(),
            descriptor,
            clock.monotonic_ns() + 10_000_000_000,
            clock,
            stdio_limit=FRAME_BYTES,
        )
    finally:
        os.close(descriptor)


def local_closure(root: Path) -> PersonalClosure:
    dispatch = grant(1, process=identity_of(os.getpid()).model_dump(mode="json"))
    return PersonalClosure(
        registry=root / "registry",
        grant=GrantBinding.model_validate(dispatch),
        history=GrantHistorySnapshot.model_validate(grant_snapshot([dispatch])),
        attempt_id=ATTEMPT,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["complete", "interrupt", "cancel"])
async def test_one_gated_session_settles(tmp_path: Path, mode: str) -> None:
    root = tmp_path.resolve()
    home, workspace = root / "home", root / "workspace"
    sink, stop = Sink(), asyncio.Event()
    closure = local_closure(root)
    gate = server(root, home, workspace, mode)
    task = asyncio.create_task(
        run_gated_chatgpt_turn(
            gate,
            home=home,
            workspace=AgentWorkspace(workspace, (), (), "/usr/bin:/bin", False),
            scratch=root / "scratch",
            prompt="first run",
            output_schema={"type": "object"},
            sink=sink,
            deadline=asyncio.get_running_loop().time() + 10,
            stop=stop,
            closure=closure,
        )
    )

    try:
        await asyncio.wait_for(sink.used.wait(), 10)
        before_close = closure.evidence
        assert before_close is None
        if mode == "interrupt":
            stop.set()
        if mode == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            turn = await task
            if mode == "complete":
                assert turn.result.output is not None
                assert turn.result.output.value == {"id": 1}
            else:
                assert turn.result.data.subtype == "codex_interrupted"
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert gate.closed
    assert gate.returncode == 0
    evidence = closure.evidence
    assert evidence is not None
    assert isinstance(evidence.runtime, NormalCompletionQuiescence)
    assert evidence.runtime.scope == EvidenceScope.LEADER_GROUP
    (dispatch,) = evidence.dispatchers
    assert dispatch.dispatcher_key() == (closure.grant.dispatcher_id, 1)
    leaf = closure.registry / dispatch.quiescence.evidence_ref.removeprefix("registry:")
    assert FirstClosureRecord.model_validate_json(leaf.read_bytes()).closure == dispatch
    assert gate.registration is not None
    with pytest.raises(FilesystemError):
        local_closure(root).register(gate.registration)
    (event,) = sink.events
    assert isinstance(event, UsageEvent)
    assert event.data.billing_class == "subscription"
    assert not list(workspace.iterdir())


@pytest.mark.asyncio
async def test_unresponsive_server_cannot_report_success(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    home, workspace = root / "home", root / "workspace"
    gate = server(root, home, workspace, "stuck")
    closure = local_closure(root)

    with pytest.raises(PersonalTurnError, match="shutdown_timeout"):
        await run_gated_chatgpt_turn(
            gate,
            home=home,
            workspace=AgentWorkspace(workspace, (), (), "/usr/bin:/bin", False),
            scratch=root / "scratch",
            prompt="first run",
            output_schema={"type": "object"},
            sink=Sink(),
            deadline=asyncio.get_running_loop().time() + 10,
            stop=asyncio.Event(),
            closure=closure,
        )

    assert gate.closed
    assert gate.returncode == -signal.SIGKILL
    assert closure.evidence is not None
    assert isinstance(closure.evidence.runtime, TerminationReceipt)
    assert closure.evidence.runtime.scope == EvidenceScope.LEADER_GROUP


def test_private_scratch_starts_empty_and_refuses_an_existing_directory(
    tmp_path: Path,
) -> None:
    location = tmp_path / "workspace"
    path = "/opt/dev/bin:/usr/bin:/bin"

    workspace = AgentWorkspace.scratch(location, path)
    with pytest.raises(FileExistsError):
        AgentWorkspace.scratch(location, path)

    assert workspace.root == location
    assert stat.S_IMODE(location.stat().st_mode) == 0o700
    assert not list(location.iterdir())
    assert workspace.images == workspace.skills == ()
    assert not workspace.mcp
    assert workspace.search_path == path


def test_personal_launch_uses_only_the_operator_sign_in(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    home, executable = root / "profile", root / "codex"

    launch = personal_launch(
        executable,
        home,
        root,
        AgentWorkspace(root / "workspace", (), (), "/usr/bin:/bin", False),
    )

    assert {entry.name: entry.value for entry in launch.environment} == {
        "HOME": str(root / "scratch"),
        "TMPDIR": str(root / "scratch"),
        "SHELL": "/bin/bash",
        "PATH": "/usr/bin:/bin",
        "CODEX_HOME": str(home),
        "CODEX_SQLITE_HOME": str(root),
    }
    assert "--disable" not in launch.argv
    assert "skills.bundled.enabled=false" not in launch.argv
    assert "include_apps_instructions=false" not in launch.argv
    assert 'history.persistence="none"' in launch.argv
    assert "analytics.enabled=false" in launch.argv
    assert set(PERSONAL_ENABLED) == {
        arg
        for flag, arg in zip(launch.argv, launch.argv[1:], strict=False)
        if flag == "--enable"
    }
    assert 'web_search="live"' in launch.argv
    assert 'sandbox_mode="workspace-write"' in launch.argv


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [False, True])
async def test_unavailable_turn_does_not_start(tmp_path: Path, stopped: bool) -> None:
    stop = asyncio.Event()
    if stopped:
        stop.set()
    sink = Sink()
    closure = local_closure(tmp_path.resolve())

    with pytest.raises(PersonalTurnError) as refused:
        await run_personal_turn(
            executable=tmp_path / "absent",
            prompt="must not be sent",
            output_schema={"type": "object"},
            sink=sink,
            deadline=asyncio.get_running_loop().time(),
            stop=stop,
            closure=closure,
        )

    assert str(refused.value) == (
        "turn_stop_before_start" if stopped else "rpc_deadline"
    )
    assert not sink.events
    assert closure.evidence is not None
    runtime = closure.evidence.runtime
    assert isinstance(runtime, TerminationReceipt)
    assert runtime.scope == EvidenceScope.NO_RUNNER_STARTED
    name = runtime.evidence_ref.removeprefix("registry:")
    record = RegistryHead.model_validate_json(
        (closure.registry / f"{name}.json").read_bytes()
    )
    assert isinstance(record.entry, Retired)
    assert record.entry.runner is None
    assert record.entry.receipt == runtime
    assert not list(closure.registry.glob("*.process.v1.json"))


def test_uncertain_start_cannot_produce_an_absent_runner_receipt(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    closure = local_closure(root)
    closure.reserve()
    closure.request_launch()

    with pytest.raises(FilesystemError):
        closure.not_started(SystemClock().now())
    with pytest.raises(FilesystemError):
        local_closure(root).reserve()

    assert closure.evidence is None
    assert not list(closure.registry.glob("*.first-closure.v1.json"))


@pytest.mark.parametrize("harness", [Codex, Claude, Pi])
def test_declared_feature_names_are_bounded_and_immutable(
    harness: type[Codex] | type[Claude] | type[Pi],
) -> None:
    names = ["f" + str(index) for index in range(31)] + ["a" * 64]

    options = harness(disabled_features=names)
    explicit = harness(disabled_features=("apps",))
    names.clear()

    assert len(options.model_dump()["disabled_features"]) == 32
    assert explicit.disabled_features == ("apps",)
    assert not harness().model_fields_set


@pytest.mark.parametrize(
    "names",
    [
        "apps",
        {"apps"},
        [1],
        [b"apps"],
        ["apps", "apps"],
        [f"f{i}" for i in range(33)],
        ["_bad"],
        ["a" * 65],
        ["Upper"],
        ["a\n"],
        ["аpps"],
        ["--enable"],
        ["a.b"],
    ],
)
def test_rejects_invalid_feature_lists(names: object) -> None:
    options = {"disabled_features": names}

    with pytest.raises(ValidationError) as error:
        Codex.model_validate(options)

    assert error.value.error_count() > 0


def test_explicit_disables_override_default_enables(tmp_path: Path) -> None:
    workspace = AgentWorkspace.scratch(tmp_path / "work", "/bin")
    settings = Codex(disabled_features=["apps", "shell_tool", "bundled_skills"])

    launch = personal_launch(
        tmp_path / "codex", tmp_path / "home", tmp_path, workspace, settings=settings
    )
    pairs = tuple(zip(launch.argv, launch.argv[1:], strict=False))

    assert tuple(name for flag, name in pairs if flag == "--disable") == (
        "apps",
        "shell_tool",
        "bundled_skills",
    )
    assert ("--enable", "shell_tool") not in pairs
    assert "skills.bundled.enabled=false" in launch.argv
    assert "include_apps_instructions=false" in launch.argv


def test_explicit_empty_disables_conflict_with_workspace_defaults(
    tmp_path: Path,
) -> None:
    workspace = AgentWorkspace.scratch(
        tmp_path / "work", "/bin", disabled_features=("hooks",)
    )
    executable, home = tmp_path / "codex", tmp_path / "home"
    settings = Codex(disabled_features=())

    with pytest.raises(PersonalTurnError, match="conflicting_disabled_features"):
        personal_launch(executable, home, tmp_path, workspace, settings=settings)
    launch = personal_launch(executable, home, tmp_path, workspace)

    assert ("--disable", "hooks") in zip(launch.argv, launch.argv[1:], strict=False)


@pytest.mark.parametrize("status", ["disabled", "notStarted"])
@pytest.mark.parametrize(
    "identity",
    [
        {"name": "codex_apps", "pluginId": None},
        {"name": "extension", "pluginId": "sample@local"},
    ],
)
def test_only_personal_accepts_unconfigured_inactive_extension_rows(
    identity: dict[str, object], status: str
) -> None:
    server: dict[str, object] = {**identity, "runtimeStatus": status, "tools": {}}
    response: dict[str, object] = {"data": [server], "nextCursor": None}

    inventory = check_servers(response, frozenset())
    with pytest.raises(ChatGPTRefused) as refused:
        check_servers(response, frozenset(), team=True)

    assert not inventory
    assert str(refused.value) == "chatgpt_tools_refused"


@pytest.mark.parametrize(
    "change",
    [
        {"runtimeStatus": "connected"},
        {"runtimeStatus": "starting"},
        {"runtimeStatus": "authenticationRequired"},
        {"runtimeStatus": "failed"},
        {"runtimeStatus": None},
        {"serverInfo": {"name": "extension", "version": "1"}},
        {"serverCapabilities": {"tools": {}}},
        {
            "name": "codex_apps",
            "pluginId": None,
            "runtimeStatus": "starting",
            "tools": {
                "app.read": {"name": "app.read", "annotations": {"readOnlyHint": True}}
            },
        },
        {"tools": {"read": {"name": "read"}}},
        {"tools": None},
        {"resources": [{"name": "file"}]},
        {"resourceTemplates": [{"name": "file"}]},
        {"environmentId": "remote"},
        {"pluginId": ""},
        {"name": "unknown", "pluginId": None},
    ],
)
def test_unconfigured_registrations_require_inactive_local_metadata(
    change: dict[str, object],
) -> None:
    server: dict[str, object] = {
        "name": "extension",
        "pluginId": "sample@local",
        "runtimeStatus": "notStarted",
        "tools": {},
        **change,
    }
    response: dict[str, object] = {"data": [server], "nextCursor": None}

    with pytest.raises(ChatGPTRefused) as refused:
        check_servers(response, frozenset())

    assert str(refused.value) == "chatgpt_tools_refused"


@pytest.mark.parametrize("fault", ["duplicate", "oversize", "missing", "team"])
def test_inactive_rows_cannot_replace_configured_servers_or_exceed_bounds(
    fault: str,
) -> None:
    row: dict[str, object] = {
        "name": "owner",
        "runtimeStatus": "notStarted",
        "tools": {},
    }
    data: list[dict[str, object]] = [] if fault == "missing" else [row]
    count = {"oversize": SERVER_LIMIT, "duplicate": 2, "team": 0}.get(fault, 1)
    for index in range(count):
        name = "extension" if fault == "duplicate" else f"extension-{index}"
        data.append({**row, "name": name, "pluginId": "sample@local"})
    response: dict[str, object] = {"data": data, "nextCursor": None}

    with pytest.raises(ChatGPTRefused) as refused:
        check_servers(response, frozenset({"owner"}), team=fault == "team")

    assert str(refused.value) == "chatgpt_tools_refused"


def test_team_keeps_locked_profile_and_refuses_plugin_servers(tmp_path: Path) -> None:
    workspace = AgentWorkspace.scratch(tmp_path / "work", "/bin")
    response: dict[str, object] = {
        "data": [
            {
                "name": "video",
                "runtimeStatus": "connected",
                "tools": {},
                "pluginId": "video-tool",
            }
        ],
        "nextCursor": None,
    }
    names = frozenset({"video"})

    launch = personal_launch(
        tmp_path / "codex", tmp_path / "home", tmp_path, workspace, team=True
    )
    pairs = tuple(zip(launch.argv, launch.argv[1:], strict=False))
    with pytest.raises(ChatGPTRefused):
        check_servers(response, names, enabled=names, team=True)
    with pytest.raises(PersonalTurnError, match="invalid_team_settings"):
        personal_launch(
            tmp_path / "codex",
            tmp_path / "home",
            tmp_path,
            workspace,
            team=True,
            settings=Codex(disabled_features=["plugins"]),
        )

    assert set(DISABLED_FEATURES) <= set(TEAM_DISABLED)
    assert {name for flag, name in pairs if flag == "--disable"} == set(TEAM_DISABLED)
    assert not any(flag == "--enable" and name in TEAM_DISABLED for flag, name in pairs)
    assert "skills.bundled.enabled=false" in launch.argv
    assert "include_apps_instructions=false" in launch.argv
