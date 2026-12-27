import csv
import json
import re
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

PAIRS = 12
GROUPS = ("kora", "usual")
ACCEPT = timedelta(days=7)
WATCH = timedelta(days=14)
TASKS = (
    "pair,group,task,assigned,work_min,rework_min,run_count,attempt_count,first_pr,"
    "merged_pr,head,verified,merge_sha,merged,ci_through,stress_passed_at,returned_at,"
    "fix_intact,regression,followups"
)


class Invalid(ValueError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise Invalid(message)


@contextmanager
def rows(path: Path, header: str) -> Generator[Iterator[dict[str, str]], None, None]:
    fields = header.split(",")
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(source, strict=True)
        require(next(reader, None) == fields, f"{path.name}: check column names")

        def records() -> Iterator[dict[str, str]]:
            for row in reader:
                require(len(row) == len(fields), "wrong column count")
                yield dict(zip(fields, row, strict=True))

        try:
            yield records()
        except Invalid as error:
            raise Invalid(f"{path.name} line {reader.line_num}: {error}") from error


def instant(value: str) -> datetime:
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise Invalid("expected UTC time YYYY-MM-DDTHH:MM:SSZ") from None
    require(parsed.isoformat() + "Z" == value, "invalid UTC time")
    return parsed


def count(value: str) -> int:
    require(re.fullmatch(r"0|[1-9][0-9]{0,8}", value) is not None, "invalid count")
    return int(value)


def usd(value: str) -> Decimal:
    require(
        re.fullmatch(r"(0|[1-9][0-9]{0,13})(\.[0-9]{1,12})?", value) is not None,
        "invalid USD amount",
    )
    return Decimal(value)


def register(value: str, seen: set[str], kind: str) -> None:
    require(re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", value) is not None, f"invalid {kind}")
    require(value not in seen, f"duplicate {kind}")
    seen.add(value)


@dataclass
class Usage:
    attempts: int = 0
    runs: int = 0
    subtotal: Decimal = Decimal(0)
    unknown: int = 0
    partial: int = 0
    reconciled: bool = True

    @property
    def complete(self) -> bool:
        return self.reconciled and not (self.partial or self.unknown)

    def summary(self) -> dict[str, object]:
        return {
            "runs": self.runs,
            "attempts": self.attempts,
            "unknown_price_runs": self.unknown,
            "partial_price_runs": self.partial,
            "known_usd": format(self.subtotal, "f")
            if self.runs > self.unknown or self.complete
            else None,
            "usd_complete": self.complete,
        }


def read_usage(directory: Path) -> dict[str, Usage]:
    usage: dict[str, Usage] = {}
    runs: set[str] = set()
    attempts: set[str] = set()
    with rows(
        directory / "runs.csv", "task,run,attempts,known_usd,coverage"
    ) as records:
        for row in records:
            register(row["run"], runs, "run")
            task = usage.setdefault(row["task"], Usage())
            task.runs += 1
            identifiers = row["attempts"].split()
            for attempt in identifiers:
                register(attempt, attempts, "attempt")
                task.attempts += 1
            require(
                row["coverage"] in ("complete", "partial", "unknown"), "bad coverage"
            )
            if row["known_usd"]:
                require(row["coverage"] != "unknown", "unknown price with amount")
                amount = usd(row["known_usd"])
                require(bool(identifiers) or amount == 0, "missing attempts")
                task.subtotal += amount
            else:
                require(row["coverage"] == "unknown", "missing amount")
                task.unknown += 1
            if row["coverage"] == "partial":
                task.partial += 1
    return usage


@dataclass
class Evidence:
    prs: set[str] = field(default_factory=set[str])
    merges: set[str] = field(default_factory=set[str])

    def acceptance(self, row: dict[str, str], elapsed: timedelta) -> bool | None:
        first, final = row["first_pr"], row["merged_pr"]
        require(bool(first) or not row["followups"], "follow-up without first PR")
        links = [first] if first else []
        if final and final != first:
            links.append(final)
        for pr in links + row["followups"].split():
            require(count(pr) > 0, "invalid PR number")
            register(pr, self.prs, "PR")
        if row["merged"] in ("", "none"):
            require(
                not any(row[k] for k in ("merged_pr", "merge_sha", "head", "verified")),
                "unexpected merge evidence",
            )
            if row["merged"] == "none" and elapsed >= ACCEPT:
                return False
            return None

        require(bool(first and final), "missing first or merged PR")
        for key in ("head", "verified", "merge_sha"):
            if key == "verified" and row[key] in ("", "none"):
                continue
            require(
                re.fullmatch("[0-9a-f]{40}", row[key]) is not None
                and row[key] != "0" * 40,
                f"bad {key}",
            )
        register(row["merge_sha"], self.merges, "merge")
        delay = instant(row["merged"]) - instant(row["assigned"])
        require(timedelta() <= delay <= elapsed, "merge outside snapshot")
        if delay > ACCEPT:
            return False
        if not row["verified"]:
            return None
        return row["verified"] == row["head"]


@dataclass(frozen=True)
class Outcome:
    accepted: bool | None
    returned: bool | None = None
    resolved: bool | None = None
    regression: bool | None = None
    confirmed_at: str | None = None
    seconds_to_confirmation: int | None = None


def observe(row: dict[str, str], accepted: bool | None, cutoff: datetime) -> Outcome:
    through, stress, returned, intact, regression = (
        row[key]
        for key in (
            "ci_through",
            "stress_passed_at",
            "returned_at",
            "fix_intact",
            "regression",
        )
    )
    if not accepted:
        require(
            not any((through, stress, returned, intact, regression)), "no acceptance"
        )
        return Outcome(accepted)

    merged = instant(row["merged"])
    complete = False
    if through:
        end = instant(through)
        require(merged <= end <= cutoff, "CI outside snapshot")
        complete = end - merged >= WATCH
    for value in (stress, returned):
        if value and value != "none":
            event = instant(value)
            require(
                merged < event <= cutoff and event - merged <= WATCH,
                "event outside observation",
            )
    require(intact in ("", "yes", "no"), "bad fix status")
    require(regression in ("", "yes", "no"), "bad regression")
    recurrence = returned not in ("", "none")
    resolved = None
    if complete:
        if recurrence or intact == "no" or stress == "none":
            resolved = False
        elif stress and returned == "none" and intact == "yes":
            resolved = True
    confirmed = merged + WATCH if resolved else None
    return Outcome(
        accepted=True,
        returned=recurrence if recurrence or (complete and returned) else None,
        resolved=resolved,
        regression=regression == "yes" if complete and regression else None,
        confirmed_at=confirmed.isoformat() + "Z" if confirmed else None,
        seconds_to_confirmation=int(
            (confirmed - instant(row["assigned"])).total_seconds()
        )
        if confirmed
        else None,
    )


@dataclass
class Group:
    budget: Decimal | None
    minutes: int = 0
    time_complete: bool = True
    usage: Usage = field(default_factory=Usage)
    accepted: int = 0
    acceptance_unknown: int = 0
    quality_unknown: int = 0
    returned: int = 0
    regressions: int = 0
    regression_assessed: int = 0
    weeks: dict[str, int] = field(default_factory=dict[str, int])

    def charge(self, first: str, second: str) -> int:
        minutes = count(first or "0") + count(second or "0")
        self.time_complete &= bool(first and second)
        self.minutes += minutes
        return minutes

    def tally(self, outcome: Outcome) -> None:
        if outcome.accepted is None:
            self.acceptance_unknown += 1
        if not outcome.accepted:
            return
        self.accepted += 1
        self.returned += outcome.returned is True
        self.regressions += outcome.regression is True
        self.regression_assessed += outcome.regression is not None
        self.quality_unknown += None in (
            outcome.resolved,
            outcome.regression,
            outcome.returned,
        )
        if outcome.confirmed_at:
            week = instant(outcome.confirmed_at).strftime("%G-W%V")
            self.weeks[week] = self.weeks.get(week, 0) + 1

    def record(
        self, row: dict[str, str], usage: Usage, evidence: Evidence, cutoff: datetime
    ) -> dict[str, object]:
        elapsed = cutoff - instant(row["assigned"])
        require(elapsed >= timedelta(), "assignment after snapshot")
        self.time_complete &= elapsed >= ACCEPT + WATCH
        minutes = self.charge(row["work_min"], row["rework_min"])
        for key, actual in (
            ("run_count", usage.runs),
            ("attempt_count", usage.attempts),
        ):
            if row[key]:
                require(count(row[key]) == actual, f"{key} differs from runs.csv")
            else:
                usage.reconciled = False
        self.usage.runs += usage.runs
        self.usage.attempts += usage.attempts
        self.usage.subtotal += usage.subtotal
        self.usage.unknown += usage.unknown
        self.usage.partial += usage.partial
        self.usage.reconciled &= usage.reconciled

        outcome = observe(row, evidence.acceptance(row, elapsed), cutoff)
        self.tally(outcome)
        return {
            "pair": row["pair"],
            "group": row["group"],
            "time_complete": elapsed >= ACCEPT + WATCH
            and bool(row["work_min"] and row["rework_min"]),
            "known_minutes": minutes,
            **usage.summary(),
            **asdict(outcome),
        }

    def summary(self) -> dict[str, object]:
        within_budget = None
        if self.budget is not None:
            if self.usage.subtotal > self.budget:
                within_budget = False
            elif self.usage.complete:
                within_budget = True
        can_divide = (
            self.accepted > 0 and self.time_complete and not self.acceptance_unknown
        )
        return {
            "comparison_blocked": not can_divide
            or self.quality_unknown > 0
            or within_budget is not True,
            "assigned": PAIRS,
            "accepted": self.accepted,
            "acceptance_unknown": self.acceptance_unknown,
            "resolved": sum(self.weeks.values()),
            "resolved_by_week": dict(sorted(self.weeks.items())),
            "returned": self.returned,
            "regressions": self.regressions,
            "regression_assessed": self.regression_assessed,
            "quality_unknown": self.quality_unknown,
            "known_minutes": self.minutes,
            "time_complete": self.time_complete,
            "minutes_per_accepted": round(self.minutes / self.accepted, 2)
            if can_divide
            else None,
            **self.usage.summary(),
            "budget_usd": format(self.budget, "f") if self.budget is not None else None,
            "within_budget": within_budget,
        }


def concerns(kora: Group, usual: Group) -> list[str]:
    if kora.acceptance_unknown or usual.acceptance_unknown:
        return ["unknown acceptance"]
    warnings: list[str] = []
    a, b = kora.accepted, usual.accepted
    if a < b:
        warnings.append("fewer accepted tasks")
    if not a or not b:
        return [*warnings, "zero accepted tasks"]
    if (
        kora.time_complete
        and usual.time_complete
        and kora.minutes * b >= usual.minutes * a
    ):
        warnings.append("no reduction in minutes per acceptance")
    if not (kora.quality_unknown or usual.quality_unknown):
        fixed, baseline = sum(kora.weeks.values()), sum(usual.weeks.values())
        if fixed < baseline:
            warnings.append("fewer resolved tasks")
        elif fixed * b < baseline * a:
            warnings.append("lower resolution rate among accepted tasks")
        if kora.regressions * b > usual.regressions * a:
            warnings.append("higher regression rate")
        if kora.returned * b > usual.returned * a:
            warnings.append("higher recurrence rate")
    return warnings


def report(directory: Path, cutoff: datetime) -> dict[str, object]:
    groups: dict[str, Group] = {}
    with rows(
        directory / "groups.csv", "group,setup_min,maintenance_min,budget_usd"
    ) as records:
        for row in records:
            name = row["group"]
            require(name in GROUPS and name not in groups, "invalid or duplicate group")
            group = Group(usd(row["budget_usd"]) if row["budget_usd"] else None)
            group.charge(row["setup_min"], row["maintenance_min"])
            groups[name] = group
    require(len(groups) == 2, "expected both groups")

    usage = read_usage(directory)
    evidence = Evidence()
    tasks: dict[str, dict[str, object]] = {}
    identifiers: set[str] = set()
    remaining = {(str(pair), arm) for pair in range(1, PAIRS + 1) for arm in GROUPS}
    with rows(directory / "tasks.csv", TASKS) as records:
        for row in records:
            slot = row["pair"], row["group"]
            require(slot in remaining, "invalid or duplicate pair assignment")
            remaining.remove(slot)
            register(row["task"], identifiers, "task")
            tasks[row["task"]] = groups[row["group"]].record(
                row, usage.pop(row["task"], Usage()), evidence, cutoff
            )
    require(not remaining, "expected 12 complete pairs")
    require(not usage, "runs.csv references an unknown task")
    summaries = {name: groups[name].summary() for name in GROUPS}
    warnings = concerns(groups["kora"], groups["usual"])
    return {
        "source": "synthetic_exercise"
        if (directory / "SYNTHETIC.md").is_file()
        else "unverified_worksheet",
        "as_of": cutoff.isoformat() + "Z",
        "benefit_blocked": bool(warnings)
        or any(item["comparison_blocked"] for item in summaries.values()),
        "concerns": warnings,
        **summaries,
        "tasks": dict(sorted(tasks.items())),
    }


def main() -> int:
    if len(sys.argv) != 3:
        sys.stderr.write("Usage: report.py DIRECTORY YYYY-MM-DDTHH:MM:SSZ\n")
        return 2
    try:
        with localcontext(prec=40):
            result = report(Path(sys.argv[1]), instant(sys.argv[2]))
    except Invalid as error:
        sys.stderr.write(f"Invalid journal: {error}\n")
        return 2
    except (OSError, UnicodeError, csv.Error):
        sys.stderr.write("Cannot read journal. Check the three UTF-8 CSV files.\n")
        return 2
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
