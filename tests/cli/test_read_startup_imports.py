import json
import subprocess
import sys

import pytest

from kora.cel.cost import DATA_BYTES, DATA_VALUES
from kora.cli.graphs import EXIT_CONFIGURATION
from kora.cli.output import failure_message
from kora.ir.node import ExecutionFailureReason

RUN_ID = "run_" + "1" * 26
EXCLUDED_MODULES = (
    "kora.cli.compile",
    "kora.cli.parameters",
    "kora.errors",
    "kora.graph",
    "kora.graph.compiler",
    "kora.ir.deployment_checks",
    "kora.cel",
    "kora.cel.cost",
)
PROBE = """
import json
import sys

from kora.__main__ import main

args = json.loads(sys.argv[1])
code = main(args, {"KORA_URL": "http://127.0.0.1:1", "KORA_TOKEN": ""})
loaded = sorted(
    name for name in json.loads(sys.argv[2]) if name in sys.modules
)
sys.stderr.write(json.dumps({"code": code, "loaded": loaded}))
"""


@pytest.mark.parametrize(
    "args",
    [
        ["events", RUN_ID, "--json"],
        ["result", RUN_ID, "--json"],
        ["actions", RUN_ID, "--json"],
        ["personal-inbox", "--json"],
        ["trace", RUN_ID, "--json"],
    ],
)
def test_cli_reads_skip_graph_compiler_and_cel_modules(args: list[str]) -> None:
    command = [
        sys.executable,
        "-c",
        PROBE,
        json.dumps(args),
        json.dumps(EXCLUDED_MODULES),
    ]

    completed = subprocess.run(
        command,
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert completed.returncode == 0
    payload = json.loads(completed.stderr)
    assert payload == {"code": EXIT_CONFIGURATION, "loaded": []}
    error = json.loads(completed.stdout)["error"]
    assert error["code"] == "API003"
    assert error["details"]["field_path"] == "KORA_TOKEN"


def test_failure_message_reports_cel_limits_lazily() -> None:
    reason = ExecutionFailureReason.CEL_BOUND_EXCEEDED

    text = failure_message(reason)

    assert f"CEL limits are {DATA_VALUES} values and {DATA_BYTES} bytes." in text
