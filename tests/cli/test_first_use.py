import json
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

from kora.__main__ import main
from kora.cli.demo import SOURCE
from kora.cli.first_use import Harness, select_harness, service_harness
from kora.ir.agent_workspace import PersonalHarness
from kora.models.run_result import RunResult
from kora.models.run_review import ReviewReceipt, RunReview
from tests.api.support import storage_dir
from tests.cli.process import kora
from tests.cli.test_compile_coding import graph_source
from tests.cli.test_short_path import start_personal
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.plugins.harness.claude.personal_peer import STREAM, STREAM_INIT
from tests.plugins.vcs.test_personal_worktree import checkout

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
    if agent == "codex":
        args.extend(["--codex", str(storage_dir / agent)])
    else:
        args.extend([f"--{agent}", str(storage_dir / agent)])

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
    assert "Kora API" in checks["service"]["detail"]
    assert "session verified" not in checks["service"]["detail"]
    assert checks["harness"]["harness"] == agent
    assert setup.code == 0
    assert json.loads(setup.stdout)["started"] is False
    assert json.loads(setup.stdout)["harness"] == agent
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
def test_path_precedes_installer_without_running_either(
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

    first = harness.discover(env)
    doctor = main(["doctor", "--personal", *flags, "--json"], env)
    output = capfd.readouterr()
    before = state.exists()
    alias.unlink()
    fallback = harness.discover(env)
    explicit = main(["doctor", "--personal", *flags], {**env, variable: str(native)})
    configured = capfd.readouterr()
    native.unlink()
    missing = main(["doctor", "--personal", *flags], env)
    absent = capfd.readouterr()

    assert first == str(alias)
    assert fallback == str(native)
    assert doctor == explicit == missing == 1
    assert output.err == configured.err == absent.err == ""
    checks = {item["check"]: item for item in json.loads(output.out)["checks"]}
    assert checks["version"]["detail"] == version("kora")
    assert checks["service"]["reason"] == "stopped"
    assert checks["harness"]["status"] == "passed"
    assert checks["harness"]["harness"] == agent
    assert pin not in checks["harness"]["detail"]
    assert "database" not in checks
    assert not before
    assert "Executable found" in configured.out
    assert "missing" in absent.out
    if agent != "codex":
        assert variable in absent.out
    assert not (state / "credentials").exists()
    assert not (state / "runtime.json").exists()
    assert not (state / "service.log").exists()
    for message in (output.out, configured.out, absent.out):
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
        (["demo", "--pi"], 2),
        (["demo", "--codex", "private-value"], 2),
        (["setup", "--claude", "--pi"], 78),
        (["up", "private-value"], 2),
        (["doctor", "--personal", "--pi", "--claude", "private-value"], 2),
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


@pytest.mark.parametrize("agent", ["claude", "pi", "codex"])
def test_path_overrides_discovery_without_executing(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], agent: str
) -> None:
    link = tmp_path / "private-claude"
    link.symlink_to(sys.executable)
    env = {"HOME": str(tmp_path), f"KORA_PERSONAL_{agent.upper()}": "/missing"}

    result = main(["doctor", "--personal", f"--{agent}", str(link), "--json"], env)
    output = capfd.readouterr()

    assert result == 1
    checks = {item["check"]: item for item in json.loads(output.out)["checks"]}
    assert checks["harness"]["status"] == "passed"
    assert checks["harness"]["harness"] == agent
    assert checks["service"]["reason"] == "stopped"
    assert str(link) not in output.out + output.err


def test_automatic_selection_uses_path_order_with_explicit_override(
    tmp_path: Path,
) -> None:
    env = {"PATH": str(tmp_path)}
    selected: list[str] = []

    for name in ("pi", "claude", "codex"):
        (tmp_path / name).symlink_to(sys.executable)
        agent = select_harness(env, None, False)
        assert agent is not None
        selected.append(agent.name)
    override = select_harness(env, None, True)

    assert selected == ["pi", "claude", "codex"]
    assert override == Harness("pi")


def test_manual_api_prefers_a_configured_client_to_the_codex_default() -> None:
    environment = {"KORA_PERSONAL_CLAUDE": sys.executable}

    selected = service_harness(environment)

    assert selected == Harness("claude", sys.executable)


@pytest.mark.asyncio
async def test_running_claude_takes_precedence_over_configured_codex(
    storage_dir: Path,
) -> None:
    (storage_dir / ".claude").mkdir()
    executable = storage_dir / "private-claude"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "json.load(sys.stdin)\n"
        f"answer = {json.dumps(LABELS)!r}\n"
        "mode = 'complete'\nkey_source = 'none'\n" + STREAM
    )
    executable.chmod(0o700)
    environment = {
        "HOME": str(storage_dir),
        "PATH": str(storage_dir),
        "KORA_PERSONAL_CODEX": sys.executable,
        "KORA_PERSONAL_CLAUDE": str(executable),
    }

    try:
        started = await kora(["setup", "--claude", "--json"], environment)
        doctor = await kora(["doctor", "--personal", "--json"], environment)
        up = await kora(["up", "--json"], environment)
        setup = await kora(["setup", "--json"], environment)
        demo = await kora(["demo", "--run", "--json", "--timeout", "30"], environment)
    finally:
        stopped = await kora(["down"], environment)

    assert started.code == stopped.code == 0
    initial = json.loads(started.stdout)
    assert initial["started"] is True
    assert initial["harness"] == "claude"
    assert doctor.code == 0, doctor.stdout
    checks = {item["check"]: item for item in json.loads(doctor.stdout)["checks"]}
    assert checks["service"]["status"] == "passed"
    assert checks["harness"]["harness"] == "claude"
    for response in (up, setup):
        assert response.code == 0, response.stdout
        reused = json.loads(response.stdout)
        assert reused["started"] is False
        assert reused["pid"] == initial["pid"]
    assert json.loads(setup.stdout)["harness"] == "claude"
    assert demo.code == 0, (demo.stdout, demo.stderr)
    result = RunResult.model_validate_json(demo.stdout)
    assert result.output == LABELS
    assert result.usage[0].model == "claude-sonnet-5-5"


@pytest.mark.asyncio
async def test_demo_starts_personal_wrapper_and_records_its_model(
    storage_dir: Path,
) -> None:
    home = storage_dir / "profile"
    home.symlink_to(storage_dir)
    (storage_dir / ".claude").mkdir()
    wrapper = storage_dir / "offline"
    stream = STREAM.replace("claude-sonnet-5-5", "custom-model").replace(
        "plugins=[]", 'plugins=[{"name":"owner","path":"local"}]'
    )
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pwd, sys\n"
        "assert os.environ['USER'] == pwd.getpwuid(os.getuid()).pw_name\n"
        "request = json.load(sys.stdin)\n"
        "assert request['type'] == 'user'\n"
        "if 'Explicitly classify' in request['message']['content'][0]['text']:\n"
        "    assert sys.argv[sys.argv.index('--model') + 1] == 'requested'\n"
        "    assert sys.argv[sys.argv.index('--effort') + 1] == 'high'\n"
        "    settings = json.loads(sys.argv[sys.argv.index('--settings') + 1])\n"
        "    assert settings['temperature'] == 0.25\n"
        "else:\n"
        "    assert '--model' not in sys.argv and '--effort' not in sys.argv\n"
        f"answer = {json.dumps(LABELS)!r}\n"
        "mode = 'version'\nkey_source = 'none'\n" + stream
    )
    wrapper.chmod(0o700)
    (storage_dir / "claude").symlink_to(wrapper)
    environment = {"HOME": str(home), "PATH": str(storage_dir)}
    state = home / ".local/share/kora/personal"
    graph = storage_dir / "configured.py"
    graph.write_text(
        SOURCE.read_text()
        .replace("Harness, ", "")
        .replace(
            "from kora.graph import", "from kora import harness\nfrom kora.graph import"
        )
        .replace("Classify each", "Explicitly classify each")
        .replace(
            "Harness.CODEX",
            'harness.Claude(model="requested", effort=harness.HIGH, temperature=0.25)',
        )
    )
    params = [
        arg
        for key, value in MESSAGES.items()
        for arg in ("--param", f"{key}={json.dumps(value)}")
    ]

    try:
        demo = await kora(["demo", "--run", "--json", "--timeout", "30"], environment)
        running = (state / "runtime.json").is_file()
        configured = await kora(["run", str(graph), "--json", *params], environment)
    finally:
        stopped = await kora(["down"], environment)

    assert demo.code == stopped.code == 0, (demo.stdout, demo.stderr)
    assert running
    assert configured.code == 0, (configured.stdout, configured.stderr)
    explicit = RunResult.model_validate_json(configured.stdout)
    assert explicit.output == LABELS
    assert explicit.usage[0].model == "custom-model"
    result = RunResult.model_validate_json(demo.stdout)
    assert result.output == LABELS
    assert result.usage[0].model == "custom-model"
    assert state.stat().st_mode & 0o777 == 0o700
    assert (state / "credentials").stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_claude_login_failure_has_safe_diagnostics(storage_dir: Path) -> None:
    (storage_dir / ".claude").mkdir()
    wrapper = storage_dir / "claude"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "json.load(sys.stdin)\n"
        "mode = 'login'\nkey_source = 'none'\n"
        + STREAM_INIT
        + """
reason = "Not logged in · Please run /login private-provider-detail"
send("assistant", error="authentication_failed", message=dict(
    role="assistant", model="<synthetic>", content=[dict(type="text", text=reason)]
))
send("result", subtype="success", is_error=True, terminal_reason="api_error",
    result=reason, modelUsage={})
print("private-provider-detail", file=sys.stderr)
sys.exit(1)
"""
    )
    wrapper.chmod(0o700)
    state = storage_dir / ".local/share/kora/personal"
    env = {
        "HOME": str(storage_dir),
        "PATH": str(storage_dir),
        "KORA_STATE_DIR": str(state),
    }

    try:
        demo = await kora(["demo", "--run", "--claude", "--json"], env)
        details = json.loads(demo.stdout)["error"]["details"]
        run_id = details["run_id"]
        trace = await kora(["trace", run_id, "--json"], env)
        human = await kora(["trace", run_id], env)
        events = await kora(["events", run_id, "--json"], env)
    finally:
        stopped = await kora(["down"], env)

    assert demo.code == 1
    assert trace.code == human.code == events.code == stopped.code == 0
    assert details["failure_reason"] == "config_error"
    outline = json.loads(trace.stdout)
    assert outline["error_class"] == "config_error"
    assert outline["sections"]["raw_output"]["availability"] == "unavailable"
    assert b"claude auth status" in human.stdout
    assert b"config_error" in events.stdout
    log = (state / "service.log").read_bytes()
    assert b"standalone.claude_login_required" in log
    assert b"private-provider-detail" not in log
    for result in (demo, trace, human, events):
        assert b"private-provider-detail" not in result.stdout + result.stderr


@pytest.mark.asyncio
async def test_missing_claude_profile_logs_login_required_without_crashing(
    storage_dir: Path,
) -> None:
    wrapper = storage_dir / "claude"
    wrapper.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(1)\n")
    wrapper.chmod(0o700)
    state = storage_dir / ".local/share/kora/personal"
    env = {
        "HOME": str(storage_dir),
        "PATH": str(storage_dir),
        "KORA_STATE_DIR": str(state),
    }

    try:
        demo = await kora(["demo", "--run", "--claude", "--json"], env)
        details = json.loads(demo.stdout)["error"]["details"]
        run_id = details["run_id"]
        result = await kora(["result", run_id], env)
        trace = await kora(["trace", run_id, "--json"], env)
    finally:
        stopped = await kora(["down"], env)

    assert demo.code == result.code == 1
    assert trace.code == stopped.code == 0
    assert details["failure_reason"] == "harness_error"
    assert (
        b"The agent client could not start, failed, or refused the turn."
        in result.stderr
    )
    outline = json.loads(trace.stdout)
    assert outline["error_class"] == "harness_error"
    assert outline["request_state"] == "prepared"
    log = (state / "service.log").read_bytes()
    assert b"standalone.claude_login_required" in log


@pytest.mark.asyncio
async def test_unconfirmed_claude_worktree_failure_suggests_a_local_login_check(
    storage_dir: Path,
) -> None:
    _, request = checkout(storage_dir)
    graph = storage_dir / "repair.py"
    graph.write_text(graph_source("claude", {"repo": "demo", "rev": request.rev}))
    (storage_dir / ".claude").mkdir()
    executable = storage_dir / "offline-claude"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "json.load(sys.stdin)\n"
        "print('private-provider-detail', file=sys.stderr)\n"
        "sys.exit(1)\n"
    )
    executable.chmod(0o700)
    state = storage_dir / "state"
    env = {
        "HOME": str(storage_dir),
        "KORA_STATE_DIR": str(state),
        "KORA_PERSONAL_CLAUDE": str(executable),
        "KORA_REPOSITORIES": str(storage_dir / "demo"),
    }

    try:
        started = await kora(["setup", "--claude"], env)
        failed = await kora(["run", str(graph), "--json"], env)
        details = json.loads(failed.stdout)["error"]["details"]
        run_id = details["run_id"]
        trace = await kora(["trace", run_id, "--json"], env)
        human = await kora(["trace", run_id], env)
    finally:
        stopped = await kora(["down"], env)

    assert started.code == trace.code == human.code == stopped.code == 0
    assert failed.code == 1
    outline = json.loads(trace.stdout)
    assert details["failure_reason"] == outline["error_class"] == "harness_error"
    assert outline["request_state"] == "unknown"
    assert outline["harness"] == "claude"
    assert b"claude auth status" in human.stdout
    assert b"claude auth status" not in trace.stdout
    log = (state / "service.log").read_bytes()
    assert b"standalone.claude_login_required" not in log
    assert b"private-provider-detail" not in log
    for result in (failed, trace, human):
        assert b"private-provider-detail" not in result.stdout + result.stderr


@pytest.mark.asyncio
async def test_personal_judge_requires_opt_in_and_uses_only_checked_ci_evidence(
    storage_dir: Path,
) -> None:
    (storage_dir / ".claude").mkdir()
    executable = storage_dir / "private-claude"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "prompt = json.load(sys.stdin)['message']['content'][0]['text']\n"
        "key_source = 'none'\n"
        "if '--tools' in sys.argv:\n"
        "    assert 'private-canary' not in prompt and 'Upload cancelled' in prompt\n"
        "    assert not os.listdir()\n"
        "    mode = 'read_only'\n"
        "    answer = json.dumps(dict(label='does_not_support', rationale='Effect', "
        "quote='Upload cancelled'))\n"
        "else:\n"
        "    mode = 'complete'\n"
        "    answer = json.dumps(dict(next_action='get_upstream_log', "
        "quote='Upload cancelled'))\n" + STREAM
    )
    executable.chmod(0o700)
    graph = storage_dir / "graph.py"
    graph.write_text(
        Path("examples/ci-decision/graph.py")
        .read_text()
        .replace("Harness.CODEX", "Harness.CLAUDE")
    )
    env = {
        "HOME": str(storage_dir),
        "PATH": str(storage_dir),
        "KORA_PERSONAL_CLAUDE": str(executable),
        "KORA_PERSONAL_PI": sys.executable,
    }
    args = [
        "run",
        str(graph),
        "--json",
        "--param",
        'job="package"',
        "--param",
        'log="Upload cancelled. Upstream build failed. private-canary"',
    ]
    action = json.dumps(
        {
            "key": "judge-1",
            "operation": {
                "action": "assess",
                "task_id": "ci_decision",
                "expected": "get_upstream_log",
                "judge": True,
            },
        }
    ).encode()

    try:
        started = await kora(["setup", "--claude"], env)
        result = await kora(args, env)
        identity = RunResult.model_validate_json(result.stdout).run_id
        review = ["eval", "review", identity]
        disabled = await kora(review, env)
        machine = await kora([*review, "--json"], env)
        unavailable = await kora(
            [*review, "--action"], env, stdin=action.replace(b"judge-1", b"judge-0")
        )
        await kora(["down"], env)
        enabled = await kora(["setup", "--claude"], env | {"KORA_PERSONAL_JUDGE": "1"})
        receipt = await kora([*review, "--action", "--json"], env, stdin=action)
        view = await kora([*review, "--json"], env)
    finally:
        stopped = await kora(["down"], env)

    assert started.code == enabled.code == stopped.code == 0
    assert disabled.code == machine.code == receipt.code == view.code == 0
    assert b"Personal judge is off." in disabled.stdout
    assert b"KORA_PERSONAL_JUDGE=1" in disabled.stdout
    assert unavailable.code == 0
    assert b"Personal judge was unavailable." in unavailable.stdout
    assert b"KORA_PERSONAL_JUDGE=1" in unavailable.stdout
    assert not json.loads(machine.stdout)["judge_enabled"]
    assert json.loads(view.stdout)["judge_enabled"]
    assessment = json.loads(receipt.stdout)["entry"]["assessment"]
    assert assessment["judge"] == "does_not_support"
    assert assessment["model"] == "claude-sonnet-5-5"
    assert (assessment["input_tokens"], assessment["output_tokens"]) == (100, 10)
    assert assessment["needs_human_review"]
    assert b"private-canary" not in receipt.stdout


@pytest.mark.asyncio
async def test_custom_ci_decision_review_omits_personal_judge_hints(
    storage_dir: Path,
) -> None:
    (storage_dir / ".claude").mkdir()
    executable = storage_dir / "private-claude"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "json.load(sys.stdin)\n"
        "answer = json.dumps(dict(outcome='custom'))\n"
        "mode = 'complete'\nkey_source = 'none'\n" + STREAM
    )
    executable.chmod(0o700)
    graph = storage_dir / "graph.py"
    graph.write_text("""from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Review, Runtime, graph, node

class Decision(BaseModel):
    outcome: str

@graph(namespace="default", runtime=Runtime.LOCAL,
    review=Review(task="ci_decision", step="triage", field="outcome",
        outcomes=["custom", "hold"], refusals=["hold"], baseline="hold"))
def ci_decision():
    decision = node.agent("triage", harness=Harness.CLAUDE, prompt="triage",
        inputs=[Input("data", PARAMS)], output_schema=Decision)
""")
    env = {
        "HOME": str(storage_dir),
        "PATH": str(storage_dir),
        "KORA_PERSONAL_CLAUDE": str(executable),
    }
    action = b"""{"key":"custom-1","operation":{"action":"assess",
        "task_id":"ci_decision","expected":"custom","judge":true}}"""

    try:
        started = await kora(["setup", "--claude"], env)
        result = await kora(["run", str(graph), "--json"], env)
        review = ["eval", "review", RunResult.model_validate_json(result.stdout).run_id]
        view = await kora(review, env)
        receipt = await kora([*review, "--action"], env, stdin=action)
    finally:
        stopped = await kora(["down"], env)

    assert started.code == result.code == view.code == receipt.code == stopped.code == 0
    assert b"Personal judge is off." not in view.stdout
    assert b"Personal judge was unavailable." not in receipt.stdout
    history = RunReview.model_validate_json(view.stdout)
    assert history.graph == "ci_decision"
    assert history.can_review
    assert not history.judge_enabled
    assert history.outcomes == ("custom", "hold")
    entry = ReviewReceipt.model_validate_json(receipt.stdout).entry
    assert entry is not None
    assert entry.assessment is not None
    assert entry.assessment.checker != "ci_decision.v1"
    assert entry.assessment.judge == "unavailable"
    assert entry.assessment.model is None


@pytest.mark.asyncio
async def test_personal_discovery_checks_each_graph_agent_at_startup(
    storage_dir: Path,
) -> None:
    directory = storage_dir / "state"
    (storage_dir / "pi").symlink_to(sys.executable)
    env = {
        "HOME": str(storage_dir),
        "PATH": str(storage_dir),
        "KORA_STATE_DIR": str(directory),
    }
    graph = storage_dir / "mixed.py"
    graph.write_text("""from pydantic import BaseModel

from kora.graph import PARAMS, Harness, Input, Runtime, graph, node

class Note(BaseModel):
    text: str

@graph(namespace="default", runtime=Runtime.LOCAL)
def mixed():
    first = node.agent("first", harness=Harness.CODEX, prompt="first",
        inputs=[Input("ticket", PARAMS)], output_schema=Note)
    second = node.agent("second", harness=Harness.PI, prompt="second",
        inputs=[Input("draft", first.summary)], output_schema=Note)
    third = node.agent("third", harness=Harness.CLAUDE, prompt="third",
        inputs=[Input("draft", second.summary)], output_schema=Note)
""")
    up = ["setup", "--codex", sys.executable, "--json"]
    check = ["preflight", str(graph), "--json"]
    deploy = ["deploy", str(graph), "--json"]

    try:
        initial = await kora(up, env)
        missing = await kora(check, env)
        refused = await kora(deploy, env)
        await kora(["down"], env)
        restarted = await kora(up, env | {"KORA_PERSONAL_CLAUDE": sys.executable})
        available = await kora(check, env)
        published = await kora(deploy, env)
    finally:
        stopped = await kora(["down"], env)

    assert initial.code == restarted.code == stopped.code == 0
    assert json.loads(restarted.stdout)["harness"] == "codex"
    errors = json.loads(missing.stdout)["installation"]["errors"]
    assert [error["code"] for error in errors] == ["IR018"]
    assert "KORA_PERSONAL_CLAUDE" in errors[0]["message"]
    assert refused.code == 1
    assert b"KORA_PERSONAL_CLAUDE" in refused.stdout
    assert available.code == published.code == 0
    assert json.loads(available.stdout)["installation"]["valid"]


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [False, True])
async def test_managed_coding_paths_follow_personal_state(
    storage_dir: Path, override: bool
) -> None:
    home = storage_dir.resolve()
    _, request = checkout(home)
    (home / ".claude").mkdir()
    executable = home / "local-claude"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "json.load(sys.stdin)\n"
        "assert Path('data').read_text() == 'original\\n'\n"
        "Path('data').write_text('edited\\n')\n"
        "mode = 'complete'\n"
        "key_source = 'none'\n"
        "answer = json.dumps(dict(report='edited'))\n" + STREAM
    )
    executable.chmod(0o700)
    graph = home / "edit.py"
    graph.write_text(f"""from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Runtime, graph, node

class Summary(BaseModel):
    report: str

@graph(namespace="default", runtime=Runtime.LOCAL)
def edit():
    step = node.agent("edit", harness=Harness.CLAUDE, prompt="edit",
        repo="demo", rev="{request.rev}", inputs=[Input("data", PARAMS)],
        output_schema=Summary)
""")
    state = home / "custom-state"
    root = home / "work" if override else state / "worktrees"
    environment = {
        "HOME": str(home),
        "KORA_STATE_DIR": str(state),
        "KORA_REPOSITORIES": str(home / "demo"),
        "KORA_PERSONAL_CLAUDE": str(executable),
    }
    if override:
        environment["KORA_WORKTREES_DIR"] = str(root)

    try:
        started = await kora(["setup", "--claude"], environment)
        result = await kora(["run", str(graph), "--json"], environment)
    finally:
        stopped = await kora(["down"], environment)

    assert started.code == stopped.code == 0
    assert result.code == 0, result.stdout
    attempt = RunResult.model_validate_json(result.stdout).attempt_id
    worktree = root / "demo" / f"kora-{attempt.removeprefix('att_')}"
    assert (worktree / "data").read_text() == "edited\n"
    assert "+edited" in worktree.with_suffix(".patch").read_text()
    assert (home / "demo/data").read_text() == "personal change\n"
    assert (state / "worktrees").exists() is not override


@pytest.mark.asyncio
async def test_personal_step_judge_requires_a_quote_from_each_selected_source(
    storage_dir: Path,
) -> None:
    (storage_dir / ".claude").mkdir()
    executable = storage_dir / "judge-peer"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "prompt = json.load(sys.stdin)['message']['content'][0]['text']\n"
        "key_source = 'none'\n"
        "if '--tools' in sys.argv:\n"
        "    assert 'private-canary' not in prompt and not os.listdir()\n"
        "    assert 'step_input' in prompt and 'step_output' in prompt\n"
        "    mode = 'read_only'\n"
        "    second = 'customs' if 'missing citation' in prompt else 'FR'\n"
        "    answer = json.dumps(dict(label='supports', rationale='International', "
        "quote='customs', input_quote=second))\n"
        "else:\n"
        "    mode = 'complete'\n"
        "    answer = json.dumps(dict(lane='customs'))\n" + STREAM
    )
    executable.chmod(0o700)
    graph = storage_dir / "shipping.py"
    graph.write_text("""from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Review, Runtime, graph, node, select

class Order(BaseModel):
    country: str
    tax_id: str

class Route(BaseModel):
    lane: str

@graph(namespace="default", runtime=Runtime.LOCAL, params=Order,
    review=Review(task="shipping", step="choose", field="lane",
        outcomes=["customs", "domestic", "hold"], refusals=["hold"], baseline="hold"))
def routing():
    result = node.agent("choose", harness=Harness.CLAUDE, prompt="private-canary",
        inputs=[Input("country", select(PARAMS, "country"))], output_schema=Route)
""")
    env = {
        "HOME": str(storage_dir),
        "PATH": str(storage_dir),
        "KORA_PERSONAL_CLAUDE": str(executable),
        "KORA_PERSONAL_JUDGE": "1",
    }
    assess = {"action": "assess", "task_id": "parcel", "expected": "customs"}
    configure = {
        "action": "judge_settings",
        "enabled": True,
        "include_input": True,
        "include_output": True,
    }

    try:
        started = await kora(["setup", "--claude"], env)
        result = await kora(
            [
                "run",
                str(graph),
                "--json",
                "--param",
                'country="FR"',
                "--param",
                'tax_id="private-canary"',
            ],
            env,
        )
        assert result.code == 0, (result.stdout, result.stderr)
        identity = RunResult.model_validate_json(result.stdout).run_id
        review = ["eval", "review", identity, "--json"]

        async def submit(key: str, operation: dict[str, object]) -> bytes:
            action = json.dumps({"key": key, "operation": operation}).encode()
            receipt = await kora([*review, "--action"], env, stdin=action)
            assert receipt.code == 0, (receipt.stdout, receipt.stderr)
            return receipt.stdout

        before = json.loads((await kora(review, env)).stdout)["judge_settings"]
        saved = await submit(
            "save",
            {
                **configure,
                "revision": before["revision"],
                "criterion": "Is the cross-border route correct?",
            },
        )
        await kora(["down"], env)
        reopened = await kora(["setup", "--claude"], env)
        checked = await submit("verify", {**assess, "judge": True})
        updated = await submit(
            "correct",
            {
                **configure,
                "revision": json.loads(saved)["judge_settings"]["revision"],
                "criterion": "Check for a missing citation.",
            },
        )
        invalid = await submit("incomplete", {**assess})
    finally:
        stopped = await kora(["down"], env)

    assert started.code == reopened.code == stopped.code == 0
    assert before["destination"] == "personal_claude_v1"
    assert not before["enabled"]
    assert json.loads(saved)["judge_settings"]["enabled"]
    assert json.loads(updated)["judge_settings"]["enabled"]
    assessment = json.loads(checked)["entry"]["assessment"]
    assert assessment["judge"] == "supports"
    assert assessment["input_tokens"] == 100
    assert assessment["output_tokens"] == 10
    assert json.loads(invalid)["entry"]["assessment"]["judge"] == "error"
    assert b"private-canary" not in checked + invalid


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_personal_doctor_reports_capability_checks_without_profile_values(
    tmp_path: Path, missing: bool
) -> None:
    from kora.cli.doctor import DoctorReport
    from kora.cli.personal import personal_checks
    from kora.plugins.harness.codex.probes import probe_capabilities
    from kora.protocols.personal_capabilities import CapabilityRequirements

    profile = tmp_path / ".codex"
    profile.mkdir()
    (profile / "config.toml").write_text(
        '[mcp_servers.test]\ncommand="codex"\nargs=["private-canary"]\n'
    )
    (tmp_path / "codex").symlink_to(sys.executable)
    environment = {"HOME": str(tmp_path), "PATH": str(tmp_path)}
    requirements = CapabilityRequirements(
        mcp_servers=("absent" if missing else "test",)
    )

    checks = await personal_checks(
        environment, None, False, probe=probe_capabilities, requirements=requirements
    )
    report = DoctorReport(checks)
    rendered = report.render(as_json=True)
    output = report.render(as_json=False)
    check = json.loads(rendered)["checks"][-1]

    assert check["check"] == "capabilities"
    assert check["harness"] == "codex"
    assert check["status"] == ("failed" if missing else "passed")
    assert check["reason"] == ("personal_capability_missing" if missing else None)
    assert "MCP servers 1" in output
    assert "private-canary" not in rendered + output
    assert str(tmp_path) not in rendered + output
