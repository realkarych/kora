import json
import threading
from pathlib import Path

import pytest

from kora.__main__ import (
    compose_application,
    main,
    personal_access,
    run_application,
    utc_now,
)
from kora.cli import CLI_COMPONENT
from kora.client.personal import personal_security, security
from kora.conformance.capture import captured
from kora.observability import LoggingSettings, current_diagnostics
from tests.support.observability import run_python

RUN = "run_" + "1" * 26


def test_plugin_help_does_not_initialize_command_dependencies() -> None:
    probe = """
import json
import sys
from kora.__main__ import main

code = main(["plugins", "list", "--help"], {})
dependencies = {
    "kora.api", "kora.cli.compile", "kora.cli.doctor", "kora.cli.first_use",
    "kora.cli.plugins", "kora.client", "kora.conformance", "kora.db",
    "kora.graph", "kora.mcp", "kora.protocols.loading", "kora.runner",
    "kora.standalone.team_server", "kora.standalone.team_http_worker_loop",
}
sys.stderr.write(json.dumps(sorted(dependencies.intersection(sys.modules))))
raise SystemExit(code)
"""

    result = run_python(["-I", "-c", probe], {})

    assert result.code == 0
    assert b"--schema" in result.stdout
    assert json.loads(result.stderr) == []


def test_composed_apps_keep_profiles_local_to_each_invocation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local = {"HOME": str(tmp_path)}
    remote = {**local, "KORA_URL": "http://127.0.0.1:1", "KORA_TOKEN": ""}
    state = ["--state-dir", str(tmp_path / "missing")]
    with captured(CLI_COMPONENT, LoggingSettings(), "composition", utc_now) as capture:
        diagnostics = capture.diagnostics
        personal = compose_application(local, diagnostics)
        team = compose_application(remote, diagnostics)
        cases = [
            (personal, ["events", RUN, *state], "KORA_STATE_DIR"),
            (team, ["runs", *state], "KORA_TOKEN"),
            (personal, ["events", RUN], "KORA_URL"),
            (personal, ["eval", "review", RUN], "KORA_STATE_DIR"),
            (team, ["result", RUN], "KORA_TOKEN"),
            (personal, ["rotation", "show", "report"], "KORA_URL"),
        ]

        failures = [
            (run_application(app, [*args, "--json"], diagnostics), capsys.readouterr())
            for app, args, _ in cases
        ]
        preview = run_application(personal, ["demo", "--json"], diagnostics)
        demo = capsys.readouterr()

    for (_, args, field), (code, output) in zip(cases, failures, strict=True):
        assert (code, output.err) == (78, ""), args
        assert json.loads(output.out)["error"]["details"]["field_path"] == field, args
    assert (preview, demo.err) == (0, "")
    assert json.loads(demo.out)["command"] == "kora demo --run"
    assert local == {"HOME": str(tmp_path)}
    assert "KORA_STATE_DIR" not in remote


def test_runs_filters_cannot_silently_scope_a_resolution(
    capfd: pytest.CaptureFixture[str],
) -> None:
    options = ["--namespace", "team"]
    resolve = ["resolve", RUN, "--retry", "--fail"]

    misplaced = main(["runs", *options, *resolve], {})
    rejected = capfd.readouterr()
    dispatched = main(["runs", *resolve, *options], {})
    validated = capfd.readouterr()

    assert misplaced == dispatched == 2
    assert rejected.out == validated.out == ""
    assert "after the runs subcommand" in rejected.err
    assert "exactly one of --retry and --fail" in validated.err


@pytest.mark.parametrize(
    "command",
    [
        ["rotation", "show", "report"],
        ["worktrees", "prune"],
        ["eval", "review", RUN],
        ["experiment", "show", "report"],
        ["runs", "resolve", RUN],
        ["runs", "signal", RUN, "node", "event"],
        ["doctor"],
    ],
)
def test_duplicate_flags_are_rejected_before_dispatch_and_restore_process_state(
    command: list[str], capfd: pytest.CaptureFixture[str]
) -> None:
    hook = threading.excepthook
    previous = personal_access()
    with personal_security(previous):
        arguments = [*command, "--json", "--json"]

        code = main(arguments, {"KORA_STATE_DIR": ""})
        output = capfd.readouterr()

        assert security() is previous
    assert threading.excepthook is hook
    assert current_diagnostics() is None
    assert code == 2
    assert output.err == ""
    error = json.loads(output.out)["error"]
    assert error["code"] == "API003"
    assert error["details"] == {
        "field_path": "json",
        "rule": "unsupported_option",
        "expected": "supply only once",
    }
