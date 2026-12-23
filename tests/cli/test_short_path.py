import asyncio
import hashlib
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from types import FrameType

import pytest

from kora.__main__ import main, personal_access
from kora.api.errors import (
    DependencyRetryContext,
    definitive_error,
    dependency_unavailable,
)
from kora.cli.app import CLI_COMPONENT
from kora.cli.graphs import DEPLOY_FINISHED, report
from kora.cli.wait import state_option
from kora.client.personal import (
    PersonalRuntime,
    personal_security,
    read_personal_profile,
    state_root,
    verify_service,
)
from kora.conformance.capture import captured
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.run_result import RunResult
from kora.observability import Level, LoggingSettings
from kora.observability.settings import MAX_STRING_BYTES
from kora.protocols.time import SystemClock
from tests.api.support import storage_dir
from tests.api.test_personal_authoring import ISSUE, SOURCE
from tests.cli.process import collect_cli, kora
from tests.client.support import (
    BOUND,
    CREDENTIAL,
    Reader,
    Writer,
    peer,
    read_request,
    reply,
)
from tests.support.observability import ProcessResult

__all__ = ["storage_dir"]


def test_state_option_quotes_the_complete_path_at_the_display_limit() -> None:
    prefix = "/private state/"
    directory = Path(prefix + "x" * (MAX_STRING_BYTES - len(prefix)))

    option = state_option(directory)

    assert shlex.split(option) == ["--state-dir", str(directory)]


@pytest.mark.parametrize(
    "suffix",
    ["\nother", "\u202eother", "é" * (MAX_STRING_BYTES // 2)],
    ids=["newline", "bidi", "byte-limit"],
)
def test_changed_state_path_requires_the_original_directory(suffix: str) -> None:
    directory = Path("/private-state/" + suffix)
    option = state_option(directory)
    shell = "/bin/zsh" if sys.platform == "darwin" else "/bin/sh"
    command = [shell, "-f", "-c", r"printf '%s\0'" + option]
    env = {"KORA_STATE_DIR": "/wrong-profile"}

    unset = subprocess.run(command, env=env, capture_output=True, timeout=10)
    supplied = subprocess.run(
        command,
        env={**env, "ORIGINAL_STATE_DIR": str(directory)},
        check=True,
        capture_output=True,
        timeout=10,
    )

    assert "private-state" not in option
    assert unset.returncode != 0
    assert unset.stdout == b""
    assert b"original state directory" in unset.stderr
    assert supplied.stderr == b""
    assert supplied.stdout == b"--state-dir\0" + str(directory).encode() + b"\0"


async def start_personal(
    home: Path, interrupt: signal.Signals | None = None, *, mode: str = "up"
) -> ProcessResult:
    args = [mode] if interrupt is None else ["bootstrap", str(int(interrupt))]
    return await collect_cli(
        asyncio.create_task(
            asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "tests.cli.personal_peer",
                *args,
                env={"HOME": str(home), "PATH": os.environ["PATH"]},
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        ),
        60,
    )


@pytest.mark.asyncio
async def test_personal_run_corrects_and_replays_one_pinned_start(
    storage_dir: Path,
    tmp_path: Path,
) -> None:
    directory = storage_dir / ".local/share/kora/personal"
    graph = tmp_path / "graph.py"
    graph.write_text(SOURCE, encoding="utf-8")
    home = {"HOME": str(storage_dir)}
    profile = {"KORA_STATE_DIR": str(directory)}
    args = ["run", str(graph), "--json", "--idempotency-key", "issue-42"]
    param = ["--param", "issue=" + json.dumps(ISSUE)]
    credentials = directory / "credentials"
    database = directory / ".kora-data/kora.db"
    runtime = directory / "runtime.json"

    first = await start_personal(storage_dir)
    try:
        metadata = runtime.read_bytes()
        with personal_security(personal_access()), state_root(directory) as root:
            verify_service(root, PersonalRuntime.model_validate_json(metadata))
        changed = json.loads(metadata)
        changed["identity"]["start_time"] += 1
        runtime.write_text(json.dumps(changed))
        try:
            refused = await kora(["down"], profile)
        finally:
            runtime.write_bytes(metadata)
        mismatch = await kora(["up", "--pi", "--json"], home)
        conflict = await kora(
            ["up", "--codex", "/private/unused", "--pi", "--json"], home
        )
        reused = await kora(["up", "--json"], home)
        session = await kora(["session"], profile)
        mode = stat.S_IMODE(runtime.stat().st_mode)
        secrets = credentials.read_bytes()
        deployed = await kora(
            ["deploy", str(graph), "--state-dir", str(directory), "--json"], {}
        )
        missing = await kora(args, home)
        corrected = await kora([*args, *param], home)
        saved = RunResult.model_validate_json(corrected.stdout)
        replayed = await kora([*args, *param], profile)
        human = await kora(
            [
                "trigger",
                "route_issue",
                "--state-dir",
                str(directory),
                *args[3:],
                "--graph-version",
                saved.graph_version_id,
                *param,
            ],
            {},
        )
        guidance = await kora(["run", str(graph)], home)
        schema = await kora(
            [
                "launchable-graphs",
                "route_issue",
                "--namespace",
                "default",
                "--state-dir",
                str(directory),
            ],
            {},
        )
        result = await kora(["result", saved.run_id, "--wait", "--json"], profile)
        direct = await kora(["result", saved.run_id, "--json"], profile)
        pinned = await kora(
            [
                "trigger",
                "route_issue",
                "--wait",
                "--graph-version",
                saved.graph_version_id,
                *args[2:],
                *param,
            ],
            profile,
        )
        events = await kora(
            ["events", saved.run_id, "--state-dir", str(directory), "--json"], {}
        )
    finally:
        stopped = await kora(["down", "--json"], home)
    idle = await kora(["down", "--json"], profile)
    log = (directory / "service.log").read_bytes()

    assert refused.code == 78
    assert b"Cannot verify" in refused.stderr
    assert mismatch.code == 78
    assert mismatch.stdout == b""
    assert b"Requested Pi" in mismatch.stderr
    assert b"Codex is already running" in mismatch.stderr
    assert conflict.code == 78
    assert b"Select only one" in conflict.stderr
    assert first.code == reused.code == deployed.code == session.code == 0
    assert b"does not report start permission" in session.stdout
    assert json.loads(first.stdout)["started"] is True
    assert json.loads(reused.stdout) == {**json.loads(first.stdout), "started": False}
    assert json.loads(first.stdout)["namespace"] == "default"
    assert missing.code == 1
    error = json.loads(missing.stdout)["error"]
    assert error["code"] == "API003"
    assert error["details"]["field_path"] == "params.issue"
    assert corrected.code == replayed.code == events.code == result.code == 0
    assert direct.code == pinned.code == human.code == schema.code == 0
    selection = f"--namespace default --state-dir {shlex.quote(str(directory))}"
    for command in ("events", "result"):
        assert f"kora {command} {saved.run_id} {selection}".encode() in human.stdout
    assert guidance.code == 1
    assert f"kora launchable-graphs route_issue {selection}".encode() in guidance.stderr
    assert corrected.stdout == replayed.stdout == result.stdout
    assert direct.stdout == pinned.stdout == corrected.stdout
    assert saved.graph_version_id == json.loads(deployed.stdout)["graph_version_id"]
    assert saved.output == {"owner": "docs"}
    assert any(
        item["kind"] == "run.succeeded" for item in json.loads(events.stdout)["items"]
    )
    assert stopped.code == idle.code == 0
    assert json.loads(stopped.stdout) == {"state_dir": str(directory), "stopped": True}
    assert json.loads(idle.stdout) == {"state_dir": str(directory), "stopped": False}
    assert not runtime.exists()
    assert database.is_file()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(database.parent.stat().st_mode) == 0o700
    assert mode == stat.S_IMODE(credentials.stat().st_mode) == 0o600
    assert secrets == credentials.read_bytes()
    assert len(secrets.splitlines()) == 2
    for line in secrets.splitlines():
        assert line.partition(b"=")[2] not in log + refused.stderr
    for response in (
        first,
        reused,
        session,
        missing,
        corrected,
        pinned,
        direct,
        replayed,
        deployed,
        result,
        stopped,
        idle,
    ):
        assert response.stderr == b""
        for line in secrets.splitlines():
            assert line.partition(b"=")[2] not in response.stdout


@pytest.mark.asyncio
async def test_up_identifies_the_active_pi_service_before_codex_discovery(
    storage_dir: Path,
) -> None:
    home = {"HOME": str(storage_dir), "PATH": str(storage_dir)}

    first = await start_personal(storage_dir, mode="pi")
    try:
        refused = await kora(["up", "--port", "0"], home)
        reused = await kora(["up", "--pi", "--json"], home)
    finally:
        stopped = await kora(["down"], home)

    assert first.code == reused.code == stopped.code == 0
    assert json.loads(reused.stdout) == {**json.loads(first.stdout), "started": False}
    assert refused.code == 78
    assert refused.stdout == b""
    assert b"Requested Codex" in refused.stderr
    assert b"Pi is already running" in refused.stderr
    assert b"kora down" in refused.stderr
    assert b"--state-dir" in refused.stderr
    assert str(storage_dir).encode() not in refused.stderr


RUN = "run_" + "1" * 26
VERSION = "gv_" + "2" * 26
ACCEPTED = json.dumps(
    {
        "outcome": "accepted",
        "status": "pending",
        "run_id": RUN,
        "graph_version_id": VERSION,
    }
).encode()
TRIGGER = ["trigger", "report", "--namespace", "team", "--wait"]


def event_page(kind: str) -> bytes:
    at = "2026-12-18T09:00:00.000000Z"
    event = {
        "at": at,
        "actor": {"kind": "system", "component": "scheduler"},
        "run_id": RUN,
        "node_instance_id": None,
        "attempt_id": None,
        "id": "event_" + "3" * 26,
        "kind": kind,
    }
    return json.dumps(
        {
            "graph": "report",
            "graph_version_id": VERSION,
            "graph_version_number": 1,
            "items": [event],
            "next_cursor": None,
            "observed_at": at,
        }
    ).encode()


def terminal_page(kind: str, reason: str, path: str) -> bytes:
    page = json.loads(event_page(kind))
    terminal = page["items"][0]
    terminal["reason"] = reason
    page["items"].append(
        {
            **terminal,
            "id": "event_" + "2" * 26,
            "kind": kind.replace("run.", "node."),
            "node_path": path,
        }
    )
    return json.dumps(page).encode()


@pytest.mark.asyncio
async def test_wait_stops_on_failure_cancellation_or_skip() -> None:
    requests: list[bytes] = []
    skip = b'{"outcome":"skipped","run_id":null,"reason":"overlap"}'
    conflict = definitive_error(ApiErrorCode.CONFLICT, request_id="req_saved")
    record = conflict.model_dump(mode="json")

    async def handle(reader: Reader, writer: Writer) -> None:
        path = (await read_request(reader)).split()[1].rsplit(b"/", 1)[1]
        requests.append(path)
        if path == b"runs":
            reply(writer, skip if kind == "skip" else ACCEPTED)
        elif path == b"events":
            reason = "cancelled" if kind == "run.cancelled" else "unknown_message_id"
            reply(writer, terminal_page(kind, reason, "rank"))
        else:
            reply(writer, error, b"HTTP/1.1 409 Conflict")

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
        for kind in ("run.failed", "run.cancelled"):
            record["error"]["details"] = {
                "reason": kind.replace(".", "_"),
                "next_action": "check_runs_or_events",
            }
            error = json.dumps(record).encode()
            requests.clear()

            human = await kora(TRIGGER, env)
            machine = await kora(
                ["result", RUN, "--namespace", "team", "--wait", "--json"], env
            )

            assert requests == [b"runs", b"events", b"result", b"events", b"result"]
            assert human.code == machine.code == 1
            assert human.stdout == machine.stderr == b""
            assert f"kora events {RUN} --namespace team".encode() in human.stderr
            assert machine.stdout == error + b"\n"
            assert b"node_path: rank" in human.stderr
            expected = (
                b"cancelled" if kind == "run.cancelled" else b"unknown_message_id"
            )
            assert b"failure_reason: " + expected in human.stderr
        kind = "skip"
        requests.clear()

        skipped = await kora([*TRIGGER, "--json"], env)

    assert requests == [b"runs"]
    assert skipped.code == 0
    assert json.loads(skipped.stdout) == json.loads(skip)


async def interrupt_pending_cli(
    args: list[str], env: dict[str, str], pending: asyncio.Event
) -> ProcessResult:
    launched = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "kora",
            *args,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    )
    child = await launched
    try:
        await asyncio.wait_for(pending.wait(), 15)
        child.send_signal(signal.SIGINT)
        return await collect_cli(launched, 15)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


@pytest.mark.asyncio
async def test_wait_preserves_run_on_deadline_and_keyboard_interrupt() -> None:
    polling = asyncio.Event()
    args = [*TRIGGER, "--timeout", "1"]

    async def handle(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        if request.startswith(b"POST "):
            reply(writer, ACCEPTED)
        else:
            assert b"/events " in request
            polling.set()
            reply(writer, event_page("run.started"))

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
        human, machine = await asyncio.gather(
            kora(args, env), kora([*args, "--json"], env)
        )
        polling.clear()
        interrupted = await interrupt_pending_cli(TRIGGER, env, polling)

    assert human.code == machine.code == 1
    assert human.stdout == machine.stderr == interrupted.stdout == b""
    assert interrupted.code == 130
    assert RUN.encode() in interrupted.stderr
    assert b"Traceback" not in interrupted.stderr
    assert f"kora events {RUN} --namespace team".encode() in human.stderr
    assert f"kora result {RUN} --namespace team".encode() in human.stderr
    error = json.loads(machine.stdout)["error"]
    assert error["code"] == "CLT002"
    assert error["details"] == {
        "reason": "wait_timeout",
        "run_id": RUN,
        "namespace": "team",
    }


@pytest.mark.asyncio
async def test_wait_preserves_observed_failure_when_result_stalls() -> None:
    args = ["result", RUN, "--namespace", "team", "--wait", "--timeout", "1"]
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        path = (await read_request(reader)).split()[1].rsplit(b"/", 1)[1]
        requests.append(path)
        if path == b"events":
            reply(writer, terminal_page("run.failed", "cel_bound_exceeded", "decide"))
        else:
            assert await asyncio.wait_for(reader.read(), 10) == b""

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}

        human, machine = await asyncio.gather(
            kora(args, env), kora([*args, "--json"], env)
        )

    assert sorted(requests) == [b"events", b"events", b"result", b"result"]
    assert human.code == machine.code == 1
    assert human.stdout == machine.stderr == b""
    assert human.stderr.count(b"failure_reason: cel_bound_exceeded") == 1
    assert human.stderr.count(b"node_path: decide") == 1
    assert human.stderr.count(b"256 values") == 1
    assert b"Timed out" in human.stderr
    assert json.loads(machine.stdout)["error"]["code"] == "CLT002"


def test_invalid_values_refused_before_transport(
    capsys: pytest.CaptureFixture[str],
) -> None:
    schedule = [
        "schedule",
        "set",
        "report",
        "--graph-version",
        VERSION,
        "--timezone",
        "UTC",
    ]
    commands = [
        [*schedule, "--day", "mon", "--time", "25:00"],
        [*schedule, "--day", "private", "--time", "00:00"],
        ["run", "graph.py", "--timeout", "601"],
        ["trigger", "report", "--timeout", "120"],
        ["result", RUN, "--timeout", "1"],
        *[
            [*TRIGGER, "--timeout", value]
            for value in ("0", "-1", "nan", "inf", "private")
        ],
        *[
            ["result", RUN, "--wait", "--timeout", value]
            for value in ("0.9", "600.1", "-inf")
        ],
    ]
    results: list[tuple[int, str, str]] = []

    for command in commands:
        code = main([*command, "--json"], {})
        out, err = capsys.readouterr()
        results.append((code, out, err))

    for index, (code, out, err) in enumerate(results):
        assert (code, err) == (2, "")
        error = json.loads(out)["error"]
        assert error["code"] == "API003"
        assert "private" not in out
        assert "25:00" not in out
        if index < 2:
            assert error["details"]["field_path"] == ("time", "day")[index]
        else:
            assert "--timeout" in error["message"]


def test_private_state_and_explicit_credentials_fail_closed(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    private = tmp_path / "state"
    private.mkdir(mode=0o700)
    unsafe = tmp_path / "unsafe"
    unsafe.mkdir(mode=0o700)
    unsafe.chmod(0o755)
    symlink = tmp_path / "link"
    symlink.symlink_to(private)
    data = private / ".kora-data"
    data.mkdir(mode=0o700)
    credentials = private / "credentials"
    secret = CREDENTIAL
    payload = f"KORA_TOKEN={secret}\nKORA_MCP_TOKEN=other\n"
    credentials.write_text(payload)
    credentials.chmod(0o600)
    alias = tmp_path / "alias"
    alias.hardlink_to(credentials)
    runtime = private / "runtime.json"
    runtime.symlink_to(credentials)
    env = {"KORA_STATE_DIR": str(private)}
    cases: list[tuple[list[str], dict[str, str], str]] = [
        (["up"], {}, "HOME"),
        (["down"], {}, "HOME"),
        (["up", "--state-dir", str(unsafe)], {}, "0700"),
        (["up", "--state-dir", str(symlink)], {}, "0700"),
        (["down"], env, "0600"),
        (["up", "--state-dir", str(symlink / "nested")], {}, "0700"),
        (["run", "graph.py"], env, "kora up"),
        (["run", "graph.py"], {**env, "KORA_URL": "http://127.0.0.1:1"}, "KORA_TOKEN"),
        (["deploy", "graph.py"], {**env, "KORA_TOKEN": secret}, "KORA_URL"),
        (["trigger", "feedback"], {"HOME": str(tmp_path)}, "KORA_URL"),
    ]
    results: list[tuple[int, str, str, str]] = []

    for args, variables, hint in cases:
        code = main(args, variables)
        out, err = capfd.readouterr()
        results.append((code, out, err, hint))
    runtime.unlink()
    hardlinked = main(["up", "--codex", os.path.realpath(sys.executable)], env)
    hardlink_error = capfd.readouterr()
    alias.unlink()
    credentials.chmod(0o644)
    exposed = main(["up", "--codex", os.path.realpath(sys.executable)], env)
    exposed_error = capfd.readouterr()
    unavailable = main(["up", "--codex", str(tmp_path / secret)], env)
    unavailable_error = capfd.readouterr()

    for code, out, err, hint in results:
        assert (code, out) == (78, "")
        assert hint in err
        assert secret not in err
    assert hardlinked == exposed == unavailable == 78
    assert "0600" in hardlink_error.err
    assert "0600" in exposed_error.err
    assert "Codex" in unavailable_error.err
    for failure in (hardlink_error, exposed_error, unavailable_error):
        assert failure.out == ""
        assert secret not in failure.err
    assert credentials.read_text() == payload


def test_static_deployment_refuses_author_execution_and_unsafe_documents(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = {"KORA_URL": "http://127.0.0.1:1", "KORA_TOKEN": CREDENTIAL}
    marker = tmp_path / "executed"
    source = tmp_path / "graph.py"
    source.write_text(f"open({str(marker)!r}, 'w').close()")
    invalid = tmp_path / "private.json"
    invalid.write_text('{"private":"content"}')
    large = tmp_path / "large.json"
    large.write_bytes(b"x" * (4 * 1024 * 1024 + 1))
    documents = [
        (invalid, "not_a_graph"),
        (large, "too_large"),
        (tmp_path / "missing", "unreadable"),
    ]
    results: list[tuple[int, str, str, str]] = []

    compiled = main(["compile", str(source), "--format", "json"], env)
    diagnostics = capsys.readouterr()
    deployed = main(["deploy", str(source), "--json"], env)
    rejected = capsys.readouterr()
    for path, problem in documents:
        code = main(["deploy", str(path), "--json"], env)
        out, err = capsys.readouterr()
        results.append((code, out, err, problem))

    assert not marker.exists()
    assert compiled == deployed == 1
    assert diagnostics.out == rejected.err == ""
    assert rejected.out == diagnostics.err
    assert "DSL" in rejected.out
    for code, out, err, problem in results:
        assert (code, err) == (2, "")
        assert json.loads(out)["error"]["details"] == {"problem": problem}
        assert "private" not in out


@pytest.mark.asyncio
async def test_failed_start_releases_private_state(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    home = tmp_path / "ignored"
    credentials = home / ".local/share/kora/personal/credentials"
    args = [
        "up",
        "--state-dir",
        str(directory),
        "--codex",
        os.path.realpath(sys.executable),
    ]

    failure = await kora(args, {})
    ignored = await start_personal(home, mode="fail-ignored")
    left_credentials = credentials.exists()
    retry = await start_personal(home, mode="retry-ignored")
    stopped = await kora(["down", "--json"], {"HOME": str(home)})

    assert failure.code == 78
    assert b"startup failed" in failure.stderr
    assert failure.stdout == b""
    assert not (directory / "runtime.json").exists()
    assert not (directory / "credentials").exists()
    assert stat.S_IMODE((directory / "service.log").stat().st_mode) == 0o600
    assert ignored.code == 78
    assert b"startup failed" in ignored.stderr
    assert ignored.stdout == b""
    assert not left_credentials
    assert retry.code == stopped.code == 0
    assert json.loads(retry.stdout)["started"] is True
    assert json.loads(stopped.stdout)["stopped"] is True
    assert len(credentials.read_bytes().splitlines()) == 2


@pytest.mark.asyncio
async def test_personal_start_rejects_swapped_directories_before_bootstrap(
    tmp_path: Path,
) -> None:
    modes = (
        "swap-root",
        "swap-data",
        "swap-before-lock",
        "swap-at-lock",
        "swap-before-sqlite",
    )
    cases = [(tmp_path / mode, mode) for mode in modes]
    retry_home = tmp_path / "swap-after-schema"
    directory = retry_home / ".local/share/kora/personal"
    data = directory / ".kora-data"
    original_data = directory / "original"
    credentials = directory / "credentials"
    profile = {"KORA_STATE_DIR": str(directory)}

    results = [await start_personal(home, mode=mode) for home, mode in cases]
    refused = await start_personal(retry_home, mode="swap-after-schema")
    log = (directory / "service.log").read_bytes()
    issued = credentials.exists()
    published = (directory / "runtime.json").exists()
    closed = {entry.name for entry in original_data.iterdir()}
    data.rmdir()
    original_data.rename(data)
    restarted = await start_personal(retry_home)
    try:
        session = await kora(["session", "--json"], profile)
    finally:
        stopped = await kora(["down", "--json"], profile)

    assert refused.code == 78
    assert refused.stdout == b""
    assert b"startup failed" in refused.stderr
    assert b"refused after schema read" in log
    assert not issued
    assert not published
    assert closed == {"artifacts", "workspaces", "kora.db"}
    assert restarted.code == session.code == stopped.code == 0
    assert json.loads(restarted.stdout)["started"] is True
    assert json.loads(session.stdout)["items"][0]["name"] == "default"
    assert json.loads(stopped.stdout)["stopped"] is True
    assert len(credentials.read_bytes().splitlines()) == 2
    for (home, mode), result in zip(cases, results, strict=True):
        root = home / ".local/share/kora/personal"
        moved = root.with_name("original") if mode == "swap-root" else root / "original"
        original = moved if mode == "swap-root" else root
        assert moved.is_dir()
        assert (original / "service.log").exists()
        assert result.code == 78
        assert b"startup failed" in result.stderr
        assert result.stdout == b""
        assert not list((root / ".kora-data").iterdir())
        if mode == "swap-at-lock":
            assert not list(moved.iterdir())
        if mode == "swap-before-sqlite":
            assert not (moved / "kora.db").exists()
        for directory in (root, original):
            assert not (directory / "credentials").exists()
            assert not (directory / "runtime.json").exists()


@pytest.mark.asyncio
async def test_personal_start_closes_descriptors_inherited_during_spawn(
    tmp_path: Path,
) -> None:
    mode = "late-fd"

    result = await start_personal(tmp_path, mode=mode)

    assert result.code == 0
    assert result.stderr == b""
    assert result.stdout == b"False\n"


@pytest.mark.asyncio
async def test_run_pins_deployed_documents_and_honors_explicit_credentials(
    tmp_path: Path,
) -> None:
    graph = {"namespace": "team", "id": "report", "params": {"type": "object"}}
    document = json.dumps({"graph": graph}, separators=(",", ":")).encode()
    compiled = tmp_path / "graph.json"
    compiled.write_bytes(document)
    yaml = tmp_path / "graph.yaml"
    yaml.write_text("graph: {namespace: team, id: report, params: {type: object}}\n")
    deployed = json.dumps(
        {
            "graph_version_id": VERSION,
            "number": 1,
            "ir_digest": hashlib.sha256(document).hexdigest(),
            "execution_contract_digest": "e" * 64,
            "deployment_digest": "d" * 64,
            "reused": True,
            "warnings": [],
        }
    ).encode()
    skipped = b'{"outcome":"skipped","run_id":null,"reason":"overlap"}'
    requests: list[bytes] = []
    options = [
        "--param",
        "count=2",
        "--idempotency-key",
        "start-1",
        "--allow-unenforced-secrets",
        "--json",
    ]

    async def handle(reader: Reader, writer: Writer) -> None:
        raw = await read_request(reader)
        requests.append(raw)
        reply(writer, deployed if b"/versions " in raw else skipped)

    async with peer(handle) as api:
        env = {
            "KORA_URL": api.url,
            "KORA_TOKEN": CREDENTIAL,
            "KORA_STATE_DIR": str(tmp_path / "absent"),
        }

        mismatch = await kora(
            ["run", str(compiled), "--namespace", "other", *options], env
        )
        results = [
            await kora(["run", str(path), *options], env) for path in (compiled, yaml)
        ]

    assert mismatch.code == 2
    assert json.loads(mismatch.stdout)["error"]["code"] == "API003"
    assert len(requests) == 4
    for index, result in enumerate(results):
        assert result.code == 0
        assert json.loads(result.stdout) == json.loads(skipped)
        deploy, trigger = requests[2 * index : 2 * index + 2]
        assert deploy.startswith(
            b"POST /api/v1/namespaces/team/graphs/report/versions "
        )
        assert trigger.startswith(b"POST /api/v1/namespaces/team/graphs/report/runs ")
        assert b"idempotency-key: start-1\r\n" in trigger.lower()
        assert json.loads(trigger.partition(b"\r\n\r\n")[2]) == {
            "params": {"count": 2},
            "graph_version": VERSION,
            "allow_unenforced_secrets": True,
        }


@asynccontextmanager
async def inspected_service(
    directory: Path, *, pressure: bool = False
) -> AsyncGenerator[PersonalRuntime, None]:
    directory.mkdir(mode=0o700)
    (directory / ".kora-data").mkdir(mode=0o700)
    credentials = directory / "credentials"
    credentials.write_text(f"KORA_TOKEN={CREDENTIAL}\nKORA_MCP_TOKEN=other\n")
    credentials.chmod(0o600)
    log = directory / "service.log"
    log.touch(mode=0o600)
    with log.open("r+b") as output:
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.cli.personal_peer",
            "pressure" if pressure else "inspect",
            str(directory),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=output,
            start_new_session=True,
        )
        try:
            assert child.stdout is not None
            ready = await asyncio.wait_for(child.stdout.readline(), 15)
            yield PersonalRuntime.model_validate_json(ready)
        finally:
            assert child.stdin is not None
            child.stdin.close()
            await asyncio.wait_for(child.wait(), 10)
            assert child.returncode == 0


@pytest.mark.asyncio
async def test_personal_access_refuses_mixed_and_stale_records(tmp_path: Path) -> None:
    directory = tmp_path / "first"
    runtime = directory / "runtime.json"
    async with (
        inspected_service(directory) as first,
        inspected_service(tmp_path / "second") as second,
    ):
        current = first.model_dump()
        other = second.model_dump()
        stale = [
            {**current, "identity": {**current["identity"], "start_time": 1}},
            {**current, "identity": {**current["identity"], "boot_id": "stale"}},
            {**current, "url": second.url},
            {**other, "url": first.url},
            other,
        ]
        runtime.touch(mode=0o600)
        with personal_security(personal_access()), state_root(directory) as root:
            for record in stale:
                runtime.write_text(json.dumps(record))
                mixed = PersonalRuntime.model_validate(record)

                with pytest.raises(
                    ValueError, match="Stale personal service|Personal service changed"
                ):
                    read_personal_profile(directory)
                with pytest.raises(
                    ValueError, match="Stale personal service|Personal service changed"
                ):
                    verify_service(root, mixed, stop=True)

                assert runtime.is_file()
            runtime.write_text(first.model_dump_json())

            verified, token = read_personal_profile(directory)

            assert verified == first
            assert token == CREDENTIAL


@pytest.mark.asyncio
async def test_interrupted_up_reaps_the_unpublished_service(tmp_path: Path) -> None:
    async def interrupt(directory: Path, number: signal.Signals) -> ProcessResult:
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "tests.cli.personal_peer",
                "interrupt",
                str(int(number)),
                env={"PATH": os.environ["PATH"], "KORA_STATE_DIR": str(directory)},
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        )
        return await collect_cli(launch, 20)

    existing = tmp_path / "existing"
    existing.mkdir(mode=0o700)
    credentials = existing / "credentials"
    saved = f"KORA_TOKEN={CREDENTIAL}\nKORA_MCP_TOKEN=other\n".encode()
    credentials.touch(mode=0o600)
    credentials.write_bytes(saved)
    cases = [
        (tmp_path / "first", signal.SIGTERM),
        (tmp_path / "second", signal.SIGHUP),
        (existing, signal.SIGTERM),
    ]

    results = [await interrupt(directory, number) for directory, number in cases]

    for (directory, number), interrupted in zip(cases, results, strict=True):
        assert interrupted.code == 128 + number
        assert interrupted.stdout == b"reaped\n"
        assert interrupted.stderr == b""
        assert not (directory / "runtime.json").exists()
        if directory == existing:
            assert credentials.read_bytes() == saved
        else:
            assert not (directory / "credentials").exists()


def test_private_profile_refuses_inherited_access_before_bootstrap(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "shared"
    directory.mkdir(mode=0o700)
    if sys.platform == "darwin":
        subprocess.run(
            [
                "/bin/chmod",
                "+a",
                "everyone allow list,search,file_inherit,directory_inherit",
                str(directory),
            ],
            check=True,
            capture_output=True,
            timeout=5,
        )
    else:
        directory.chmod(0o755)
    args = [
        "up",
        "--state-dir",
        str(directory),
        "--codex",
        os.path.realpath(sys.executable),
    ]

    refused = main(args, {})
    output = capfd.readouterr()

    assert refused == 78
    assert "0700" in output.err
    assert output.out == ""
    assert not list(directory.iterdir())


@pytest.mark.asyncio
async def test_accepted_wait_errors_retain_read_targets_and_direct_results() -> None:
    forbidden = definitive_error(ApiErrorCode.FORBIDDEN, request_id="req_read")
    refusal = forbidden.model_dump_json().encode()
    args = ["result", RUN, "--namespace", "team", "--wait", "--json"]

    async def handle(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        if request.startswith(b"POST "):
            reply(writer, ACCEPTED)
        elif b"/events " in request:
            reply(writer, event_page("run.succeeded") if code == "API005" else b"{}")
        else:
            reply(writer, refusal, b"HTTP/1.1 403 Forbidden")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(1), BOUND) == b""

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}

        for code in ("API005", "CLT003"):
            human = await kora(TRIGGER, env)
            machine = await kora([*TRIGGER, "--json"], env)
            direct = await kora(args, env)

            assert human.code == machine.code == direct.code == 1
            assert human.stdout == machine.stderr == direct.stderr == b""
            assert b"may already" not in human.stderr
            assert b"was accepted" in human.stderr
            error = json.loads(machine.stdout)["error"]
            assert error["code"] == code
            assert error["details"]["run_id"] == RUN
            assert error["details"]["namespace"] == "team"
            for operation in ("events", "result"):
                read = f"kora {operation} {RUN} --namespace team"
                assert read in error["details"]["recovery_hint"]
                assert read.encode() in human.stderr
            if code == "API005":
                assert error["request_id"] == "req_read"
                assert direct.stdout == refusal + b"\n"
            else:
                assert error["details"]["outcome"] == "accepted"
                assert "run_id" not in json.loads(direct.stdout)["error"]["details"]


@pytest.mark.asyncio
async def test_interrupted_first_bootstrap_preserves_the_committed_credentials(
    tmp_path: Path,
) -> None:
    for number in (signal.SIGTERM, signal.SIGHUP, None):
        mode = "swap-after-commit" if number is None else "bootstrap"
        home = tmp_path / (mode if number is None else number.name)
        directory = home / ".local/share/kora/personal"
        data = directory / ".kora-data"
        credentials = directory / "credentials"
        profile = {"KORA_STATE_DIR": str(directory)}

        interrupted = await start_personal(home, number, mode=mode)
        issued = credentials.read_bytes()
        published = (directory / "runtime.json").exists()
        log = (directory / "service.log").read_bytes()
        if number is None:
            data.rmdir()
            (directory / "original").rename(data)
        restarted = await start_personal(home)
        try:
            session = await kora(["session", "--json"], profile)
        finally:
            stopped = await kora(["down", "--json"], profile)

        if number is None:
            assert interrupted.code == 78
            assert interrupted.stdout == b""
            assert b"startup failed" in interrupted.stderr
            assert b"refused after credential flush" in log
        else:
            assert interrupted.code == 128 + number
            assert interrupted.stdout == interrupted.stderr == b""
        assert not published
        assert restarted.code == session.code == stopped.code == 0
        assert json.loads(restarted.stdout)["started"] is True
        assert json.loads(session.stdout)["items"][0]["name"] == "default"
        assert json.loads(stopped.stdout)["stopped"] is True
        assert issued == credentials.read_bytes()
        assert len(issued.splitlines()) == 2
        for line in issued.splitlines():
            if line.partition(b"=")[2] in log + interrupted.stderr:
                raise AssertionError("personal credential present in diagnostics")
        assert stat.S_IMODE(credentials.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_control_resumes_verification_and_stop_after_descriptor_pressure(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "service"
    async with inspected_service(directory, pressure=True) as runtime:
        with personal_security(personal_access()), state_root(directory) as root:
            metadata = directory / "runtime.json"
            metadata.touch(mode=0o600)
            metadata.write_text(runtime.model_dump_json())

            service, token = read_personal_profile(directory)
            verify_service(root, service, stop=True)

            assert service == runtime
            assert token == CREDENTIAL


@pytest.mark.asyncio
async def test_run_checks_release_parameters_before_publish_and_reports_start_refusal(
    storage_dir: Path, tmp_path: Path
) -> None:
    first = tmp_path / "release1.py"
    first.write_text(SOURCE.replace("Route guide", "Route documentation"))
    second = tmp_path / "release2.py"
    second.write_text(SOURCE)
    other = tmp_path / "other.py"
    other.write_text(SOURCE.replace("route_issue", "other_issue"))
    home = storage_dir / "operator's home $USER"
    home.mkdir(mode=0o700)
    directory = home / ".local/share/kora/personal"
    profile = ["--namespace", "default", "--state-dir", str(directory)]
    run = ["run", str(second), *profile, "--idempotency-key", "release-test"]
    inspect = ["launchable-graphs", "route_issue", *profile]
    large = ["--param", "issue=" + json.dumps("private-canary" * 5100)]
    started = await start_personal(home)
    try:
        release = await kora(
            ["deploy", str(first), "--state-dir", str(directory), "--json"], {}
        )
        previous = json.loads(release.stdout)["graph_version_id"]

        missing = await kora([*run, "--json"], {})
        before = await kora([*inspect, "--json"], {})
        failed = await kora([*run, *large], {})
        after = await kora([*inspect, "--json"], {})
        current = json.loads(after.stdout)["graph_version_id"]
        reused = await kora([*run, *large], {})
        machine = await kora([*run, *large, "--json"], {})
        rollback = [
            "set-default",
            "route_issue",
            "--graph-version",
            previous,
            "--expected-graph-version",
            current,
            *profile,
        ]
        restored = await kora([*rollback, "--json"], {})
        stale = await kora(rollback, {})
        details = await kora(inspect, {})
        initial = await kora(["run", str(other), *profile, *large], {})
        listing = await kora(["launchable-graphs", *profile, "--limit", "1"], {})
    finally:
        stopped = await kora(["down", "--state-dir", str(directory)], {})

    assert (
        started.code == stopped.code == release.code == before.code == after.code == 0
    )
    assert missing.code == failed.code == reused.code == machine.code == 1
    assert missing.stderr == machine.stderr == failed.stdout == reused.stdout == b""
    local = json.loads(missing.stdout)["error"]
    assert local["code"] == "API003"
    assert local["details"] == {
        "field_path": "params.issue",
        "rule": "required",
        "expected": "required field",
    }
    assert json.loads(before.stdout)["graph_version_id"] == previous
    assert json.loads(before.stdout)["number"] == 1
    assert json.loads(after.stdout)["number"] == 2
    assert previous != current
    message = failed.stderr.decode()
    assert (
        f"Published graph version {current} (number 2) and made it the default"
        in message
    )
    assert shlex.join(["kora", *inspect]) in message
    assert shlex.join(["kora", *rollback]) in message.replace("gv_PREVIOUS", previous)
    assert f"Reused graph version {current} (number 2)".encode() in reused.stderr
    assert b"default unchanged" in reused.stderr
    assert b"set-default" not in reused.stderr
    assert ApiErrorEnvelope.model_validate_json(machine.stdout).error.code == "API003"
    assert "byte_limit" in machine.stdout.decode()
    assert b"private-canary" not in failed.stderr + reused.stderr + machine.stdout
    assert restored.code == 0
    assert json.loads(restored.stdout)["graph_version_id"] == previous
    assert stale.code == initial.code == 1
    assert b"API002" in stale.stderr
    assert shlex.join(["kora", *inspect]) in stale.stderr.decode()
    assert b"API003" in initial.stderr
    assert b"byte_limit" in initial.stderr
    assert b"first publication" in initial.stderr
    assert b"set-default" not in initial.stderr
    assert b"gv_PREVIOUS" not in initial.stderr
    assert b"private-canary" not in initial.stderr
    assert shlex.join(["kora", "launchable-graphs", "other_issue", *profile]) in (
        initial.stderr.decode()
    )
    assert listing.code == details.code == 0
    trigger = next(
        line
        for line in details.stdout.decode().splitlines()
        if line.startswith("kora trigger ")
    )
    assert shlex.split(trigger) == [
        "kora",
        "trigger",
        "route_issue",
        *profile,
        "--graph-version",
        previous,
        "--param",
        "issue=<JSON>",
    ]
    assert (
        shlex.join(["kora", "launchable-graphs", *profile, "--limit", "1", "--cursor"])
        in listing.stdout.decode()
    )
    assert (
        shlex.join(["kora", "launchable-graphs", "GRAPH", *profile])
        in listing.stdout.decode()
    )


@pytest.mark.parametrize(
    ("params", "path", "rule"),
    [
        ([], "params.issue", "required"),
        (
            ['issue="ok"', 'private_key="private-value"'],
            "params",
            "additionalProperties",
        ),
        (['issue=["private-value"]'], "params.issue", "type"),
        (['issue=""'], "params.issue", "minLength"),
        (['issue="private-value"'], "params.issue", "enum"),
    ],
)
def test_run_schema_rejection_is_local_and_omits_inputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    params: list[str],
    path: str,
    rule: str,
) -> None:
    graph = tmp_path / "release.py"
    graph.write_text(SOURCE.replace('"minLength": 1', '"minLength": 1, "enum": ["ok"]'))
    env = {"KORA_URL": "http://127.0.0.1:1", "KORA_TOKEN": CREDENTIAL}
    args = ["run", str(graph), *(arg for param in params for arg in ("--param", param))]

    code = main([*args, "--json"], env)
    machine = capsys.readouterr()
    human = main(args, env)
    text = capsys.readouterr()

    assert code == human == 1
    assert machine.err == text.out == ""
    record = json.loads(machine.out)["error"]
    assert record["origin"] == "client"
    assert record["code"] == "API003"
    assert record["details"]["field_path"] == path
    assert record["details"]["rule"] == rule
    assert "API003" in text.err
    assert "No deployment" in text.err
    assert "private" not in text.err + machine.out


def published_report(graph: Path) -> bytes:
    document = b'{"graph":{"namespace":"team","id":"report"}}'
    graph.write_bytes(document)
    return json.dumps(
        {
            "graph_version_id": VERSION,
            "number": 2,
            "ir_digest": hashlib.sha256(document).hexdigest(),
            "execution_contract_digest": "e" * 64,
            "deployment_digest": "d" * 64,
            "reused": False,
            "warnings": [],
        }
    ).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["trigger", "run"])
async def test_json_interrupt_returns_only_a_confirmed_receipt(
    tmp_path: Path, command: str
) -> None:
    graph = tmp_path / "report.json"
    deployment = published_report(graph)
    target = str(graph) if command == "run" else "report"
    args = [command, target, "--json", "--idempotency-key", "private-key"]
    if command == "trigger":
        args.append("--wait")
    blocked = asyncio.Event()
    requests: list[bytes] = []
    accepted = json.loads(ACCEPTED)
    response = json.dumps({**accepted, "extra": "private-value"}).encode()

    async def handle(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        operation = request.split()[1].rsplit(b"/", 1)[1]
        requests.append(operation)
        if operation == b"versions":
            reply(writer, deployment, b"HTTP/1.1 201 Created")
        elif operation == b"runs" and confirmed:
            reply(writer, response, b"HTTP/1.1 201 Created")
        else:
            blocked.set()
            assert await asyncio.wait_for(reader.read(), 10) == b""

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL, "KORA_NAMESPACE": "team"}

        confirmed = False
        uncertain = await interrupt_pending_cli(args, env, blocked)
        blocked.clear()
        confirmed = True
        interrupted = await interrupt_pending_cli(args, env, blocked)

    start = [b"versions", b"runs"] if command == "run" else [b"runs"]
    assert requests == [*start, *start, b"events"]
    assert uncertain.code == interrupted.code == 130
    assert uncertain.stdout == uncertain.stderr == b""
    assert json.loads(interrupted.stdout) == accepted
    assert f"kora result {RUN} --namespace team --wait".encode() in interrupted.stderr
    for marker in (b"private-key", b"private-value", CREDENTIAL.encode(), b"Traceback"):
        assert marker not in interrupted.stdout + interrupted.stderr


@pytest.mark.asyncio
async def test_interrupt_after_publish_discloses_default_and_uncertain_start(
    tmp_path: Path,
) -> None:
    graph = tmp_path / "report.json"
    deployment = published_report(graph)
    pending = asyncio.Event()
    requests: list[bytes] = []
    args = [
        "run",
        str(graph),
        "--namespace",
        "team",
        "--idempotency-key",
        "private-key",
    ]

    async def handle(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        requests.append(request.split()[1].rsplit(b"/", 1)[1])
        if requests[-1] == b"versions":
            reply(writer, deployment, b"HTTP/1.1 201 Created")
        else:
            pending.set()
            assert await asyncio.wait_for(reader.read(), 10) == b""

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}

        result = await interrupt_pending_cli(args, env, pending)

    assert requests == [b"versions", b"runs"]
    assert result.code == 130
    assert result.stdout == b""
    message = result.stderr.decode()
    assert (
        f"Published graph version {VERSION} (number 2) and made it the default"
        in message
    )
    assert "kora launchable-graphs report --namespace team" in message
    assert (
        "kora set-default report --graph-version gv_PREVIOUS "
        f"--expected-graph-version {VERSION} --namespace team" in message
    )
    assert "acceptance is unknown" in message
    assert "--idempotency-key" in message
    assert "private-key" not in message
    assert "Traceback" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["deploy", "run"])
async def test_busy_deployment_retries_only_the_same_version_request(
    tmp_path: Path, command: str
) -> None:
    graph = tmp_path / "report.json"
    deployment = published_report(graph)
    busy = (
        dependency_unavailable(
            DependencyRetryContext.PROVEN_PRE_EFFECT, request_id="req_busy"
        )
        .model_dump_json()
        .encode()
    )
    requests: list[bytes] = []
    bodies: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        raw = await read_request(reader)
        action = raw.split()[1].rsplit(b"/", 1)[1]
        requests.append(action)
        if action == b"versions":
            bodies.append(raw.partition(b"\r\n\r\n")[2])
            if not exhausted and len(requests) == 2:
                reply(writer, deployment, b"HTTP/1.1 201 Created")
                return
        reply(writer, busy, b"HTTP/1.1 503 Service Unavailable")

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
        args = [command, str(graph)]
        exhausted = False

        result = await kora(args, env)
        first = requests.copy()
        requests.clear()
        exhausted = True
        failure = await kora(args, env)
        machine = await kora([*args, "--json"], env)

    if command == "deploy":
        assert first == [b"versions"] * 2
        assert result.code == 0
        assert result.stderr == b""
        assert VERSION.encode() in result.stdout
    else:
        assert first == [b"versions", b"versions", b"runs"]
        assert result.code == 1
        assert result.stdout == b""
        assert b"failed during start" in result.stderr
        assert b"same --idempotency-key" in result.stderr
        assert b"made it the default" in result.stderr
    assert requests == [b"versions"] * 8
    assert len(set(bodies)) == 1
    assert failure.code == machine.code == 1
    assert failure.stdout == machine.stderr == b""
    assert b"failed during deploy" in failure.stderr
    assert b"failed during start" not in failure.stderr
    assert machine.stdout == busy + b"\n"


def test_report_registers_and_restores_signal_wakeup_fd(
    capsys: pytest.CaptureFixture[str],
) -> None:
    observed: list[tuple[int, bool | None]] = []
    previous_handler = signal.getsignal(signal.SIGINT)
    sentinel_reader, sentinel_writer = os.pipe()
    os.set_blocking(sentinel_reader, False)
    os.set_blocking(sentinel_writer, False)
    previous_wakeup = signal.set_wakeup_fd(sentinel_writer, warn_on_full_buffer=False)

    def ignore_interrupt(_number: int, _frame: FrameType | None) -> None:
        return None

    async def probe() -> str:
        active = signal.set_wakeup_fd(-1)
        signal.set_wakeup_fd(active, warn_on_full_buffer=False)
        blocking = None if active < 0 else os.get_blocking(active)
        observed.append((active, blocking))
        if active >= 0 and active != sentinel_writer:
            os.write(active, bytes([signal.SIGINT]))
            await asyncio.sleep(0)
        return "ok"

    try:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        with captured(
            CLI_COMPONENT,
            LoggingSettings(level=Level.ERROR),
            "wakeup-test",
            SystemClock().now,
        ) as capture:
            report(
                capture.diagnostics,
                DEPLOY_FINISHED,
                probe,
                False,
                lambda value: value,
                lambda value: {"status": value},
            )
            after_default = signal.set_wakeup_fd(-1)
            signal.set_wakeup_fd(after_default, warn_on_full_buffer=False)
            closed_after = False
            if observed[0][0] >= 0 and observed[0][0] != sentinel_writer:
                try:
                    os.fstat(observed[0][0])
                except OSError:
                    closed_after = True

            signal.signal(signal.SIGINT, ignore_interrupt)
            report(
                capture.diagnostics,
                DEPLOY_FINISHED,
                probe,
                False,
                lambda value: value,
                lambda value: {"status": value},
            )
            after_custom = signal.set_wakeup_fd(-1)
            signal.set_wakeup_fd(after_custom, warn_on_full_buffer=False)
        try:
            sentinel_bytes = os.read(sentinel_reader, 16)
        except BlockingIOError:
            sentinel_bytes = b""
    finally:
        signal.signal(signal.SIGINT, previous_handler)
        signal.set_wakeup_fd(previous_wakeup)
        os.close(sentinel_writer)
        os.close(sentinel_reader)
    output = capsys.readouterr()

    assert observed[0][0] >= 0
    assert observed[0][0] != sentinel_writer
    assert observed[0][1] is False
    assert closed_after is True
    assert after_default == sentinel_writer
    assert observed[1] == (sentinel_writer, False)
    assert after_custom == sentinel_writer
    assert sentinel_bytes == b""
    assert output.out == "ok\nok\n"
    assert output.err == ""
