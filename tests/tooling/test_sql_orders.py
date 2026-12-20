import subprocess
import sys
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from examples.sql_orders.compare import (
    Comparison,
    Query,
    Scan,
    benchmark,
    evaluate,
    report,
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
