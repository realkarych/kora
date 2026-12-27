import csv
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TypedDict

import pytest

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "outcomes"
CUTOFF = "2026-01-22T00:00:00Z"


@pytest.fixture
def journal(tmp_path: Path) -> Path:
    return shutil.copytree(EXAMPLE / "sample", tmp_path / "pilot")


def run_report(
    directory: Path, cutoff: str = CUTOFF
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", EXAMPLE / "report.py", directory, cutoff],
        cwd=directory,
        env={"PATH": ""},
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


class Report(TypedDict):
    source: str
    as_of: str
    benefit_blocked: bool
    concerns: list[str]
    kora: dict[str, object]
    usual: dict[str, object]
    tasks: dict[str, dict[str, object]]


def snapshot(directory: Path) -> Report:
    result = run_report(directory)
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    parsed: Report = json.loads(result.stdout)
    return parsed


def clear_observation(row: dict[str, str]) -> None:
    row.update(
        ci_through="", stress_passed_at="", returned_at="", fix_intact="", regression=""
    )


def read(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as source:
        return list(csv.DictReader(source))


def save(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as target:
        writer = csv.DictWriter(target, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def test_sample_counts_each_task_once_including_replacement_and_squash(
    journal: Path,
) -> None:
    before = {file: file.read_bytes() for file in journal.iterdir()}

    report = snapshot(journal)
    kora, usual = report["kora"], report["usual"]

    assert report["source"] == "synthetic_exercise"
    assert report["as_of"] == CUTOFF
    assert kora["assigned"] == usual["assigned"] == 12
    assert kora["accepted"] == usual["accepted"] == 9
    assert kora["resolved"] == 8
    assert usual["resolved"] == 9
    assert kora["returned"] == kora["regressions"] == 1
    assert usual["regressions"] == 0
    assert kora["known_minutes"] == 120 + 60 + 12 * 40 + 30 + 20 + 10
    assert kora["minutes_per_accepted"] == 80
    assert usual["minutes_per_accepted"] == 100
    assert kora["attempts"] == 14
    assert kora["runs"] == 13
    assert kora["known_usd"] == "42.00"
    assert kora["usd_complete"] is False
    assert kora["within_budget"] is None
    assert kora["comparison_blocked"] is True
    assert usual["within_budget"] is True
    assert {file: file.read_bytes() for file in journal.iterdir()} == before


def test_unmarked_worksheet_does_not_claim_verified_provenance(journal: Path) -> None:
    (journal / "SYNTHETIC.md").unlink()

    report = snapshot(journal)

    assert report["source"] == "unverified_worksheet"
    assert report["benefit_blocked"] is True


def test_blank_template_cannot_claim_zero_effort(tmp_path: Path) -> None:
    template = shutil.copytree(EXAMPLE / "template", tmp_path / "pilot")

    result = run_report(template)

    assert result.returncode == 2
    assert not result.stdout


def test_no_accepted_keeps_costs_without_a_ratio(journal: Path) -> None:
    path = journal / "tasks.csv"
    tasks = read(path)
    for row in tasks:
        if row["group"] == "kora" and row["head"]:
            clear_observation(row)
            row["verified"] = "f" * 40
    save(path, tasks)

    report = snapshot(journal)["kora"]

    assert report["accepted"] == report["acceptance_unknown"] == 0
    assert report["known_minutes"] == 720
    assert report["known_usd"] == "42.00"
    assert report["minutes_per_accepted"] is None
    assert report["comparison_blocked"] is True


def test_missing_last_second_of_ci_keeps_acceptance_and_blocks_quality(
    journal: Path,
) -> None:
    path = journal / "tasks.csv"
    tasks = read(path)
    tasks[1]["ci_through"] = "2026-01-21T23:59:59Z"
    save(path, tasks)

    report = snapshot(journal)["usual"]

    assert report["accepted"] == 9
    assert report["resolved"] == 8
    assert report["quality_unknown"] == 1
    assert report["comparison_blocked"] is True


def test_return_does_not_prove_regression(journal: Path) -> None:
    path = journal / "tasks.csv"
    tasks = read(path)
    tasks[0]["regression"] = ""
    save(path, tasks)

    report = snapshot(journal)["kora"]

    assert report["returned"] == 1
    assert report["regressions"] == 0
    assert report["quality_unknown"] == 1


@pytest.mark.parametrize("column", ["verified", "rework_min", "work_min"])
def test_incomplete_effort_or_acceptance_suppresses_ratio(
    journal: Path, column: str
) -> None:
    path = journal / "tasks.csv"
    tasks = read(path)
    if column == "verified":
        clear_observation(tasks[1])
    tasks[1][column] = ""
    save(path, tasks)

    report = snapshot(journal)["usual"]

    assert report["minutes_per_accepted"] is None
    assert report["comparison_blocked"] is True
    assert report["acceptance_unknown"] == int(column == "verified")


def test_late_price_replaces_partial_subtotal_without_adding_a_run(
    journal: Path,
) -> None:
    path = journal / "runs.csv"
    records = read(path)
    for row in records:
        if row["coverage"] != "complete":
            row.update(known_usd="5.01", coverage="complete")
    save(path, records[::-1])

    report = snapshot(journal)["kora"]

    assert report["runs"] == 13
    assert report["known_usd"] == "50.02"
    assert report["usd_complete"] is True
    assert report["within_budget"] is False
    assert report["comparison_blocked"] is True


@pytest.mark.parametrize(
    ("file", "change"),
    [
        ("tasks", {"task": "issue102"}),
        ("tasks", {"pair": "2"}),
        ("tasks", {"followups": "302"}),
        ("tasks", {"work_min": "-1"}),
        ("tasks", {"rework_min": "-1"}),
        ("tasks", {"run_count": "1"}),
        ("tasks", {"attempt_count": "2"}),
        ("tasks", {"verified": "none"}),
        ("tasks", {"merge_sha": "0" * 40}),
        ("tasks", {"merged": "none"}),
        ("tasks", {"merged": "2026-01-08T00:00:01Z"}),
        ("tasks", {"assigned": "2026-01-22T00:00:01Z"}),
        ("tasks", {"stress_passed_at": "2026-01-08T00:00:00Z"}),
        ("tasks", {"returned_at": "2026-01-07T23:59:59Z"}),
        ("tasks", {"ci_through": "2026-01-07T23:59:59Z"}),
        ("tasks", {"regression": "maybe"}),
        ("tasks", {"ci_through": "2026-01-22T00:00:01Z"}),
        ("tasks", {"merged": "2025-12-31T23:59:59Z"}),
        ("runs", {"task": "orphan"}),
        ("runs", {"attempts": "att_retry"}),
        ("runs", {"run": "run_retry"}),
        ("runs", {"known_usd": "NaN"}),
        ("runs", {"known_usd": "-5"}),
        ("runs", {"known_usd": ""}),
        ("runs", {"coverage": "unknown", "known_usd": "0"}),
        ("runs", {"attempts": ""}),
        ("groups", {"maintenance_min": "-1"}),
        ("groups", {"budget_usd": "-1"}),
        ("groups", {"setup_min": "private-value"}),
    ],
)
def test_invalid_journal_fails_without_echoing_input(
    journal: Path, file: str, change: dict[str, str]
) -> None:
    path = journal / f"{file}.csv"
    records = read(path)
    records[0].update(change)
    save(path, records)

    result = run_report(journal)

    assert result.returncode == 2
    assert not result.stdout
    assert path.name in result.stderr
    assert "private-value" not in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("file", ["tasks", "groups", "runs"])
def test_lost_record_cannot_shrink_the_denominator_or_spend(
    journal: Path, file: str
) -> None:
    path = journal / f"{file}.csv"
    save(path, read(path)[1:])

    result = run_report(journal)

    assert result.returncode == 2
    assert not result.stdout


def test_private_template_supports_a_pilot_without_any_run(tmp_path: Path) -> None:
    directory = shutil.copytree(EXAMPLE / "template", tmp_path / "private")
    groups = read(directory / "groups.csv")
    for group in groups:
        group.update(setup_min="0", maintenance_min="0", budget_usd="0")
    save(directory / "groups.csv", groups)
    tasks = read(directory / "tasks.csv")
    for index, task in enumerate(tasks):
        task.update(
            task=f"case{index}",
            assigned="2026-01-01T00:00:00Z",
            work_min="4",
            rework_min="0",
            run_count="0",
            attempt_count="0",
            merged="none",
        )
    save(directory / "tasks.csv", tasks)

    report = snapshot(directory)["kora"]

    assert report["accepted"] == report["attempts"] == 0
    assert report["known_minutes"] == 48
    assert report["minutes_per_accepted"] is None
    assert report["known_usd"] == "0"
    assert report["within_budget"] is True
    assert report["comparison_blocked"] is True


def test_open_followup_period_keeps_early_return_and_blocks_comparison(
    journal: Path,
) -> None:
    path = journal / "tasks.csv"
    tasks = read(path)
    tasks[0].update(ci_through="2026-01-10T00:00:00Z", regression="")
    tasks[2].update(assigned="2026-01-01T00:00:01Z")
    save(path, tasks)

    report = snapshot(journal)["kora"]

    assert report["returned"] == 1
    assert report["quality_unknown"] == 1
    assert report["time_complete"] is False
    assert report["minutes_per_accepted"] is None


def test_unsettled_zero_does_not_prove_budget(
    journal: Path,
) -> None:
    path = journal / "runs.csv"
    records = read(path)
    records.append(
        dict(
            task="issue116",
            run="run_pending",
            attempts="",
            known_usd="0",
            coverage="partial",
        )
    )
    save(path, records)
    tasks = read(journal / "tasks.csv")
    tasks[7]["run_count"] = "1"
    save(journal / "tasks.csv", tasks)

    report = snapshot(journal)["usual"]

    assert report["runs"] == 4
    assert report["known_usd"] == "30"
    assert report["within_budget"] is None
    assert report["comparison_blocked"] is True


def test_task_cost_includes_different_attempts_and_rejected_work(journal: Path) -> None:
    path = journal / "runs.csv"
    rows = read(path)
    save(path, rows[::-1])

    tasks = snapshot(journal)["tasks"]

    assert tasks["issue101"]["runs"] == 2
    assert tasks["issue101"]["attempts"] == 3
    assert tasks["issue101"]["known_usd"] == "4.00"
    assert tasks["issue101"]["known_minutes"] == 70
    assert tasks["issue101"]["accepted"] is True
    assert tasks["issue101"]["resolved"] is False
    assert tasks["issue102"]["seconds_to_confirmation"] == 21 * 86400
    assert tasks["issue110"]["accepted"] is False
    assert tasks["issue110"]["known_usd"] == "4"
    assert tasks["issue111"]["accepted"] is False
    assert tasks["issue111"]["known_usd"] == "2"
    assert tasks["issue111"]["usd_complete"] is False
    assert tasks["issue112"]["known_usd"] is None
    assert tasks["issue116"]["known_usd"] == "0"
    assert tasks["issue116"]["usd_complete"] is True


def test_no_merge_at_seven_days_differs_from_pending_or_missing(journal: Path) -> None:
    path = journal / "tasks.csv"
    tasks = read(path)
    tasks[-2]["assigned"] = "2026-01-15T00:00:01Z"
    tasks[-1]["assigned"] = "2026-01-15T00:00:00Z"
    tasks[3]["merged"] = ""
    for key in ("merged_pr", "merge_sha", "verified", "head"):
        tasks[3][key] = ""
    clear_observation(tasks[3])
    save(path, tasks)

    details = snapshot(journal)["tasks"]

    assert details["issue112"]["accepted"] is None
    assert details["issue124"]["accepted"] is False
    assert details["issue114"]["accepted"] is None


def test_full_observation_requires_positive_evidence_for_resolution(
    journal: Path,
) -> None:
    path = journal / "tasks.csv"
    tasks = read(path)
    tasks[1]["stress_passed_at"] = ""
    tasks[3]["fix_intact"] = "no"
    tasks[5]["returned_at"] = ""
    tasks[7]["stress_passed_at"] = "none"
    tasks[9].update(stress_passed_at=CUTOFF, regression="yes")
    tasks[11]["returned_at"] = CUTOFF
    save(path, tasks)

    report = snapshot(journal)
    details, usual = report["tasks"], report["usual"]

    assert details["issue113"]["resolved"] is None
    assert details["issue114"]["resolved"] is False
    assert details["issue115"]["resolved"] is None
    assert details["issue116"]["resolved"] is False
    assert details["issue117"]["resolved"] is True
    assert details["issue118"]["resolved"] is False
    assert usual["quality_unknown"] == 2
    assert usual["resolved_by_week"] == {"2026-W04": 4}
    assert usual["regressions"] == usual["returned"] == 1
    assert usual["comparison_blocked"] is True


@pytest.mark.parametrize("field", ["stress_passed_at", "returned_at"])
def test_late_evidence_cannot_change_closed_window(journal: Path, field: str) -> None:
    path = journal / "tasks.csv"
    tasks = read(path)
    tasks[0][field] = "2026-01-22T00:00:01Z"
    save(path, tasks)

    result = run_report(journal, "2026-01-23T00:00:00Z")

    assert result.returncode == 2
    assert not result.stdout


@pytest.mark.parametrize("field", ["run_count", "attempt_count"])
def test_missing_inventory_is_not_a_confirmed_zero(journal: Path, field: str) -> None:
    path = journal / "tasks.csv"
    tasks = read(path)
    tasks[-1][field] = ""
    save(path, tasks)

    report = snapshot(journal)["usual"]

    assert report["usd_complete"] is False
    assert report["within_budget"] is None
    assert report["comparison_blocked"] is True


@pytest.mark.parametrize("column", ["budget_usd", "maintenance_min", "setup_min"])
def test_missing_group_terms_block_comparison(journal: Path, column: str) -> None:
    path = journal / "groups.csv"
    records = read(path)
    records[1][column] = ""
    save(path, records)

    report = snapshot(journal)["usual"]

    assert report["comparison_blocked"] is True
    assert (report["minutes_per_accepted"] is None) == (column != "budget_usd")


def test_faster_work_with_worse_quality_still_blocks_benefit(journal: Path) -> None:
    path = journal / "runs.csv"
    records = read(path)
    for record in records:
        if record["coverage"] != "complete":
            record.update(coverage="complete", known_usd="5")
    save(path, records)

    report = snapshot(journal)

    assert report["kora"]["within_budget"] is True
    assert report["kora"]["known_usd"] == "50.00"
    assert report["kora"]["comparison_blocked"] is False
    assert report["benefit_blocked"] is True
    assert set(report["concerns"]) == {
        "fewer resolved tasks",
        "higher regression rate",
        "higher recurrence rate",
    }


@pytest.mark.parametrize(
    ("maintenance", "blocked"), [("239", False), ("240", True), ("241", True)]
)
def test_maintenance_can_consume_all_savings_at_equal_quality(
    journal: Path, maintenance: str, blocked: bool
) -> None:
    groups = read(journal / "groups.csv")
    groups[0]["maintenance_min"] = maintenance
    save(journal / "groups.csv", groups)
    tasks = read(journal / "tasks.csv")
    tasks[0].update(returned_at="none", fix_intact="yes", regression="no")
    save(journal / "tasks.csv", tasks)
    runs = read(journal / "runs.csv")
    for row in runs:
        if row["coverage"] != "complete":
            row.update(known_usd="3", coverage="complete")
    save(journal / "runs.csv", runs)

    report = snapshot(journal)

    assert report["kora"]["accepted"] == report["usual"]["accepted"] == 9
    assert report["kora"]["resolved"] == report["usual"]["resolved"] == 9
    assert report["benefit_blocked"] is blocked
    assert bool(report["concerns"]) is blocked


def test_extra_acceptance_without_a_durable_fix_blocks_benefit(journal: Path) -> None:
    tasks = read(journal / "tasks.csv")
    tasks[0].update(returned_at="none", fix_intact="yes", regression="no")
    late = next(task for task in tasks if task["task"] == "issue110")
    late.update(
        merged=tasks[0]["merged"],
        ci_through=CUTOFF,
        stress_passed_at="none",
        returned_at="none",
        fix_intact="yes",
        regression="no",
    )
    save(journal / "tasks.csv", tasks)
    runs = read(journal / "runs.csv")
    for row in runs:
        if row["coverage"] != "complete":
            row.update(known_usd="3", coverage="complete")
    save(journal / "runs.csv", runs)

    report = snapshot(journal)

    assert report["kora"]["accepted"] == 10
    assert report["usual"]["accepted"] == 9
    assert report["kora"]["resolved"] == report["usual"]["resolved"] == 9
    assert report["concerns"] == ["lower resolution rate among accepted tasks"]
    assert report["benefit_blocked"] is True


def test_row_order_cannot_change_the_report(journal: Path) -> None:
    original = snapshot(journal)
    for path in journal.glob("*.csv"):
        save(path, read(path)[::-1])

    reordered = snapshot(journal)

    assert reordered == original
