import hmac
import json
import re
import sys
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from runpy import run_path
from uuid import UUID

from kora.db.identifiers import is_identifier
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.structured_output import same_descriptor
from kora.ir.vcs_ref_json import decode_strict_json
from kora.plugins.vcs.git.plans import is_object_id
from kora.standalone.local_repair import repair_key

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rehearse import CurrentIssue, FailedJob, issue_request

sys.path.pop(0)

LIMIT = 16_384
DEMO_KEY = b"kora-synthetic-only"
USAGE = "Usage: label.py REPAIR_FILE CONFIRMED_FILE issues DELIVERY SIGNATURE"


def record(path: str) -> JsonObject:
    with Path(path).open("rb") as stream:
        value = decode_strict_json(stream.read(LIMIT + 1), LIMIT, 1)
    if not isinstance(value, dict):
        raise ValueError
    return value


def repair(config: JsonObject) -> tuple[str, str, str]:
    version = config.get("graph_version")
    base = config.get("base_commit")
    digest = config.get("check_sha256")
    endpoint = config.get("check_socket")
    if (
        config.keys()
        != {
            "graph_version",
            "repo",
            "path",
            "base_commit",
            "check_sha256",
            "check_socket",
        }
        or config["repo"] != "checkout"
        or config["path"] != "tests/test_checkout.py"
        or not isinstance(version, str)
        or not version.startswith("gv_")
        or not is_identifier(version[3:])
        or not isinstance(base, str)
        or not is_object_id(base)
        or not base.strip("0")
        or not isinstance(digest, str)
        or not re.fullmatch("[0-9a-f]{64}", digest)
        or not isinstance(endpoint, str)
        or not Path(endpoint).is_absolute()
    ):
        raise ValueError
    return (
        version,
        base,
        repair_key(version, "checkout", base, "tests/test_checkout.py", digest),
    )


def params() -> JsonObject:
    example = run_path(str(Path(__file__).resolve().parents[1] / "flaky-test/check.py"))
    check: Callable[[tuple[int, ...], bool], tuple[int, dict[str, object]]] = example[
        "check"
    ]
    code, values = check(example["SCHEDULE"], True)
    if code:
        raise ValueError
    return parse_json_object(values)


def main(args: list[str]) -> None:
    if len(args) != 5:
        raise SystemExit(USAGE)
    settings, confirmation, event_type, delivery, signature = args
    raw = sys.stdin.buffer.read(LIMIT + 1)
    expected = "sha256=" + hmac.digest(DEMO_KEY, raw, "sha256").hex()
    identifier = UUID(delivery)
    if (
        event_type != "issues"
        or not identifier.int
        or str(identifier) != delivery
        or not signature.isascii()
        or not hmac.compare_digest(signature, expected)
    ):
        raise ValueError
    event = decode_strict_json(raw, LIMIT, 4)
    confirmed = record(confirmation)
    head = confirmed.get("head_sha")
    if not isinstance(event, dict) or not isinstance(head, str):
        raise ValueError
    version, base, key = repair(record(settings))
    issue = CurrentIssue()
    ci = FailedJob(head_sha=head)
    request = issue_request(event, issue, ci, expected_head=base)
    if request.pop("outcome") != "propose_request" or not same_descriptor(
        confirmed,
        {
            **request,
            "delivery": delivery,
            "body_sha256": sha256(raw).hexdigest(),
            "can_request": issue.can_request,
            "job": ci.job,
            "conclusion": ci.conclusion,
        },
    ):
        raise ValueError
    body = {"params": params(), "graph_version": version}
    sys.stdout.write(
        json.dumps({"key": key, "body": body}, separators=(",", ":")) + "\n"
    )


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError):
        raise SystemExit("Cannot confirm this synthetic checkout request.") from None
