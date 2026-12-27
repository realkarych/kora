import sys
from hashlib import sha256
from pathlib import Path

from kora.client.transport import INBOX_RESPONSE_BYTES
from kora.engine.repair_plan import repair_evidence_matches
from kora.ir.vcs_ref import VcsRefValidationError
from kora.ir.vcs_ref_json import MAX_JSON_DEPTH, decode_strict_json
from kora.models.action_status import ExternalActionItem, ExternalActionPage
from kora.models.inbox import BoundInboxReview
from kora.models.run_events import PAGE_BYTES
from kora.standalone.repair_publisher import Target

CONFIRMATIONS = {
    ("created", "draft_created"),
    ("reconciled", "reconciled_after_unknown"),
}
SIMULATED_CONFIRMATIONS = CONFIRMATIONS | {
    ("observed", "draft_observed"),
    ("observed", "preexisting_draft"),
}


def check_review(path: Path, run: str, action: ExternalActionItem) -> None:
    if not path.is_file():
        raise ValueError
    with path.open("rb") as source:
        raw = source.read(INBOX_RESPONSE_BYTES + 1)
    review = BoundInboxReview.model_validate(
        decode_strict_json(raw, INBOX_RESPONSE_BYTES, MAX_JSON_DEPTH)
    )
    item = review.item
    ref = item.target_ref
    destination = item.form.get("destination")
    cost_digest = (
        None
        if review.cost is None
        else sha256(review.cost.model_dump_json().encode()).hexdigest()
    )
    if (
        item.id != action.approval_id
        or item.run_id != run
        or item.step != action.step
        or item.channel != "inbox"
        or item.status != "approved"
        or item.error is not None
        or item.bound_commit_sha != action.bound_commit_sha
        or item.observed_head_sha != action.observed_head_sha
        or ref is None
        or ref.commit != action.bound_commit_sha
        or ref.changed_paths != ("tests/test_checkout.py",)
        or item.revision() != review.revision
        or item.cost_digest != cost_digest
        or item.form.get("kind") != "local_repair"
        or not repair_evidence_matches(item)
        or not isinstance(destination, dict)
    ):
        raise ValueError
    target = Target.model_validate_strings(destination)
    if (
        target.mode != "github"
        or destination
        != {key: str(value) for key, value in target.model_dump().items()}
        or str(target.repository_id) != action.external_id
        or action.url
        != f"https://github.com/{target.owner}/{target.repository}/pull/{action.number}"
    ):
        raise ValueError


def first_pr(
    page: ExternalActionPage,
    run: str,
    repository: str,
    sha: str,
    *,
    simulation: bool = False,
    bound_inbox: Path | None = None,
) -> int:
    if page.run_id != run or page.next_cursor is not None or len(page.items) != 1:
        raise ValueError
    (action,) = page.items
    confirmations = SIMULATED_CONFIRMATIONS if simulation else CONFIRMATIONS
    if (
        action.step != "review"
        or (bound_inbox is None) != simulation
        or (action.url is None) != simulation
        or action.confirmed_draft is not True
        or (action.status, action.reason) not in confirmations
        or action.external_id != repository
        or action.bound_commit_sha != sha
        or action.observed_head_sha != sha
        or sha == "0" * len(sha)
        or action.observed_at > page.observed_at
        or action.number is None
        or action.number > 999_999_999
    ):
        raise ValueError
    if bound_inbox is not None:
        check_review(bound_inbox, run, action)
    return action.number


def main() -> int:
    args = sys.argv[1:]
    bound_inbox = None
    simulation = "--simulation" in args
    if simulation and len(args) == 4:
        args.remove("--simulation")
    elif not simulation and len(args) == 5 and "--bound-inbox" in args[:4]:
        index = args.index("--bound-inbox")
        bound_inbox = Path(args[index + 1])
        del args[index : index + 2]
    else:
        sys.stderr.write(
            "Usage: first_pr.py RUN_ID REPOSITORY_ID APPROVED_SHA "
            "(--bound-inbox FILE | --simulation) < actions.json\n"
        )
        return 2
    run, repository, sha = args
    try:
        raw = sys.stdin.buffer.read(PAGE_BYTES + 1)
        document = decode_strict_json(raw, PAGE_BYTES, MAX_JSON_DEPTH)
        page = ExternalActionPage.model_validate(document)
        number = first_pr(
            page, run, repository, sha, simulation=simulation, bound_inbox=bound_inbox
        )
    except (OSError, ValueError, VcsRefValidationError):
        sys.stderr.write(
            "Cannot confirm one matching draft. Check the saved evidence manually.\n"
        )
        return 2
    if simulation:
        sys.stderr.write("Simulation only. Keep this number out of the pilot.\n")
    sys.stdout.write(f"{number}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
