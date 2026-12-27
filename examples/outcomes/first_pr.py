import sys

from kora.ir.vcs_ref_json import MAX_JSON_DEPTH, decode_strict_json
from kora.models.action_status import ExternalActionPage
from kora.models.run_events import PAGE_BYTES

CONFIRMATIONS = {
    ("created", "draft_created"),
    ("observed", "draft_observed"),
    ("observed", "preexisting_draft"),
    ("reconciled", "reconciled_after_unknown"),
}


def first_pr(page: ExternalActionPage, run: str, repository: str, sha: str) -> int:
    if page.run_id != run or page.next_cursor is not None or len(page.items) != 1:
        raise ValueError
    (action,) = page.items
    if (
        action.confirmed_draft is not True
        or (action.status, action.reason) not in CONFIRMATIONS
        or action.external_id != repository
        or action.bound_commit_sha != sha
        or action.observed_head_sha != sha
        or sha == "0" * len(sha)
        or action.observed_at > page.observed_at
        or action.number is None
        or action.number > 999_999_999
    ):
        raise ValueError
    return action.number


def main() -> int:
    if len(sys.argv) != 4:
        sys.stderr.write(
            "Usage: first_pr.py RUN_ID REPOSITORY_ID APPROVED_SHA < actions.json\n"
        )
        return 2
    _, run, repository, sha = sys.argv
    try:
        raw = sys.stdin.buffer.read(PAGE_BYTES + 1)
        document = decode_strict_json(raw, PAGE_BYTES, MAX_JSON_DEPTH)
        page = ExternalActionPage.model_validate(document)
        number = first_pr(page, run, repository, sha)
    except (OSError, ValueError):
        sys.stderr.write(
            "Cannot confirm one matching draft. Reconcile the saved actions manually.\n"
        )
        return 2
    sys.stdout.write(f"{number}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
