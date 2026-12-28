import json
import subprocess
import sys
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.standard_schema_policy import SchemaDomain
from kora.ir.standard_schema_validation import validate_standard_schema
from kora.models.run_result import RunResult
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, storage_dir
from tests.api.test_readme_examples import personal
from tests.engine.graph_output_cases import child
from tests.ir.standard_schema_cases import binding, source

__all__ = ["api_capture", "preparer", "storage_dir"]

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/flaky-test"
FAILURE = "AssertionError: expected ready, got pending"
OFFLINE = """
import os
import runpy
import sys

def guard(event, args):
    if event == "open" and args[2] & (
        os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
    ):
        raise AssertionError(event)
    if event.startswith(("socket.", "sqlite3.", "subprocess.", "os.exec",
                         "os.posix_spawn", "os.system", "os.mkdir", "os.rename",
                         "os.remove", "os.link", "os.symlink")):
        raise AssertionError(event)

sys.addaudithook(guard)
if "--already-ready" in sys.argv:
    sys.stdin.close()
runpy.run_path(sys.argv.pop(1), run_name="__main__")
"""


def check(home: Path, raw: bytes, *args: str) -> tuple[int, JsonObject]:
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", OFFLINE, EXAMPLE / "check.py", *args],
        cwd=home,
        env={"HOME": str(home), "PATH": ""},
        input=raw,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert result.stderr == b""
    assert not list(home.iterdir())
    return result.returncode, parse_json_object(json.loads(result.stdout))


def test_compiled_graph_accepts_only_the_bounded_edit(tmp_path: Path) -> None:
    compiled = compile_graph(EXAMPLE / "graph.py")
    assert isinstance(compiled, CompiledGraph)
    graph = child(compiled.document, "graph")
    output = child(graph, "nodes", "propose", "config", "output_schema")
    wait = parse_json_object(json.loads((EXAMPLE / "wait.json").read_bytes()))
    sleep = parse_json_object(json.loads((EXAMPLE / "sleep.json").read_bytes()))
    domain = SchemaDomain.PARAMETERS

    code, params = check(tmp_path, b"", "--params")
    inputs = validate_standard_schema(
        params, source(graph["params"]), domain, binding(domain)
    )
    outcomes = [
        validate_standard_schema(edit, source(output), SchemaDomain.OUTPUT, binding())
        for edit in (
            wait,
            sleep,
            {**wait, "file": "check.py"},
            {**wait, "seconds": 5},
            {**wait, "action": "skip"},
            {**wait, "assertion": "True"},
        )
    ]

    assert code == 0
    assert inputs.outcome == "valid"
    assert params["job"] == "e2e-checkout"
    assert (
        params["log"]
        == f"FAILED tests/test_checkout.py::test_order_ready_banner - {FAILURE}"
    )
    assert [item.outcome for item in outcomes] == ["valid"] * 2 + ["invalid"] * 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recording", "exit_code", "verdict"),
    [("sleep.json", 1, "rejected"), ("wait.json", 0, "verified")],
)
async def test_check_saved_proposal_from_local_service(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    recording: str,
    exit_code: int,
    verdict: str,
) -> None:
    answer = (EXAMPLE / recording).read_text(encoding="utf-8")
    code, params = check(tmp_path, b"", "--params")
    assert code == 0
    args = [
        "run",
        str(EXAMPLE / "graph.py"),
        "--idempotency-key",
        "checkout-001",
        "--json",
    ]
    for key, value in params.items():
        args.extend(["--param", f"{key}={json.dumps(value)}"])

    async with personal(storage_dir, api_capture, preparer, [answer]) as app:
        async with running_worker(app.service):
            run = RunResult.model_validate_json(await app.cli(*args))
            replay = RunResult.model_validate_json(await app.cli(*args))
        saved = await app.cli("result", run.run_id)
    status, report = check(tmp_path, saved)

    (turn,) = app.turns
    assert json.loads(turn.rsplit("\n", 1)[-1]) == params
    assert replay == run
    assert run.node_path == "propose"
    assert run.status == "succeeded"
    assert run.output == json.loads(saved) == json.loads(answer)
    assert status == exit_code
    assert report["status"] == verdict
    diff = report["diff"]
    assert isinstance(diff, str)
    original = "".join(
        line[1:] for line in diff.splitlines(keepends=True) if line.startswith(" ")
    )
    assert original == params["snippet"]


def test_wait_tracks_the_update_and_keeps_the_assertion(tmp_path: Path) -> None:
    proposal = (EXAMPLE / "wait.json").read_bytes()

    code, report = check(tmp_path, proposal)

    assert code == 0
    assert report["status"] == "verified"
    assert report["base"] == [
        {"update_at": t, "elapsed": 0, "outcome": FAILURE if t else "passed"}
        for t in (0, 1, 3, 4)
    ]
    assert report["candidate"] == [
        {"update_at": t, "elapsed": t, "outcome": "passed"} for t in (0, 1, 3, 4)
    ]
    assert report["missing_update"] == {
        "update_at": None,
        "elapsed": 4,
        "outcome": "timeout",
    }
    assert report["stale_banner"] == {
        "update_at": 1,
        "elapsed": 1,
        "outcome": FAILURE,
    }
    diff = report["diff"]
    assert isinstance(diff, str)
    assert [line for line in diff.splitlines() if line.startswith(("+ ", "- "))] == [
        "+    order.wait_for_update(timeout=4)"
    ]


def test_sleep_hides_the_fast_failure_but_loses_the_slow_race(tmp_path: Path) -> None:
    proposal = (EXAMPLE / "sleep.json").read_bytes()

    code, report = check(tmp_path, proposal)

    assert code == 1
    assert report["status"] == "rejected"
    assert report["candidate"] == [
        {"update_at": t, "elapsed": 2, "outcome": "passed" if t <= 2 else FAILURE}
        for t in (0, 1, 3, 4)
    ]
    reasons = report["reasons"]
    assert isinstance(reasons, list)
    assert "fixed_delay" in reasons


def test_sleep_rejected_even_if_every_scheduled_update_arrives(tmp_path: Path) -> None:
    proposal = b'{"file":"tests/test_checkout.py","action":"sleep","seconds":4}'

    code, report = check(tmp_path, proposal)

    assert code == 1
    assert report["candidate"] == [
        {"update_at": t, "elapsed": 4, "outcome": "passed"} for t in (0, 1, 3, 4)
    ]
    assert report["status"] == "rejected"
    assert report["reasons"] == [
        "fixed_delay",
        "update_not_followed",
        "missing_timeout",
    ]


def test_short_event_wait_times_out_before_last_update(tmp_path: Path) -> None:
    proposal = (
        b'{"file":"tests/test_checkout.py","action":"wait_for_update","seconds":3}'
    )

    code, report = check(tmp_path, proposal)

    assert code == 1
    assert report["status"] == "rejected"
    assert report["reasons"] == ["update_not_followed"]
    candidate = report["candidate"]
    assert isinstance(candidate, list)
    assert candidate[-1] == {"update_at": 4, "elapsed": 3, "outcome": "timeout"}


@pytest.mark.parametrize("args", [(), ("--params",)])
def test_no_reproduction_stops_before_proposal(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    control = ("--already-ready", *args)

    code, report = check(tmp_path, b"", *control)

    assert code == 2
    assert report == {
        "status": "not_reproduced",
        "base": [{"update_at": 0, "elapsed": 0, "outcome": "passed"}],
    }


@pytest.mark.parametrize(
    "override",
    [
        {"file": "../tests/test_checkout.py"},
        {"action": "skip"},
        {"action": "wait_for_update\nassert True"},
        {"assertion": "pending"},
        {"reruns": 3},
        {"schedule": [0]},
        {"status": "verified"},
        {"candidate": [{"outcome": "passed"}]},
        {"diff": "+    order.wait_for_update(timeout=4)"},
        {"approved": True},
        {"seconds": True},
        {"seconds": 4.0},
        {"seconds": 0},
        {"seconds": 5},
    ],
)
def test_refuse_untrusted_edit(tmp_path: Path, override: JsonObject) -> None:
    edit = parse_json_object(json.loads((EXAMPLE / "wait.json").read_bytes()))
    raw = json.dumps({**edit, **override}).encode()

    code, report = check(tmp_path, raw)

    assert code == 2
    assert report["status"] == "invalid_proposal"
    assert "candidate" not in report
    assert "diff" not in report


@pytest.mark.parametrize(
    "raw",
    [
        b'{"file":"tests/test_checkout.py","seconds":1,'
        b'"seconds":4,"action":"wait_for_update"}',
        b"\xff",
        b"[]",
    ],
)
def test_refuse_malformed_input(tmp_path: Path, raw: bytes) -> None:
    forbidden = {"diff", "candidate", "missing_update", "stale_banner"}

    code, report = check(tmp_path, raw)

    assert code == 2
    assert report["status"] == "invalid_proposal"
    assert forbidden.isdisjoint(report)


def test_refuse_oversized_valid_proposal(tmp_path: Path) -> None:
    raw = (EXAMPLE / "wait.json").read_bytes().ljust(513)

    code, report = check(tmp_path, raw)

    assert code == 2
    assert report["status"] == "invalid_proposal"
