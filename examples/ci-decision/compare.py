import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from runpy import run_path

from kora.errors import CompileIncomplete
from kora.ir.json import JsonObject
from kora.ir.structured_json import StructuredOutputValidationError, decode_json
from kora.models.eval_compare import REQUEST_BYTES, Outcome, case_change

REHEARSAL = Path(__file__).resolve().parents[1] / "checked-review" / "rehearse.py"
ShowPairs = Callable[[str, JsonObject | None], Iterator[tuple[str, Outcome, Outcome]]]

USAGE = (
    "Usage: compare.py [--proposal TARGET_JOB]\n"
    "Without arguments, compare the synthetic recordings. With --proposal,\n"
    "supply synthetic B answers keyed by job as JSON on standard input."
)


def proposal() -> JsonObject:
    try:
        document = decode_json(
            sys.stdin.buffer.read(REQUEST_BYTES + 1), max_bytes=REQUEST_BYTES
        )
    except StructuredOutputValidationError:
        raise SystemExit("Use up to 64 KiB of JSON with unique keys.") from None
    if not isinstance(document, dict):
        raise SystemExit("Use an object keyed only by jobs in cases.json.")
    return document


def compare(target: str, answers: JsonObject | None) -> None:
    show_pairs: ShowPairs = run_path(str(REHEARSAL))["show_ci_pairs"]
    total = a_passed = b_passed = 0
    fixed_target = False
    for job, baseline, candidate in show_pairs(target, answers):
        total += 1
        change = case_change(baseline, candidate)
        sys.stdout.write(f"Change {change}\n")
        a_passed += baseline == "pass"
        b_passed += candidate == "pass"
        if job == target:
            fixed_target = change == "fixed"

    sys.stdout.write(f"\nA {a_passed}/{total}    B {b_passed}/{total}\n")
    if not fixed_target:
        sys.stdout.write("Blocked. The target must fail on A and pass on B.\n")
    elif a_passed == 0:
        sys.stdout.write("Blocked. Include a control that passed on A.\n")
    elif b_passed != total:
        sys.stdout.write("Blocked. Every control needs a passing B answer.\n")
    else:
        sys.stdout.write(
            "Ready for independent review. Does each quote support the action?\n"
        )
    sys.stdout.write(
        "Different literal quotes can pass. kora eval compare checks the full "
        "expected JSON.\nNothing was approved or released.\n"
    )


def main(args: list[str]) -> None:
    if args == ["--help"]:
        sys.stdout.write(USAGE + "\n")
        return
    if args and (len(args) != 2 or args[0] != "--proposal"):
        raise SystemExit(USAGE)
    if args:
        compare(args[1], proposal())
    else:
        compare("unit-tests", None)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (OSError, CompileIncomplete):
        raise SystemExit("Cannot read or verify the CI exercise.") from None
