import argparse
import inspect
import json
import sys
from dataclasses import asdict, dataclass
from difflib import unified_diff
from typing import Literal

from kora.ir.structured_output import (
    StructuredOutputValidationError,
    parse_structured_output_json,
)

TARGET = "tests/test_checkout.py"
FAILURE = "AssertionError: expected ready, got pending"
LIMIT = 512


@dataclass
class Order:
    update_at: int | None
    updated_banner: str = "ready"
    elapsed: int = 0

    @property
    def banner(self) -> str:
        if self.update_at is None or self.update_at > self.elapsed:
            return "pending"
        return self.updated_banner

    def wait_for_update(self, timeout: int) -> None:
        if self.update_at is None or self.update_at > timeout:
            self.elapsed = timeout
            raise TimeoutError
        self.elapsed = self.update_at


def test_order_ready_banner(order: Order) -> None:
    banner = order.banner
    if banner != "ready":
        raise AssertionError(f"expected ready, got {banner}")


@dataclass(frozen=True)
class Edit:
    action: Literal["sleep", "wait_for_update"]
    seconds: int

    def insertion(self) -> str:
        if self.action == "sleep":
            return f"    time.sleep({self.seconds})\n"
        return f"    order.wait_for_update(timeout={self.seconds})\n"


def proposal(raw: bytes) -> Edit | None:
    if len(raw) > LIMIT:
        return None
    try:
        value = parse_structured_output_json(raw).value
    except StructuredOutputValidationError:
        return None
    if not isinstance(value, dict) or set(value) != {"file", "action", "seconds"}:
        return None
    seconds = value["seconds"]
    if value["file"] != TARGET or type(seconds) is not int or not 1 <= seconds <= 4:
        return None
    action = value["action"]
    if isinstance(action, str) and (action == "sleep" or action == "wait_for_update"):
        return Edit(action, seconds)
    return None


@dataclass(frozen=True)
class Trial:
    update_at: int | None
    elapsed: int
    outcome: str


def run(order: Order, edit: Edit | None = None) -> Trial:
    try:
        if edit is not None:
            if edit.action == "sleep":
                order.elapsed += edit.seconds
            else:
                order.wait_for_update(timeout=edit.seconds)
        test_order_ready_banner(order)
    except AssertionError as error:
        outcome = f"AssertionError: {error}"
    except TimeoutError:
        outcome = "timeout"
    else:
        outcome = "passed"
    return Trial(order.update_at, order.elapsed, outcome)


def check(
    schedule: tuple[int, ...], params_only: bool
) -> tuple[int, dict[str, object]]:
    base = [run(Order(second)) for second in schedule]
    report: dict[str, object] = {"base": [asdict(trial) for trial in base]}
    if {trial.outcome for trial in base} != {"passed", FAILURE}:
        report["status"] = "not_reproduced"
        return 2, report

    source = inspect.getsource(test_order_ready_banner)
    if params_only:
        return 0, {
            "job": "e2e-checkout",
            "log": f"FAILED {TARGET}::test_order_ready_banner - {FAILURE}",
            "snippet": source,
        }

    edit = proposal(sys.stdin.buffer.read(LIMIT + 1))
    if edit is None:
        report["status"] = "invalid_proposal"
        return 2, report

    original = source.splitlines(keepends=True)
    changed = [original[0], edit.insertion(), *original[1:]]
    report["diff"] = "".join(
        unified_diff(original, changed, "a/" + TARGET, "b/" + TARGET)
    )
    trials = [run(Order(second), edit) for second in schedule]
    missing = run(Order(None), edit)
    stale = run(Order(1, "pending"), edit)
    report["candidate"] = [asdict(trial) for trial in trials]
    report["missing_update"] = asdict(missing)
    report["stale_banner"] = asdict(stale)
    reasons: list[str] = []
    if edit.action == "sleep":
        reasons.append("fixed_delay")
    if any(t.outcome != "passed" or t.elapsed != t.update_at for t in trials):
        reasons.append("update_not_followed")
    if missing != Trial(None, edit.seconds, "timeout"):
        reasons.append("missing_timeout")
    if stale.outcome != FAILURE:
        reasons.append("stale_banner_not_detected")
    report["reasons"] = reasons
    report["status"] = "rejected" if reasons else "verified"
    return (1 if reasons else 0), report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Check one checkout edit offline.")
    parser.add_argument("--already-ready", action="store_true")
    parser.add_argument("--params", action="store_true")
    args = parser.parse_args()
    code, result = check((0,) if args.already_ready else (0, 1, 3, 4), args.params)
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    sys.exit(code)
