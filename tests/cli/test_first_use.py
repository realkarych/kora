import json
import os
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

from kora.__main__ import main
from kora.cli.demo import SOURCE
from kora.cli.first_use import Harness
from kora.ir.agent_workspace import PersonalHarness
from kora.models.run_result import RunResult
from tests.api.support import storage_dir
from tests.cli.process import kora
from tests.cli.test_short_path import start_personal
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply

__all__ = ["storage_dir"]

MESSAGES = {
    "M1": "My parcel is missing.",
    "M2": "I was charged twice.",
    "M3": "Where is my invoice?",
    "M4": "My shipment is late.",
}
LABELS = {"M1": "delivery", "M2": "billing", "M3": "billing", "M4": "delivery"}
RUN = "run_" + "1" * 26


@pytest.mark.asyncio
async def test_default_profile_after_up_and_explicit_overrides(
    storage_dir: Path, tmp_path: Path
) -> None:
    home = {"HOME": str(storage_dir)}
    directory = storage_dir / ".local/share/kora/personal"
    selected = ["--state-dir", str(directory)]
    graph = Path("examples/feedback/graph.py").resolve()
    wrong = {**home, "KORA_STATE_DIR": str(tmp_path / "absent")}

    started = await start_personal(storage_dir)
    try:
        listed = await kora(["runs", "--json"], home)
        explicit = await kora(["runs", "--json", *selected], wrong)
        absent = await kora(["runs", "--json"], wrong)
        deployed = await kora(["deploy", str(graph), "--json"], home)
        result = await kora(["result", RUN, "--json"], home)
        opened = await kora(["open", RUN], home)
    finally:
        stopped = await kora(["down"], home)

    assert started.code == stopped.code == 0
    assert listed.code == explicit.code == deployed.code == 0
    assert json.loads(listed.stdout)["items"] == []
    assert listed.stdout == explicit.stdout
    assert absent.code == 78
    assert json.loads(deployed.stdout)["number"] == 1
    assert result.code == opened.code == 1
    assert "error" in json.loads(result.stdout)
    assert b"could not obtain a browser sign-in link" in opened.stderr


@pytest.mark.parametrize(
    "arguments", [["deploy", "graph.py"], ["runs"], ["result", RUN], ["open", RUN]]
)
def test_partial_remote_config_never_selects_home(
    arguments: list[str], tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    home = {"HOME": str(tmp_path)}
    cases = [
        ({"KORA_URL": "http://127.0.0.1:1"}, "KORA_TOKEN"),
        ({"KORA_TOKEN": CREDENTIAL}, "KORA_URL"),
        ({"KORA_URL": ""}, "KORA_URL"),
        ({"KORA_TOKEN": ""}, "KORA_URL"),
        ({"KORA_CA_BUNDLE": "private"}, "KORA_URL"),
        ({"KORA_MCP_TOKEN": CREDENTIAL}, "KORA_URL"),
    ]
    results: list[tuple[int, str, str, str]] = []

    for env, field in cases:
        code = main(arguments, home | env)
        out, err = capfd.readouterr()
        results.append((code, out, err, field))

    for code, out, err, field in results:
        assert (code, out) == (78, "")
        assert field in err
        assert CREDENTIAL not in err
        assert "private" not in err


@pytest.mark.asyncio
async def test_explicit_remote_wins_and_demo_never_submits_to_it(
    tmp_path: Path,
) -> None:
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        reply(
            writer,
            b'{"items":[],"next_cursor":null,"observed_at":"2026-12-01T00:00:00Z"}',
        )

    async with peer(handle) as api:
        env = {
            "HOME": str(tmp_path),
            "KORA_URL": api.url,
            "KORA_TOKEN": CREDENTIAL,
            "KORA_NAMESPACE": "team",
        }

        listed = await kora(["runs", "--state-dir", "missing", "--json"], env)
        demo = await kora(["demo", "--run"], env)
        setup = await kora(["setup"], env)

    assert listed.code == 0
    assert demo.code == setup.code == 78
    assert b"KORA_URL" in demo.stderr
    assert b"KORA_TOKEN" in setup.stderr
    assert CREDENTIAL.encode() not in demo.stderr + setup.stderr
    assert len(requests) == 1
    assert requests[0].startswith(b"GET /api/v1/namespaces/team/runs")
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["codex", "pi", "claude"])
async def test_demo_retries_the_pinned_start_on_the_running_harness(
    storage_dir: Path, agent: str
) -> None:
    home = {"HOME": str(storage_dir), "PATH": str(storage_dir)}
    directory = storage_dir / ".local/share/kora/personal"
    profile = {"KORA_STATE_DIR": str(directory)}
    mode = "demo" if agent == "codex" else f"demo-{agent}"
    other = "KORA_PERSONAL_PI" if agent == "codex" else "KORA_PERSONAL_CODEX"
    args = ["demo", "--run", "--json"]
    if agent == "claude":
        args.append("--claude")

    started = await start_personal(storage_dir, mode=mode)
    try:
        doctor = await kora(["doctor", "--personal", "--json"], home)
        setup = await kora(
            ["setup", "--json", *([] if agent == "codex" else [f"--{agent}"])], home
        )
        preview = await kora(["demo", "--json"], home)
        mismatch = await kora(args, {**home, other: "private-value"})
        before = await kora(["runs", "--json"], home)
        first = await kora(args, home)
        saved = RunResult.model_validate_json(first.stdout)
        second = await kora(args, profile)
        human = await kora(["demo", "--run", "--state-dir", str(directory)], {})
        read = await kora(["result", saved.run_id, "--json"], home)
        inputs = await kora(["inputs", saved.run_id, "--json"], profile)
        new = await kora([*args, "--idempotency-key", "another-demo"], home)
        listed = await kora(["runs", "--graph", "feedback", "--json"], home)
    finally:
        stopped = await kora(["down"], home)

    assert started.code == stopped.code == 0
    checks = {item["check"]: item for item in json.loads(doctor.stdout)["checks"]}
    assert checks["service"]["status"] == "passed"
    assert checks["harness"]["harness"] == agent
    if sys.platform == "darwin" and os.uname().machine == "arm64":
        assert setup.code == 0
        assert json.loads(setup.stdout)["started"] is False
        assert json.loads(setup.stdout)["harness"] == agent
    else:
        assert setup.code == 78
        assert b"Apple silicon" in setup.stderr
    assert preview.code == before.code == 0
    document = json.loads(preview.stdout)
    assert document["preview"] is True
    assert document["params"] == MESSAGES
    assert "subscription" in document["notice"]
    assert mismatch.code == 78
    assert b"private-value" not in mismatch.stdout + mismatch.stderr
    assert json.loads(before.stdout)["items"] == []
    assert first.code == second.code == human.code == read.code == 0
    assert first.stdout == second.stdout == read.stdout
    assert saved.output == LABELS
    assert json.loads(inputs.stdout)["params"] == MESSAGES
    assert f"kora result {saved.run_id}".encode() in human.stdout
    assert f"kora open {saved.run_id}".encode() in human.stdout
    assert new.code == listed.code == 0
    another = RunResult.model_validate_json(new.stdout)
    assert another.run_id != saved.run_id
    assert another.graph_version_id == saved.graph_version_id
    assert len(json.loads(listed.stdout)["items"]) == 2
    assert len(list(directory.glob("turn-*"))) == 2
    for response in (first, second, human, new, listed, read, preview):
        assert response.stderr == b""
        for line in (directory / "credentials").read_bytes().splitlines():
            assert line.partition(b"=")[2] not in response.stdout


def test_demo_preview_works_without_a_service(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    home = {"HOME": str(tmp_path), "KORA_TOKEN": CREDENTIAL}
    graph = Path(__file__).resolve().parents[2] / "examples/feedback/graph.py"

    code = main(["demo"], home)
    preview = capfd.readouterr()
    without_opt_in = main(["demo", "--idempotency-key", "private-key"], home)
    refused = capfd.readouterr()

    assert SOURCE.read_bytes() == graph.read_bytes()
    assert (code, preview.err) == (0, "")
    assert "kora demo --run" in preview.out
    assert "subscription" in preview.out
    assert "default" in preview.out
    assert all(message in preview.out for message in MESSAGES.values())
    assert (without_opt_in, refused.out) == (2, "")
    assert "--run" in refused.err
    assert CREDENTIAL not in preview.out + refused.err
    assert "private-key" not in refused.err
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("agent", "pin"), [("codex", "0.179.0"), ("pi", "1.10.0"), ("claude", "2.1.302")]
)
def test_versioned_executable_precedes_resolved_path_without_running_either(
    tmp_path: Path, agent: PersonalHarness, pin: str, capfd: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path.resolve()
    folder = home / ".local/share/kora" / agent / pin
    folder.mkdir(parents=True)
    native = folder / agent
    native.write_text("private binary content")
    native.chmod(0o500)
    alias = home / agent
    alias.symlink_to(sys.executable)
    env = {"HOME": str(home), "PATH": str(home)}
    harness = Harness(agent)
    flags = [] if agent == "codex" else [f"--{agent}"]
    variable = "KORA_PERSONAL_" + agent.upper()
    state = home / ".local/share/kora/personal"

    first = harness.discover(env, None)
    doctor = main(["doctor", "--personal", *flags, "--json"], env)
    output = capfd.readouterr()
    before = state.exists()
    setup = main(["setup", *flags], env)
    failure = capfd.readouterr()
    native.unlink()
    fallback = harness.discover(env, None)
    explicit = main(["doctor", "--personal", *flags], {**env, variable: str(alias)})
    symlink = capfd.readouterr()
    alias.unlink()
    missing = main(["doctor", "--personal", *flags], env)
    absent = capfd.readouterr()

    assert first == str(native)
    assert fallback == os.path.realpath(sys.executable)
    assert doctor == explicit == missing == 1
    assert output.err == symlink.err == absent.err == ""
    checks = {item["check"]: item for item in json.loads(output.out)["checks"]}
    assert checks["version"]["detail"] == version("kora")
    assert checks["service"]["reason"] == "stopped"
    assert checks["harness"]["reason"] == "binary_mismatch"
    assert checks["harness"]["harness"] == agent
    assert pin in checks["harness"]["detail"]
    assert "database" not in checks
    assert not before
    assert (setup, failure.out) == (78, "")
    if sys.platform == "darwin" and os.uname().machine == "arm64":
        assert "binary mismatch" in failure.err
        assert pin in failure.err
    else:
        assert "Apple silicon" in failure.err
    assert "symlink" in symlink.out
    assert "realpath" in symlink.out
    assert "missing" in absent.out
    assert variable in absent.out
    assert f"kora install-agent {agent}" in absent.out
    assert f"$HOME/.local/share/kora/{agent}/{pin}/{agent}" in absent.out
    assert not (state / "credentials").exists()
    assert not (state / "runtime.json").exists()
    assert not (state / "service.log").exists()
    for message in (output.out, symlink.out, absent.out, failure.err):
        assert str(home) not in message
        assert "private binary content" not in message


def test_first_use_rejects_conflicting_options_without_starting(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    env = {"HOME": str(tmp_path), "PATH": str(tmp_path)}
    cases = [
        (["setup", "--pi", "--codex", "private-value"], 78),
        (["doctor", "--personal", "--state-root", "private-value"], 2),
        (["doctor", "--state-dir", "private-value"], 2),
        (["doctor", "--pi"], 2),
        (["doctor", "--claude"], 2),
        (["demo", "--claude"], 2),
        (["setup", "--claude", "--pi"], 78),
        (["up", "private-value"], 2),
        (["doctor", "--personal", "--pi", "private-value"], 2),
        (["up", "--claude", "--codex", "private-value"], 78),
        (["demo", "--run", "--timeout", "0"], 2),
        (["demo", "--run", "--idempotency-key", ""], 2),
        (["demo", "--run", "--run"], 2),
    ]
    results: list[tuple[int, int, str, str]] = []

    for args, expected in cases:
        code = main(args, env)
        out, err = capfd.readouterr()
        results.append((code, expected, out, err))

    for code, expected, out, err in results:
        assert (code, out) == (expected, "")
        assert err
        assert "private-value" not in err
    assert not list(tmp_path.iterdir())


def test_version_matches_current_installation(
    capfd: pytest.CaptureFixture[str],
) -> None:
    installed = version("kora")

    code = main(["--version"], {})
    result = capfd.readouterr()

    assert (code, result.out, result.err) == (0, f"kora {installed}\n", "")


@pytest.mark.parametrize("command", [["setup"], ["up"], ["doctor", "--personal"]])
def test_claude_path_overrides_discovery_without_executing(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], command: list[str]
) -> None:
    link = tmp_path / "private-claude"
    link.symlink_to(sys.executable)
    env = {"HOME": str(tmp_path), "KORA_PERSONAL_CLAUDE": "/missing"}

    result = main([*command, "--claude", str(link)], env)
    output = capfd.readouterr()

    assert result == (1 if command[0] == "doctor" else 78)
    if command[0] == "setup" and not (
        sys.platform == "darwin" and os.uname().machine == "arm64"
    ):
        assert "Apple silicon" in output.err
    else:
        assert "symlink" in output.out + output.err
    assert str(link) not in output.out + output.err
