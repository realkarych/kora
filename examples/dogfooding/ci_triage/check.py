import json
import re
import sys
from typing import TypedDict


class Failure(TypedDict):
    log: str
    rerun: str


class Diagnosis(TypedDict):
    cause: str
    quote: str


class Inputs(TypedDict):
    data: Failure
    draft: Diagnosis


def check(data: Failure, draft: Diagnosis) -> dict[str, str]:
    quote = draft["quote"]
    cause = draft["cause"]
    failure = re.compile(
        r"^FAILED (tests/(?:\w+/)*test_\w+\.py)::(\S+) - "
        r"(AssertionError|TimeoutError): (.+)$",
        re.MULTILINE,
    )
    matches = list(failure.finditer(data["log"]))
    result = {"action": "escalate", "cause": cause, "quote": "", "file": ""}
    if not quote.strip() or quote not in data["log"]:
        return {**result, "reason": "unsupported_quote"}
    result["quote"] = quote
    if cause in {"runner", "unknown"}:
        return {**result, "reason": "inspect_upstream"}
    if len(matches) != 1 or data["log"].count("FAILED ") != 1:
        return {**result, "reason": "ambiguous_failure"}
    match = matches[0]
    expected = "assertion" if match[3] == "AssertionError" else "timeout"
    if cause != expected or quote not in match[0] or match[3] + ":" not in quote:
        return {**result, "reason": "unsupported_cause"}
    if (
        data["rerun"].count("FAILED ") != 1
        or match[0] not in data["rerun"].splitlines()
    ):
        return {**result, "reason": "not_reproduced"}
    return {
        **result,
        "action": "propose_single_file_fix",
        "reason": "repeated_failure",
        "file": match[1],
    }


if __name__ == "__main__":
    inputs: Inputs = json.load(sys.stdin)["input"]
    json.dump(check(inputs["data"], inputs["draft"]), sys.stdout)
