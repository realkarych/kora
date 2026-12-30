import argparse
import csv
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from decimal import localcontext
from pathlib import Path
from typing import Literal

from examples.outcomes.report import (
    GROUPS,
    PAIRS,
    TASKS,
    Evidence,
    Group,
    Invalid,
    Usage,
    concerns,
    count,
    instant,
    read_usage,
    register,
    require,
    rows,
    usd,
)

Stage = Literal["calibration", "pilot"]
CLASSES = ("ci_triage", "contract_fix")
HEADER = TASKS + ",class,review_min,rejected_min,post_merge_rework_min"


@dataclass
class Arm:
    group: Group
    post_merge_rework: int = 0
    recurrence_unknown: int = 0

    def record(
        self, row: dict[str, str], usage: Usage, evidence: Evidence, cutoff: datetime
    ) -> dict[str, object]:
        prior = self.group.minutes
        result = self.group.record(row, usage, evidence, cutoff)
        self.group.charge(row["review_min"], row["rejected_min"])
        rework = self.group.charge(row["post_merge_rework_min"], "0")
        require(not rework or result["accepted"] is True, "rework without acceptance")
        self.post_merge_rework += rework
        self.recurrence_unknown += (
            result["accepted"] is True and result["returned"] is None
        )
        return {
            **result,
            "class": row["class"],
            "known_minutes": self.group.minutes - prior,
            "time_complete": bool(
                result["time_complete"]
                and row["review_min"]
                and row["rejected_min"]
                and row["post_merge_rework_min"]
            ),
        }

    def summary(self, pairs: int) -> dict[str, object]:
        group = self.group
        assessed = group.accepted - self.recurrence_unknown
        return {
            **group.summary(),
            "assigned": pairs,
            "acceptance_rate": None
            if group.acceptance_unknown
            else group.accepted / pairs,
            "recurrence_assessed": assessed,
            "recurrence_rate": group.returned / assessed if assessed else None,
            "known_post_merge_rework_min": self.post_merge_rework,
            "total_usd": str(group.usage.subtotal) if group.usage.complete else None,
        }


def evaluate(
    directory: Path,
    stage: Stage,
    cutoff: datetime,
    *,
    terminal_costs: Path | None = None,
) -> dict[str, object]:
    arms: dict[str, Arm] = {}
    with rows(
        directory / "groups.csv", "group,setup_min,maintenance_min,budget_usd"
    ) as records:
        for row in records:
            name = row["group"]
            require(name in GROUPS and name not in arms, "invalid group")
            group = Group(usd(row["budget_usd"]) if row["budget_usd"] else None)
            group.charge(row["setup_min"], row["maintenance_min"])
            arms[name] = Arm(group)
    require(len(arms) == 2, "expected both groups")

    assigned: dict[str, datetime] = {}
    inventory = directory / "runs.csv"
    before = inventory.stat() if terminal_costs is not None else None
    usage = read_usage(directory)
    evidence = Evidence()
    seen: set[str] = set()
    tasks: dict[str, dict[str, object]] = {}
    classes: dict[int, str] = {}
    slots: set[tuple[int, str]] = set()
    with rows(directory / "tasks.csv", HEADER) as records:
        for row in records:
            pair, arm, task = count(row["pair"]), row["group"], row["task"]
            require(arm in arms and (pair, arm) not in slots, "invalid pair assignment")
            slots.add((pair, arm))
            require(
                row["class"] in CLASSES
                and classes.setdefault(pair, row["class"]) == row["class"],
                "invalid or mismatched task class",
            )
            register(task, seen, "task")
            if arm == "kora":
                assigned[task] = instant(row["assigned"])
            tasks[task] = arms[arm].record(
                row, usage.pop(task, Usage()), evidence, cutoff
            )
    require(not usage, "unknown task in runs.csv")
    pairs = len(classes)
    require(
        (stage == "calibration" and 4 <= pairs <= 6)
        or (stage == "pilot" and pairs == PAIRS),
        "wrong pair count for stage",
    )
    require(
        slots == {(pair, arm) for pair in range(1, pairs + 1) for arm in GROUPS},
        "expected complete pairs starting at 1",
    )
    require(set(classes.values()) == set(CLASSES), "include both task classes")
    checked = 0
    if terminal_costs is not None:
        from examples.dogfooding.cost_audit import audit

        checked = audit(directory, terminal_costs, assigned, cutoff)
        after = inventory.stat()
        require(
            before is not None
            and before.st_ino == after.st_ino
            and before.st_ctime_ns == after.st_ctime_ns,
            "runs.csv changed during audit",
        )
    synthetic = (directory / "SYNTHETIC.md").exists()
    summaries = {name: arm.summary(pairs) for name, arm in arms.items()}
    warnings = concerns(arms["kora"].group, arms["usual"].group)
    return {
        "source": "synthetic_exercise" if synthetic else "unverified_worksheet",
        "stage": stage,
        "as_of": cutoff.isoformat() + "Z",
        "pairs": pairs,
        "kora_cost_exports_checked": checked,
        "benefit_blocked": not checked
        or synthetic
        or stage == "calibration"
        or bool(warnings)
        or any(summary["comparison_blocked"] for summary in summaries.values()),
        "concerns": warnings,
        **summaries,
        "tasks": tasks,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("calibration", "pilot"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("as_of")
    parser.add_argument(
        "--terminal-costs",
        type=Path,
        help="Check cost exports for runs independently confirmed to have finished.",
    )
    args = parser.parse_args()
    try:
        with localcontext(prec=40):
            result = evaluate(
                args.directory,
                args.stage,
                instant(args.as_of),
                terminal_costs=args.terminal_costs,
            )
    except Invalid as error:
        sys.stderr.write(f"Invalid ledger: {error}\n")
        return 2
    except (OSError, UnicodeError, csv.Error):
        sys.stderr.write("Cannot read the three UTF-8 worksheet files.\n")
        return 2
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
