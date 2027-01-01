import asyncio
import fcntl
import json
import os
import shlex
import socket
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
import typer

from kora.__main__ import main, personal_access
from kora.cli.personal import ServiceProcess, personal_command, spawn_service
from kora.cli.wait import state_option
from kora.client.personal import personal_security, repository_settings
from kora.db.evaluations_v1 import EVALUATIONS_REVISION
from kora.db.state_rotation_v1 import STATE_ROTATION_REVISION
from kora.observability.catalog import SCHEMA_VERSION
from kora.observability.settings import MAX_STRING_BYTES
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.protocols.time import SystemClock
from kora.standalone._startup import (
    DatabaseUpgradeRequired,
    prepare_database,
    prepare_directory,
    require_current_installation,
)
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision, sqlite_files
from tests.plugins.vcs.test_personal_worktree import checkout


def test_personal_start_distinguishes_project_name_path_and_worktree_root(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path.resolve()
    _, request = checkout(home)
    repo = (home / "demo").rename(home / "Private Workbook")
    entry = {"path": str(repo), "rev": request.rev, "mcp": False}
    projects = json.dumps({"reports": entry})
    state = home / "state"
    env = {
        "HOME": str(home),
        "KORA_STATE_DIR": str(state),
        "KORA_PERSONAL_CODEX": sys.executable,
        "PATH": "/usr/bin:/bin",
    }
    cases: list[tuple[str, dict[str, str], str]] = [
        (str(repo), {}, "project name"),
        (json.dumps({"bad key": entry}), {}, "project name"),
        (
            json.dumps({"reports": entry | {"path": str(home / "Private Missing")}}),
            {},
            "Git checkout",
        ),
        (projects, {"KORA_WORKTREES_DIR": "private-root"}, "KORA_WORKTREES_DIR"),
    ]
    args = ["up", "--port", "0", "--json"]
    valid = env | {"KORA_REPOSITORIES": projects}

    results: list[tuple[int, str, str, str, str]] = []
    for value, options, hint in cases:
        code = main(args, env | {"KORA_REPOSITORIES": value} | options)
        result = capfd.readouterr()
        results.append(
            (code, result.out, result.err, (state / "service.log").read_text(), hint)
        )
    try:
        started = main(args, valid)
        output = capfd.readouterr()
    finally:
        stopped = main(["down"], valid)

    for code, out, err, log, hint in results:
        assert code == 78
        assert err == ""
        error = json.loads(out)["error"]
        assert error["code"] == "API003"
        assert hint in error["message"]
        assert ("KORA_REPOSITORIES" in error["message"]) == (
            hint != "KORA_WORKTREES_DIR"
        )
        assert ("KORA_WORKTREES_DIR" in error["message"]) == (
            hint == "KORA_WORKTREES_DIR"
        )
        for private in (
            str(home),
            "Private Workbook",
            "Private Missing",
            "bad key",
            "private-root",
        ):
            assert private not in out + log
    assert started == stopped == 0
    assert json.loads(output.out)["started"] is True


@pytest.mark.parametrize("harness", ["PI", "CODEX", "CLAUDE"])
def test_up_accepts_symlink_and_refuses_missing_executable(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], harness: str
) -> None:
    directory = tmp_path / "private-state"
    link = tmp_path / "private-link"
    link.symlink_to(sys.executable)
    variable = f"KORA_PERSONAL_{harness}"
    env = {"KORA_STATE_DIR": str(directory), variable: str(link)}
    args = ["up", "--port", "0"]
    if harness != "CODEX":
        args.append(f"--{harness.lower()}")

    try:
        linked = main(args, env)
        symlink = capfd.readouterr()
    finally:
        stopped = main(["down"], env)
        capfd.readouterr()
    link.unlink()
    absent = main([*args, "--json"], env)
    missing = capfd.readouterr()

    assert linked == stopped == 0
    assert absent == 78
    assert symlink.err == missing.err == ""
    assert json.loads(missing.out)["error"]["code"] == "API003"
    assert "missing" in missing.out
    assert "symlink" not in missing.out
    assert variable in missing.out
    assert str(tmp_path) not in missing.out
    assert "private-" not in missing.out
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((directory / "credentials").stat().st_mode) == 0o600
    assert not (directory / "runtime.json").exists()


def test_manual_api_rejects_relative_secondary_executable(tmp_path: Path) -> None:
    secondary = tmp_path / "private-pi"
    secondary.symlink_to(sys.executable)
    environment = {
        "HOME": str(tmp_path),
        "PATH": str(tmp_path),
        "KORA_PERSONAL_CLAUDE": sys.executable,
        "KORA_PERSONAL_PI": secondary.name,
    }

    result = subprocess.run(
        [sys.executable, "-I", "-m", "kora", "api", "--port", "0"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        timeout=30,
        check=False,
    )
    records = [json.loads(line) for line in result.stderr.splitlines()]

    assert result.returncode == 78
    assert result.stdout == b""
    assert [
        record["reason"]
        for record in records
        if record["event"] == "standalone.personal_startup_refused"
    ] == ["executable_relative"]
    assert secondary.name.encode() not in result.stderr


def refusal(reason: str) -> bytes:
    common = {
        "schema_version": SCHEMA_VERSION,
        "level": "ERROR",
        "instance_id": "a" * 32,
        "message": "private-path /private/codex 0.180.0",
    }
    record = {
        **common,
        "component": "standalone",
        "event": "standalone.personal_startup_refused",
        "reason": reason,
        "hint": "private-hint",
    }
    final = {
        **common,
        "component": "api",
        "event": "api.serving_refused",
        "reason": "worker_configuration",
    }
    return (json.dumps(record) + "\n" + json.dumps(final) + "\n").encode()


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({}, None),
        ({"KORA_PERSONAL_CODING": "old"}, "old"),
        ({"KORA_REPOSITORIES": "new"}, "new"),
        ({"KORA_REPOSITORIES": "new", "KORA_PERSONAL_CODING": "old"}, "new"),
        ({"KORA_REPOSITORIES": "", "KORA_PERSONAL_CODING": "old"}, ""),
    ],
)
def test_repository_registration_prefers_explicit_settings(
    environment: dict[str, str], expected: str | None
) -> None:
    startup = {"HOME": "/home", **environment}

    selected = repository_settings(startup)

    assert selected == expected


def failed_start(directory: Path, payload: bytes, *, pi: bool, code: int = 78) -> int:
    def launch(
        environment: Mapping[str, str], port: int, output: int | None, log: int
    ) -> ServiceProcess:
        assert os.fstat(log).st_size == 0
        source = directory / "fixture"
        source.write_bytes(payload)
        return spawn_service(
            [
                "-I",
                "-c",
                "import pathlib, sys\n"
                "sys.stderr.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())\n"
                "sys.exit(int(sys.argv[2]))",
                str(source),
                str(code),
            ],
            environment,
            output,
            log,
        )

    executable = os.path.realpath(sys.executable)
    variable = "KORA_PERSONAL_PI" if pi else "KORA_PERSONAL_CODEX"
    env = {"KORA_STATE_DIR": str(directory), variable: executable}

    with personal_security(personal_access()), pytest.raises(typer.Exit) as error:
        personal_command(env, False, port=0, launch=launch)
    return error.value.exit_code


@pytest.mark.parametrize("pi", [True, False])
def test_failed_up_reports_the_selected_harness_and_private_log(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], pi: bool
) -> None:
    directory = tmp_path / "private-state"
    log = directory / "service.log"
    version = PI_SUITE_VERSION if pi else CODEX_VERSION
    variable = "KORA_PERSONAL_PI" if pi else "--codex"
    payload = refusal("binary_mismatch")

    code = failed_start(directory, payload, pi=pi)
    output = capfd.readouterr()

    assert code == 78
    assert output.out == ""
    assert "mismatch" in output.err
    assert version not in output.err
    assert variable in output.err
    assert "private service.log" in output.err
    assert "before retry" in output.err
    assert "0.180.0" not in output.err
    assert "private-" not in output.err
    assert str(tmp_path) not in output.err
    assert log.read_bytes() == payload
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert not (directory / "credentials").exists()
    assert not (directory / "runtime.json").exists()


@pytest.mark.parametrize(
    ("reason", "hint"),
    [
        ("coding_configuration", "KORA_REPOSITORIES"),
        ("codex_host", "kora install-agent codex"),
        ("pi_mcp", "~/.pi/agent/mcp.json"),
        ("claude_mcp", "~/.claude/mcp.json"),
    ],
)
def test_coding_startup_has_a_safe_actionable_hint(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], reason: str, hint: str
) -> None:
    directory = tmp_path / "private-state"
    payload = refusal(reason)

    code = failed_start(directory, payload, pi=reason == "pi_mcp")
    output = capfd.readouterr()

    assert code == 78
    assert output.out == ""
    assert hint in output.err
    assert "private-" not in output.err
    assert str(tmp_path) not in output.err


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (b"", 78),
        (b"private-path\n\xff\n", 78),
        (refusal("private-reason"), 78),
        (refusal("state_preparation_failed"), 78),
        (refusal("binary_mismatch"), 1),
        (refusal("binary_mismatch")[:-1], 78),
        (refusal("binary_mismatch").replace(b"a" * 32, b"b" * 32, 1), 78),
        (refusal("binary_mismatch").replace(b"schema_version", b"private-format"), 78),
        (refusal("binary_mismatch").replace(b'"reason":', b'"reason":1,"reason":'), 78),
        (refusal("binary_mismatch") + refusal("database_upgrade_required"), 78),
        (b"x" * 65536 + b"\n" + refusal("binary_mismatch"), 78),
    ],
    ids=[
        "empty",
        "invalid-utf8",
        "unknown",
        "state-failure",
        "other-exit",
        "partial",
        "mixed-instances",
        "unknown-format",
        "duplicate-key",
        "conflicting",
        "oversized",
    ],
)
def test_failed_up_does_not_use_stale_or_ambiguous_diagnostics(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], payload: bytes, code: int
) -> None:
    log = tmp_path / "service.log"
    log.touch(mode=0o600)
    log.write_bytes(refusal("binary_mismatch"))

    status = failed_start(tmp_path, payload, pi=False, code=code)
    output = capfd.readouterr()

    assert status == 78
    assert output.out == ""
    assert "private service.log" in output.err
    assert "before retry" in output.err
    assert "mismatch" not in output.err
    assert "upgrade" not in output.err
    assert "private-" not in output.err
    assert "0.180.0" not in output.err
    assert str(tmp_path) not in output.err
    assert len(output.err) < 512
    assert log.read_bytes() == payload


def test_old_personal_database_needs_an_explicit_upgrade(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    settings, _ = prepare_directory(tmp_path)
    asyncio.run(prepare_revision(settings, EVALUATIONS_REVISION))
    before = sqlite_files(settings.sqlite_path)

    with pytest.raises(DatabaseUpgradeRequired):
        asyncio.run(prepare_database(settings, True, SystemClock()))
    status = failed_start(tmp_path, refusal("database_upgrade_required"), pi=True)
    output = capfd.readouterr()

    assert status == 78
    assert output.out == ""
    assert "back up" in output.err
    assert "artifact" in output.err
    assert "kora db upgrade" in output.err
    assert "KORA_DATABASE_URL" in output.err
    assert "private service.log" in output.err
    assert "private-" not in output.err
    assert str(tmp_path) not in output.err
    assert sqlite_files(settings.sqlite_path) == before


def test_upgrade_hint_keeps_percent_escapes_in_the_state_directory(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    original = tmp_path / "state%20A"
    neighbor = tmp_path / "state A"
    original.mkdir(mode=0o700)
    neighbor.mkdir(mode=0o700)
    selected, _ = prepare_directory(original)
    other, _ = prepare_directory(neighbor)
    asyncio.run(prepare_revision(selected, EVALUATIONS_REVISION))
    asyncio.run(prepare_revision(other, EVALUATIONS_REVISION))
    before = sqlite_files(other.sqlite_path)
    shell = "/bin/zsh" if sys.platform == "darwin" else "/bin/sh"

    status = failed_start(original, refusal("database_upgrade_required"), pi=True)
    output = capfd.readouterr()
    (command,) = [
        line
        for line in output.err.splitlines()
        if line.startswith("test -f .kora-data/kora.db && ")
    ]
    result = subprocess.run(
        [shell, "-f", "-c", command],
        cwd=original,
        env={"PATH": str(Path(sys.executable).parent)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
    )

    assert status == 78
    assert output.out == ""
    assert result.returncode == 0
    assert result.stdout == f"{STATE_ROTATION_REVISION}\n".encode()
    assert sqlite_files(other.sqlite_path) == before
    asyncio.run(require_current_installation(selected.sqlite_path))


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


def test_wrong_mode_and_stopped_service_have_distinct_json_guidance(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    env = {"KORA_STATE_DIR": str(tmp_path)}
    tmp_path.chmod(0o500)

    try:
        denied = main(["run", "graph.py", "--json"], env)
        permissions = capfd.readouterr()
    finally:
        tmp_path.chmod(0o700)
    unavailable = main(["runs", "--json"], env)
    stopped = capfd.readouterr()

    assert denied == unavailable == 78
    assert permissions.err == stopped.err == ""
    assert "0700" in json.loads(permissions.out)["error"]["message"]
    assert "kora up" not in permissions.out
    assert "kora up" in json.loads(stopped.out)["error"]["message"]


def test_concurrent_setup_identifies_the_busy_directory(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    env = {"KORA_STATE_DIR": str(tmp_path), "KORA_PERSONAL_CODEX": sys.executable}
    root = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(root, fcntl.LOCK_EX)

    try:
        code = main(["setup", "--json"], env)
        output = capfd.readouterr()
    finally:
        os.close(root)

    assert code == 78
    assert output.err == ""
    assert "Another setup" in json.loads(output.out)["error"]["message"]
    assert "0700" not in output.out


def test_occupied_port_identifies_the_requested_address(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    env = {"KORA_STATE_DIR": str(tmp_path), "KORA_PERSONAL_CODEX": sys.executable}
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]

        code = main(["setup", "--json", "--port", str(port)], env)
        output = capfd.readouterr()

    assert code == 78
    assert f"127.0.0.1:{port}" in json.loads(output.out)["error"]["message"]
    assert not (tmp_path / "runtime.json").exists()


@pytest.mark.parametrize("agent", ["codex", "pi", "claude"])
def test_empty_executable_refused_without_launch(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], agent: str
) -> None:
    empty = tmp_path / "private-empty"
    empty.touch(mode=0o700)
    state = tmp_path / "state"
    env = {"KORA_STATE_DIR": str(state)}
    args = [f"--{agent}", str(empty), "--json"]

    try:
        setup = main(["setup", "--port", "0", *args], env)
        startup = capfd.readouterr()
        doctor = main(["doctor", "--personal", *args], env)
        diagnostics = capfd.readouterr()
    finally:
        main(["down"], env)
        capfd.readouterr()

    assert setup == 78
    assert startup.err == diagnostics.err == ""
    error = json.loads(startup.out)["error"]
    assert error["code"] == "API003"
    assert "executable is empty" in error["message"]
    assert doctor == 1
    checks = {item["check"]: item for item in json.loads(diagnostics.out)["checks"]}
    assert checks["harness"]["reason"] == "executable_empty"
    assert "executable is empty" in checks["harness"]["detail"]
    assert "private-empty" not in startup.out + diagnostics.out
    assert not (state / "credentials").exists()


def test_up_forwards_publisher_and_media_paths_only(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    publishers = tmp_path / "publishers.json"
    publishers.write_text("private-test-value")
    publishers.chmod(0o600)
    env = {
        "KORA_STATE_DIR": str(tmp_path / "state"),
        "KORA_PERSONAL_CODEX": os.path.realpath(sys.executable),
        "KORA_PERSONAL_PUBLISHERS": str(publishers),
        "KORA_MEDIA_ROOT": str(tmp_path / "media"),
        "GITHUB_TOKEN": "private-test-value",
    }
    forwarded: dict[str, str] = {}

    def launch(
        environment: Mapping[str, str], port: int, output: int | None, log: int
    ) -> ServiceProcess:
        forwarded.update(environment)
        return spawn_service(
            ["-I", "-c", "raise SystemExit(78)"], environment, output, log
        )

    with personal_security(personal_access()), pytest.raises(typer.Exit):
        personal_command(env, False, port=0, launch=launch)
    result = capfd.readouterr()

    assert forwarded["KORA_PERSONAL_PUBLISHERS"] == str(publishers)
    assert forwarded["KORA_MEDIA_ROOT"] == str(tmp_path / "media")
    assert "private-test-value" not in str(forwarded) + result.out + result.err
