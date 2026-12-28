import json
import re
import sys
from hashlib import sha256
from typing import TypedDict


class Evidence(TypedDict):
    patch: str
    targets: str
    ruff: int
    formatting: int
    pyright: int
    pytest: int


class Inputs(TypedDict):
    data: dict[str, str]
    proposal: dict[str, str]
    evidence: Evidence


def verdict(file: str, digest: str, evidence: Evidence) -> str:
    patch = evidence["patch"]
    if not digest or sha256(patch.encode()).hexdigest() != digest:
        return "patch_mismatch"
    lines = patch.splitlines()
    if (
        len(lines) < 6
        or lines[0] != f"diff --git a/{file} b/{file}"
        or not re.fullmatch(r"index [0-9a-f]+\.\.[0-9a-f]+ 100644", lines[1])
        or lines[2:4] != [f"--- a/{file}", f"+++ b/{file}"]
        or not lines[4].startswith("@@ ")
        or not all(line.startswith((" ", "-", "+", "@@ ")) for line in lines[4:])
        or not 1 <= sum(line.startswith(("+", "-")) for line in lines[5:]) <= 60
    ):
        return "outside_scope"
    if evidence["targets"] != "tests/api/test_parity.py tests/api/test_run_list.py":
        return "wrong_tests"
    if any(
        (
            evidence["ruff"],
            evidence["formatting"],
            evidence["pyright"],
            evidence["pytest"],
        )
    ):
        return "checks_failed"
    return "checked"


if __name__ == "__main__":
    inputs: Inputs = json.load(sys.stdin)["input"]
    digest = inputs["proposal"]["patch_sha256"]
    reason = verdict(inputs["data"]["file"], digest, inputs["evidence"])
    json.dump(
        {"ready": reason == "checked", "reason": reason, "patch_sha256": digest},
        sys.stdout,
    )
