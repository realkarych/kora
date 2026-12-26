import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from tests.cli.process import kora

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
SCRIPT = Path("checked-review/rehearse.py")
REVIEW = Path("checked-review/graph.py")
CI = Path("ci-decision/graph.py")
CASES = Path("ci-decision/cases.json")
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
                         "os.posix_spawn", "os.system", "webbrowser.", "os.mkdir",
                         "os.remove", "os.rename", "os.rmdir", "os.truncate",
                         "os.link", "os.symlink")):
        raise AssertionError(event)

sys.addaudithook(guard)
runpy.run_path(sys.argv[1], run_name="__main__")
"""


def rehearse(
    home: Path, replies: str, *, examples: Path = EXAMPLES, audit: bool = True
) -> subprocess.CompletedProcess[str]:
    guard = ["-c", OFFLINE] if audit else []
    return subprocess.run(
        [sys.executable, "-I", "-B", *guard, examples / SCRIPT],
        cwd=home,
        env={"HOME": str(home), "PATH": ""},
        input=replies,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


def copy_examples(directory: Path) -> None:
    for file in (SCRIPT, REVIEW, CI, CASES):
        (directory / file).parent.mkdir(exist_ok=True)
        shutil.copyfile(EXAMPLES / file, directory / file)


@pytest.fixture
def ci_case_count() -> int:
    return len(json.loads((EXAMPLES / CASES).read_bytes()))


def test_review_separates_quote_matches_from_human_decisions(
    tmp_path: Path, ci_case_count: int
) -> None:
    replies = "accept\nreject\n1\n2\n3\n" + "1\n" * (ci_case_count - 3)

    result = rehearse(tmp_path, replies, audit=False)

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert not list(tmp_path.iterdir())
    text, ci = result.stdout.split("\nCI practice.")
    assert "synthetic recordings" in text
    assert "No runs, model calls, network traffic or server approvals" in text
    assert text.count("Recorded answer") == text.count("Exact match") == 2
    first, second, edited = text.split("Accept the topic for this request?")
    assert 'billing, quoting "charged twice"' in first
    assert "I was [charged twice] for delivery." in first
    assert "Your verdict      accept" in second
    assert "Topic check       match (expected billing, got billing)" in second
    assert "My order is [paid] for. The courier is three days late." in second
    assert "Your verdict      reject" in edited
    assert "Topic check       mismatch (expected delivery, got billing)" in edited
    assert 'quoting "refunded"' in edited
    assert "Quote absent. Stop at manual_source_verification" in edited
    absent = edited.split("Edited answer")[1]
    assert "Your verdict" not in absent
    assert "Topic check       match (expected billing, got billing)" in absent
    practice, footer = ci.split("\nTurn a miss into a test.")
    menu, *samples = practice.split("\nJob ")
    assert len(samples) == ci_case_count
    test, runner, package = samples[:3]
    assert "This graph has no quote check" in menu
    assert "3 Get the upstream log" in menu
    assert "Choose 3 for conflicting signals or insufficient evidence." in menu
    for sample, action, quote in (
        (test, "inspect_test", "AssertionError: expected 12, got 10"),
        (runner, "inspect_runner", "Runner lost connection before tests started"),
        (package, "get_upstream_log", "Upstream build failed"),
    ):
        log, feedback = sample.split("Next step?")
        assert quote in log
        assert "Expected action" not in log
        assert "A  " not in log
        assert "B  " not in log
        assert f"Your choice       {action}\nExpected action   {action}" in feedback
        assert f"Example quote     '{quote}'" in feedback
    assert "A  fail  inspect_runner (wrong action)" in test
    assert "'test_cart_total FAILED' (in log)" in test
    assert "B  pass  inspect_test (expected action)" in test
    assert "'expected 12, got 10' (in log)" in test
    assert "Change            fixed" in test
    assert "A  pass  inspect_runner (expected action)" in runner
    assert "B  fail  inspect_runner (expected action)" in runner
    assert "'Runner lost connection during tests' (absent from log)" in runner
    assert "Change            regressed" in runner
    assert "A  fail  inspect_test (wrong action)" in package
    assert "B  fail  inspect_runner (wrong action)" in package
    assert "'Runner lost connection' (absent from log)" in package
    assert "Change            still_failing" in package
    assert "Keep the first three cases in place." in footer
    assert "Copy one to the end of the array." in footer
    assert "kora eval compare checks the entire expected JSON" in footer
    assert "Nothing was approved or released" in footer
    assert "Rehearsal complete" in footer


def test_invalid_choices_retry_and_the_guide_never_overrides_input(
    tmp_path: Path, ci_case_count: int
) -> None:
    replies = "\nyes\nreject\naccept\n4\n3\n1\n2\n" + "1\n" * (ci_case_count - 3)

    result = rehearse(tmp_path, replies)

    assert result.returncode == 0, result.stderr
    review, *samples = result.stdout.split("\nJob ")
    assert len(samples) == ci_case_count
    assert result.stdout.count("Invalid choice. Try again or type q to quit.\n") == 3
    assert review.count("Your verdict") == 2
    assert "Your verdict      reject\nGuide             Accept." in review
    assert "Your verdict      accept\nGuide             Reject." in review
    assert (
        "Your choice       get_upstream_log\nExpected action   inspect_test"
        in samples[0]
    )
    assert not list(tmp_path.iterdir())


def test_only_literal_quotes_in_the_same_log_count(tmp_path: Path) -> None:
    copy_examples(tmp_path)
    params = {"job": "unit-tests", "log": "Café FAILED.\nAssertionError"}
    expected = {"next_action": "inspect_test", "quote": "Café FAILED"}
    cases = [
        {
            "params": params,
            "expected": expected,
            "A": {**expected, "quote": a},
            "B": {**expected, "quote": b},
        }
        for a, b in (
            ("Café", "FAILED.\nAssertionError"),
            ("unit-tests", "Failed"),
            ("Cafe\u0301", " FAILED. AssertionError"),
            (" Café", "AssertionError "),
        )
    ]
    (tmp_path / CASES).write_text(json.dumps(cases))

    result = rehearse(tmp_path, "accept\nreject\n2\n1\n1\n1\n", examples=tmp_path)

    assert result.returncode == 0, result.stderr
    _, valid, wrong_source, changed, padded = result.stdout.split("\nJob ")
    assert "Your choice       inspect_runner" in valid
    assert "Change            still_passing" in valid
    for sample in (wrong_source, changed, padded):
        assert sample.count("(absent from log)") == 2
        assert "Change            still_failing" in sample


def test_same_params_allow_different_reference_quotes(tmp_path: Path) -> None:
    copy_examples(tmp_path)
    params = {"job": "test", "log": "AssertionError in test_cart"}
    a = {"next_action": "inspect_test", "quote": "AssertionError"}
    b = {**a, "quote": "test_cart"}
    pair = {"params": params, "A": a, "B": b}
    cases = [{**pair, "expected": answer} for answer in (a, b)]
    (tmp_path / CASES).write_text(json.dumps(cases))

    result = rehearse(tmp_path, "accept\nreject\n1\n1\n", examples=tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Example quote     'AssertionError'" in result.stdout
    assert "Example quote     'test_cart'" in result.stdout
    assert result.stdout.count("Change            still_passing") == 2


def test_conflicting_reference_actions_stop_before_display(tmp_path: Path) -> None:
    copy_examples(tmp_path)
    params = {"job": "test", "log": "private log"}
    a = {"next_action": "inspect_runner", "quote": "private"}
    b = {**a, "next_action": "inspect_test"}
    case = {"params": params, "expected": b, "A": a, "B": b}
    cases = [
        case,
        {**case, "params": {**params, "job": "other"}, "expected": a},
        {**case, "params": {**params, "log": "other private log"}, "expected": a},
        {**case, "params": {"log": "private log", "job": "test"}, "expected": a},
    ]
    (tmp_path / CASES).write_text(json.dumps(cases))

    result = rehearse(tmp_path, "accept\nreject\n1\n2\n2\n1\n", examples=tmp_path)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == (
        "CI case 4.expected.next_action conflicts with case 1 for the same params.\n"
    )


@pytest.mark.parametrize(
    ("prefix", "prompt", "hidden"),
    [
        ("", "Accept the topic", "Your verdict"),
        ("accept\nreject\n", "Next step?", "Expected action"),
    ],
)
@pytest.mark.parametrize("quit_input", ["", "q\n"])
def test_cancel_leaves_the_question_unanswered(
    tmp_path: Path, prefix: str, prompt: str, hidden: str, quit_input: str
) -> None:
    replies = prefix + quit_input

    result = rehearse(tmp_path, replies)

    assert result.returncode == 130
    assert "cancelled" in result.stderr
    assert prompt in result.stdout
    assert hidden not in result.stdout
    assert "inspect_test" not in result.stdout
    assert "inspect_runner" not in result.stdout
    assert "Rehearsal complete" not in result.stdout
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("path", "before", "after", "error"),
    [
        (SCRIPT, '"charged twice"', '"   "', "Invalid quote evidence"),
        (
            REVIEW,
            "CheckRule.QUOTE_IN_INPUT",
            "CheckRule.QUOTE_IN_INPUT_V2",
            "Cannot compile",
        ),
        (CI, "max_length=4096", "max_length=8", "failed the compiled schema check"),
        (CI, "max_length=160", "max_length=8", "failed the compiled schema check"),
    ],
)
def test_bad_evidence_or_graph_stops_before_a_decision(
    tmp_path: Path, path: Path, before: str, after: str, error: str
) -> None:
    copy_examples(tmp_path)
    target = tmp_path / path
    source = target.read_text()
    assert source.count(before) == 1
    target.write_text(source.replace(before, after))

    result = rehearse(tmp_path, "accept\n", examples=tmp_path)

    assert result.returncode == 1
    assert error in result.stderr
    assert "Traceback" not in result.stderr
    assert "Accept the topic" not in result.stdout
    assert "Your verdict" not in result.stdout


@pytest.mark.parametrize("damage", ["empty", "truncated", "duplicate A"])
def test_invalid_cases_json_stops_before_display(tmp_path: Path, damage: str) -> None:
    copy_examples(tmp_path)
    path = tmp_path / CASES
    data = path.read_text()
    if damage == "empty":
        data = ""
    elif damage == "truncated":
        data = data.rstrip()[:-1]
    else:
        data = data.replace('"A":', '"A": "private", "A":', 1)
    path.write_text(data)

    result = rehearse(tmp_path, "accept\n", examples=tmp_path)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == (
        "Invalid cases.json. Provide a nonempty JSON array with unique object keys.\n"
    )


@pytest.mark.parametrize(
    ("side", "field", "value"),
    [
        ("params", None, None),
        pytest.param("params", "log", "private".ljust(4097, "x"), id="long-log"),
        ("expected", None, None),
        ("A", None, None),
        ("B", None, None),
        ("expected", "quote", "private but absent"),
        ("A", "extra", "private"),
        pytest.param("B", "quote", "private".ljust(161, "x"), id="long-quote"),
        ("A", "next_action", True),
        ("B", "next_action", 1),
        ("A", "quote", "  "),
        ("B", "quote", ""),
    ],
)
def test_invalid_pair_stops_before_display(
    tmp_path: Path, side: str, field: str | None, value: str | int | None
) -> None:
    copy_examples(tmp_path)
    params: JsonObject = {"job": "test", "log": "private log"}
    answer: JsonObject = {"next_action": "inspect_test", "quote": "private"}
    case = {"params": params, "expected": answer, "A": answer, "B": answer}
    broken = case.copy()
    if field is None:
        del broken[side]
    else:
        broken[side] = {**case[side], field: value}
    (tmp_path / CASES).write_text(json.dumps([case, broken]))

    result = rehearse(tmp_path, "accept\nreject\n1\n", examples=tmp_path)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith(f"CI case 2.{side}")
    assert "private" not in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("field", "declaration", "value", "error"),
    [
        ("job", 'str = "default"', None, "params.job must be nonblank text."),
        ("log", "int", 1, "params.log must be nonblank text."),
        ("quote", 'str = "default"', None, "expected.quote must be nonblank text."),
        (
            "next_action",
            "str",
            "unsafe\x1b[2J",
            "expected.next_action must be a menu action.",
        ),
    ],
)
def test_schema_valid_cases_must_fit_the_exercise_before_prompting(
    tmp_path: Path, field: str, declaration: str, value: str | int | None, error: str
) -> None:
    copy_examples(tmp_path)
    graph = tmp_path / CI
    graph.write_text(
        re.sub(rf"    {field}: .*", f"    {field}: {declaration}", graph.read_text())
    )
    params: dict[str, str | int] = {"job": "test", "log": "failed"}
    expected: dict[str, str | int] = {"next_action": "inspect_test", "quote": "failed"}
    fields = params if field in params else expected
    if value is None:
        del fields[field]
    else:
        fields[field] = value
    recording = {"next_action": "inspect_test", "quote": "failed"}
    cases = [{"params": params, "expected": expected, "A": recording, "B": recording}]
    (tmp_path / CASES).write_text(json.dumps(cases))

    result = rehearse(tmp_path, "accept\nreject\n1\n2\n3\n", examples=tmp_path)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == f"CI case 1.{error}\n"


@pytest.mark.asyncio
async def test_installed_compiler_accepts_ci_template() -> None:
    command = ["compile", str(EXAMPLES / CI), "--format", "json"]

    result = await kora(command, {})

    assert result.code == 0, result.stderr
    graph = GraphDocument.model_validate_json(result.stdout).graph
    assert graph.id == "ci_decision"
    assert graph.nodes.keys() == {"triage"}
