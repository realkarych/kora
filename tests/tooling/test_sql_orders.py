import json
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from examples.sql_orders.compare import (
    MAX_SELECT_BYTES,
    Comparison,
    Query,
    Scan,
    benchmark,
    benchmark_payload,
    comparison_payload,
    evaluate,
    report,
    report_json,
    select_report,
    select_winner,
)

SCRIPT = Path(__file__).resolve().parents[2] / "examples/sql_orders/compare.py"


def test_nightly_orders_use_measured_payloads_and_all_rows() -> None:
    original, join, filtered = benchmark()

    checks, winner = evaluate(original, [join, filtered])

    assert original.snapshot == join.snapshot == filtered.snapshot
    assert len(original.rows) == 67
    assert [s.bytes_read for s in (original, join, filtered)] == [100, 54, 72]
    assert Counter(original.rows) - Counter(join.rows) == {
        (None, 2): 8,
        (None, 4): 5,
    }
    assert Counter(filtered.rows) == Counter(original.rows)
    assert checks == [Comparison(join, 13, 0, False), Comparison(filtered, 0, 0, True)]
    assert winner is filtered


def test_same_size_and_distinct_values_can_hide_changed_multiplicity() -> None:
    first, second = ("North", 2), ("South", 3)
    original = Scan(Query.ORIGINAL, "sample", 100, (first, first, second))
    changed = Scan(Query.NEW_JOIN, "sample", 1, (first, second, second))

    checks, winner = evaluate(original, [changed])

    assert checks == [Comparison(changed, 1, 1, False)]
    assert winner is None


def test_reordered_results_at_exact_twenty_percent_savings_qualify() -> None:
    original, _, filtered = benchmark()
    unit = 2**55
    baseline = replace(original, bytes_read=5 * unit)
    boundary = replace(filtered, bytes_read=4 * unit, rows=filtered.rows[::-1])
    almost = replace(boundary, bytes_read=boundary.bytes_read + 1)

    at_threshold = evaluate(baseline, [boundary])
    below_threshold = evaluate(baseline, [almost])

    assert at_threshold == ([Comparison(boundary, 0, 0, True)], boundary)
    assert below_threshold == ([Comparison(almost, 0, 0, False)], None)


def test_selection_minimizes_bytes_then_sql_digest_in_either_order() -> None:
    original, _, filtered = benchmark()
    smaller = replace(filtered, query=Query.NEW_JOIN, bytes_read=70)
    tied = replace(smaller, bytes_read=filtered.bytes_read)
    first = min((tied, filtered), key=lambda s: sha256(s.query.value.encode()).digest())

    _, winner = evaluate(original, [filtered, smaller])
    _, forward = evaluate(original, [filtered, tied])
    _, reverse = evaluate(original, [tied, filtered])
    empty = evaluate(original, [])

    assert winner is smaller
    assert forward is reverse is first
    assert empty == ([], None)


@pytest.mark.parametrize("invalid", [0, -1, True])
def test_invalid_measurements_prevent_a_decision(invalid: int) -> None:
    original, _, filtered = benchmark()
    no_baseline = replace(original, bytes_read=invalid)
    no_candidate = replace(filtered, bytes_read=invalid)

    with pytest.raises(ValueError, match="Missing scan measurement"):
        evaluate(no_baseline, [filtered])
    with pytest.raises(ValueError, match="Missing scan measurement"):
        evaluate(original, [no_candidate])


def test_unrelated_and_missing_sources_prevent_a_decision() -> None:
    original, _, filtered = benchmark()
    unrelated = replace(filtered, snapshot="other")
    absent = replace(original, snapshot="")

    with pytest.raises(ValueError, match="Unrelated scan"):
        evaluate(original, [filtered, unrelated])
    with pytest.raises(ValueError, match="Missing baseline"):
        evaluate(absent, [filtered])


@pytest.mark.parametrize(
    "sql",
    [b"", Query.ORIGINAL.value.encode(), b"SELECT 'private'"],
    ids=["missing", "baseline", "unknown"],
)
def test_patch_requires_one_of_the_two_exact_queries(
    sql: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    status = report(sql)
    output = capsys.readouterr()

    assert status == 2
    assert output.out == ""
    assert output.err == "Order benchmark failed.\n"


def test_standalone_check_is_reproducible_and_accepts_no_external_sql(
    tmp_path: Path,
) -> None:
    command = [sys.executable, "-I", "-Werror", str(SCRIPT)]

    def invoke(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*command, *args],
            cwd=tmp_path,
            env={},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    first = invoke()
    repeated = invoke()
    refused = invoke("SELECT 1")

    assert first.returncode == repeated.returncode == 0
    assert first.stderr == repeated.stderr == ""
    assert first.stdout == repeated.stdout
    assert first.stdout.startswith("Snapshot SHA-256 " + benchmark()[0].snapshot)
    for query in Query:
        revision = sha256(query.value.encode()).hexdigest()
        assert f"{query.name} SQL SHA-256 {revision}\n" in first.stdout
    lines = first.stdout.splitlines()
    assert lines[-3].split() == ["NEW_JOIN", "54", "54", "13", "0", "Reject"]
    assert lines[-2].split() == ["EARLIER_FILTER", "72", "67", "0", "0", "Eligible"]
    assert lines[-1] == "Review EARLIER_FILTER"
    assert refused.returncode == 2
    assert refused.stdout == ""
    assert refused.stderr == "This example accepts no arguments.\n"
    assert not list(tmp_path.iterdir())


def test_json_mode_and_select_cli_are_deterministic(tmp_path: Path) -> None:
    command = [sys.executable, "-I", "-Werror", str(SCRIPT)]
    baseline, join, filtered = benchmark()
    checks, winner = evaluate(baseline, [join, filtered])
    expected = benchmark_payload(baseline, checks, winner)

    first = subprocess.run(
        [*command, "--json"],
        cwd=tmp_path,
        env={},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    repeated = subprocess.run(
        [*command, "--json"],
        cwd=tmp_path,
        env={},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    selected = subprocess.run(
        [*command, "--select"],
        cwd=tmp_path,
        env={},
        input=json.dumps(expected["candidates"]),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    empty_selected = subprocess.run(
        [*command, "--select"],
        cwd=tmp_path,
        env={},
        input=json.dumps([expected["candidates"][0]]),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert first.returncode == repeated.returncode == 0
    assert first.stderr == repeated.stderr == ""
    assert first.stdout == repeated.stdout
    assert json.loads(first.stdout) == expected
    assert [c["bytes_read"] for c in expected["candidates"]] == [54, 72]
    assert expected["baseline"]["bytes_read"] == 100
    assert expected["winner"] is not None
    assert expected["winner"]["query"] == "EARLIER_FILTER"
    assert selected.returncode == 0
    assert selected.stderr == ""
    assert json.loads(selected.stdout) == {
        "candidates": expected["candidates"],
        "winner": expected["winner"],
    }
    assert empty_selected.returncode == 1
    assert empty_selected.stderr == ""
    assert json.loads(empty_selected.stdout)["winner"] is None


def test_report_json_single_candidate_outcomes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rejected = report_json(Query.NEW_JOIN.value.encode())
    rejected_out = capsys.readouterr()
    accepted = report_json(Query.EARLIER_FILTER.value.encode())
    accepted_out = capsys.readouterr()
    invalid = report_json(b"SELECT 1")
    invalid_out = capsys.readouterr()

    assert rejected == 1
    assert rejected_out.err == ""
    assert json.loads(rejected_out.out)["winner"] is None
    assert accepted == 0
    assert accepted_out.err == ""
    assert json.loads(accepted_out.out)["winner"]["query"] == "EARLIER_FILTER"
    assert invalid == 2
    assert invalid_out.out == ""
    assert invalid_out.err == "Order benchmark failed.\n"


def test_select_winner_tie_breaking_duplicates_and_empty() -> None:
    original, _, filtered = benchmark()
    first_check = Comparison(replace(filtered, bytes_read=70), 0, 0, True)
    second_check = Comparison(
        replace(filtered, query=Query.NEW_JOIN, bytes_read=70), 0, 0, True
    )
    first = comparison_payload(original, first_check)
    second = comparison_payload(original, second_check)
    expected = min((first, second), key=lambda r: (r["bytes_read"], r["revision"]))
    smaller = {**second, "bytes_read": 60}
    name_tie_a = {**first, "query": "ALPHA"}
    name_tie_b = {**first, "query": "BETA"}

    forward = select_winner([first, second])
    reverse = select_winner([second, first])
    by_bytes = select_winner([first, smaller])
    by_name = select_winner([name_tie_b, name_tie_a])
    duplicate = select_winner([first, dict(first)])
    empty = select_winner([])

    assert forward == reverse == expected
    assert by_bytes == smaller
    assert by_name == name_tie_a
    assert duplicate == first
    assert empty is None


@pytest.mark.parametrize(
    ("updates", "remove", "message"),
    [
        ({"extra_field": 1}, None, "Unexpected candidate result fields"),
        ({}, "rows", "Unexpected candidate result fields"),
        ({"snapshot": "short"}, None, "Invalid snapshot"),
        ({"revision": "A" * 64}, None, "Invalid revision"),
        ({"query": "ORIGINAL"}, None, "Invalid candidate query"),
        ({"query": "bad name"}, None, "Invalid candidate query"),
        ({"bytes_read": True}, None, "Invalid bytes_read"),
        ({"baseline_bytes_read": 0}, None, "Invalid baseline_bytes_read"),
        ({"rows": -1}, None, "Invalid rows"),
        ({"missing": False}, None, "Invalid missing"),
        ({"extra": -2}, None, "Invalid extra"),
        ({"qualifies": 1}, None, "Invalid qualification flag"),
        ({"missing": 1, "qualifies": True}, None, "Inconsistent qualification"),
        ({"bytes_read": 81, "qualifies": True}, None, "Inconsistent qualification"),
        ({"qualifies": False}, None, "Inconsistent qualification"),
    ],
)
def test_select_winner_rejects_invalid_candidate_records(
    updates: dict[str, object], remove: str | None, message: str
) -> None:
    original, _, filtered = benchmark()
    bad: dict[str, object] = dict(
        comparison_payload(original, Comparison(filtered, 0, 0, True))
    )
    if remove is not None:
        bad.pop(remove)
    bad.update(updates)

    with pytest.raises(ValueError, match=message):
        select_winner([bad])


def test_select_winner_rejects_inconsistent_baselines_and_conflicts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    original, _, filtered = benchmark()
    valid = comparison_payload(original, Comparison(filtered, 0, 0, True))
    other_snapshot = {**valid, "snapshot": "0" * 64}
    other_baseline = {**valid, "baseline_bytes_read": 101}
    conflict = {**valid, "bytes_read": 70}

    with pytest.raises(ValueError, match="Inconsistent baseline"):
        select_winner([valid, other_snapshot])
    with pytest.raises(ValueError, match="Inconsistent baseline"):
        select_winner([valid, other_baseline])
    with pytest.raises(ValueError, match="Conflicting candidate result"):
        select_winner([valid, conflict])
    with pytest.raises(ValueError, match="Candidate results must be a sequence"):
        select_winner("[]")
    status = select_report(json.dumps([valid, other_snapshot]).encode())
    output = capsys.readouterr()

    assert status == 2
    assert output.out == ""
    assert output.err == (
        "Order winner selection failed. Candidates use different snapshots.\n"
    )


@pytest.mark.parametrize(
    "raw",
    [
        b"not-json",
        b"{}",
        b"\xff",
        b'[{"a":1,"a":2}]',
        b"[NaN]",
        b"[" * 10000 + b"]" * 10000,
        b"[" + b" " * MAX_SELECT_BYTES + b"]",
    ],
)
def test_select_report_refuses_malformed_or_oversized_inputs(
    raw: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    status = select_report(raw)
    output = capsys.readouterr()

    assert status == 2
    assert output.out == ""
    assert output.err == "Order winner selection failed.\n"
