import re
from typing import Annotated, Literal

from pydantic import Field, StrictInt, StrictStr

RepositoryId = Annotated[StrictStr, Field(pattern=r"^[1-9][0-9]{0,18}$")]
PullNumber = Annotated[StrictInt, Field(gt=0, le=2147483647)]
PullUrl = Annotated[StrictStr, Field(max_length=256)]

ActionReason = Literal[
    "label_not_found",
    "draft_created",
    "draft_observed",
    "preexisting_draft",
    "reconciled_after_unknown",
    "candidate_moved",
    "vcs_ref_missing",
    "invalid_head_sha",
    "invalid_bound_commit",
    "identity_mismatch",
    "change_request_not_open",
    "draft_not_confirmed",
    "preexisting_not_draft",
    "create_not_acknowledged",
    "precreate_conflict",
    "create_conflict",
    "reconcile_conflict",
    "created_base_mismatch",
    "created_repository_mismatch",
    "observed_base_mismatch",
    "observed_repository_mismatch",
    "preexisting_base_mismatch",
    "preexisting_repository_mismatch",
    "reconciled_base_mismatch",
    "reconciled_repository_mismatch",
    "precreate_unresolved",
    "precreate_timeout",
    "head_check_timeout",
    "create_timeout",
    "create_outcome_unknown",
    "vcs_error",
    "vcs_remote_unreachable",
]
PULL_URL = re.compile(
    r"https://github\.com/[a-zA-Z0-9_-]{1,100}/([a-zA-Z0-9_.-]{1,100})/pull/([1-9][0-9]{0,9})"
)


def safe_draft_url(url: str, number: int | None) -> str | None:
    match = PULL_URL.fullmatch(url)
    if match is None or match[1] in {".", ".."} or int(match[2]) != number:
        return None
    return url


def valid_publication_url(kind: str, url: str | None, number: int) -> bool:
    if kind == "telegram":
        return url is None
    if url is None:
        return False
    if kind == "github":
        return safe_draft_url(url, number) is not None
    if kind == "github_issue":
        pattern = (
            r"https://github\.com/[a-zA-Z0-9_-]{1,100}/"
            r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,99}/issues/"
        )
    elif kind == "gitlab":
        pattern = (
            r"https://gitlab\.com/[a-zA-Z0-9_-]{1,100}/"
            r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,99}/-/merge_requests/"
        )
    elif kind == "confluence":
        pattern = (
            r"https://[a-z][a-z0-9-]{0,61}[a-z0-9]\.atlassian\.net/"
            r"wiki/spaces/[A-Z][A-Z0-9]{0,31}/pages/"
        )
    else:
        return False
    return re.fullmatch(pattern + str(number), url) is not None
