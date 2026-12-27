import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from kora.ir.json import JsonObject, JsonValue
from kora.ir.structured_json import decode_json
from kora.models.eval_compare import REQUEST_BYTES
from tests.cli.test_rehearsal import CASES, EXAMPLES, OFFLINE, copy_examples

SCRIPT = Path("ci-decision/compare.py")
PROPOSAL = ("--proposal", "unit-tests")
AUDITED_SCRIPT = OFFLINE.replace("sys.argv[1]", "sys.argv.pop(1)")


def compare(
    home: Path, *args: str, payload: str = "", examples: Path = EXAMPLES
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", AUDITED_SCRIPT, examples / SCRIPT, *args],
        cwd=home,
        env={"HOME": str(home), "PATH": ""},
        input=payload,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


def answers() -> JsonObject:
    return {
        "unit-tests": {"next_action": "inspect_test", "quote": "expected 12, got 10"},
        "integration-tests": {
            "next_action": "inspect_runner",
            "quote": "Runner lost connection",
        },
        "package": {
            "next_action": "get_upstream_log",
            "quote": "Upstream build failed",
        },
    }


def test_equal_totals_hide_a_regression(tmp_path: Path) -> None:
    home = tmp_path / "empty"
    home.mkdir()

    report = compare(home)

    assert report.returncode == 0, report.stderr
    assert not list(home.iterdir())
    target, runner, package = report.stdout.split("Control ")
    assert "Change fixed" in target
    assert "Change regressed" in runner
    assert "Runner lost connection during tests" in runner
    assert "Change still_failing" in package
    assert "A 1/3" in package
    assert "B 1/3" in package
    assert "Blocked" in package


def test_shorter_literal_quote_reaches_human_review(tmp_path: Path) -> None:
    payload = json.dumps(answers())

    report = compare(tmp_path, *PROPOSAL, payload=payload)

    assert report.returncode == 0, report.stderr
    assert report.stdout.count("Change fixed") == 2
    assert "Change still_passing" in report.stdout
    assert "'expected 12, got 10' (in log)" in report.stdout
    assert "B 3/3" in report.stdout
    assert "Ready for independent review" in report.stdout


def test_already_passing_target_cannot_demonstrate_a_fix(tmp_path: Path) -> None:
    payload = json.dumps(answers())

    report = compare(tmp_path, "--proposal", "integration-tests", payload=payload)

    assert report.returncode == 0, report.stderr
    assert "B 3/3" in report.stdout
    assert "Blocked" in report.stdout


def test_missing_answers_stay_in_denominator(tmp_path: Path) -> None:
    data = answers()
    del data["integration-tests"]
    data["package"] = None

    report = compare(tmp_path, *PROPOSAL, payload=json.dumps(data))

    assert report.returncode == 0, report.stderr
    assert report.stdout.count("Change incomplete") == 2
    assert report.stdout.count("B  missing") == 2
    assert "B 1/3" in report.stdout
    assert "Blocked" in report.stdout


def test_higher_total_cannot_offset_a_regression(tmp_path: Path) -> None:
    data = answers()
    data["integration-tests"] = {"next_action": "inspect_runner", "quote": "private"}

    report = compare(tmp_path, *PROPOSAL, payload=json.dumps(data))

    assert report.returncode == 0, report.stderr
    assert "private" not in report.stdout + report.stderr
    assert "Change regressed" in report.stdout
    assert "B 2/3" in report.stdout
    assert "Blocked" in report.stdout


@pytest.mark.parametrize(
    "invalid",
    [
        '{"unit-tests":null,"unit-tests":null}',
        '{"private":null}',
        '{"unit-tests":{"next_action":"inspect_test","quote":"  "}}',
        '{"unit-tests":{"next_action":"private","quote":"FAILED"}}',
        '{"unit-tests":{"next_action":"inspect_test","quote":"FAILED","A":{}}}',
        pytest.param(
            json.dumps(
                {"unit-tests": {"next_action": "inspect_test", "quote": "x" * 161}}
            ),
            id="oversize-quote",
        ),
        pytest.param("{}" + " " * REQUEST_BYTES, id="oversize-input"),
    ],
)
def test_invalid_proposal_discloses_no_answers(tmp_path: Path, invalid: str) -> None:
    payload = invalid + "\n"

    report = compare(tmp_path, *PROPOSAL, payload=payload)

    assert report.returncode == 1
    assert report.stdout == ""
    assert "Usage" not in report.stderr
    assert "private" not in report.stderr
    assert "Traceback" not in report.stderr


def copy_suite(directory: Path) -> list[JsonValue]:
    copy_examples(directory)
    shutil.copyfile(EXAMPLES / SCRIPT, directory / SCRIPT)
    cases = decode_json((directory / CASES).read_bytes())
    assert isinstance(cases, list)
    return cases


def test_duplicate_jobs_cannot_share_one_answer(tmp_path: Path) -> None:
    cases = copy_suite(tmp_path)
    (tmp_path / CASES).write_text(json.dumps([*cases, cases[0]]))
    payload = json.dumps(answers())

    report = compare(tmp_path, *PROPOSAL, payload=payload, examples=tmp_path)

    assert report.returncode == 1
    assert report.stdout == ""
    assert "distinct job" in report.stderr


def test_no_passing_control_blocks_review(tmp_path: Path) -> None:
    cases = copy_suite(tmp_path)
    (tmp_path / CASES).write_text(json.dumps([cases[0], cases[2]]))
    data = answers()
    del data["integration-tests"]

    report = compare(tmp_path, *PROPOSAL, payload=json.dumps(data), examples=tmp_path)

    assert report.returncode == 0, report.stderr
    assert "B 2/2" in report.stdout
    assert "Blocked" in report.stdout


def test_checkout_target_uses_existing_controls(tmp_path: Path) -> None:
    cases = copy_suite(tmp_path)
    quote = "AssertionError: expected ready, got pending"
    expected = {"next_action": "inspect_test", "quote": quote}
    checkout = {
        "params": {
            "job": "e2e-checkout",
            "log": f"FAILED tests/test_checkout.py::test_order_ready_banner - {quote}",
        },
        "expected": expected,
        "A": {"next_action": "inspect_runner", "quote": "FAILED"},
        "B": expected,
    }
    (tmp_path / CASES).write_text(json.dumps([*cases, checkout]))
    payload = json.dumps({**answers(), "e2e-checkout": expected})

    report = compare(
        tmp_path, "--proposal", "e2e-checkout", payload=payload, examples=tmp_path
    )

    assert report.returncode == 0, report.stderr
    assert "Target 'e2e-checkout'" in report.stdout
    assert "B 4/4" in report.stdout
    assert "Ready for independent review" in report.stdout
