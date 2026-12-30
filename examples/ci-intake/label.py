import hmac
import json
import sys
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from runpy import run_path
from uuid import UUID

from kora.db.identifiers import is_identifier
from kora.engine.repair_plan import legacy_product
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.structured_output import same_descriptor
from kora.ir.vcs_ref_json import decode_strict_json
from kora.plugins.vcs.git.local_candidate import validate_candidate_target
from kora.standalone.local_repair import RepairLabel, RepairSettings, repair_key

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


def repair(
    config: JsonObject, label: RepairLabel | None = None
) -> tuple[str, str, str]:
    settings = RepairSettings.model_validate(config)
    version, base = settings.graph_version, settings.base_commit
    repo, path = settings.repo, settings.path
    validate_candidate_target(repo, base, path)
    if (
        not version.startswith("gv_")
        or not is_identifier(version[3:])
        or not Path(settings.check_socket).is_absolute()
        or "intake" in config
        and settings.intake is None
    ):
        raise ValueError("invalid repair settings")
    if label is None:
        if settings.intake is not None or not legacy_product(repo, path):
            raise ValueError("invalid repair settings")
    elif not settings.admits_label(label) or len(base) != 40:
        raise ValueError("invalid repair settings")
    return version, base, repair_key(version, repo, base, path, settings.check_sha256)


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
