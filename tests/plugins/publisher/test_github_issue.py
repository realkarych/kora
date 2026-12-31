import asyncio
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import ValidationError

from kora.ir.json import JsonObject
from kora.plugins.publisher.github_issue import GitHubIssue
from kora.protocols.publisher import GitHubIssueTarget, PublisherRefused
from tests.plugins.publisher.test_live import (
    ISSUE,
    REPO,
    ROOT,
    USER,
    intent_for,
    running,
)
from tests.support.github_host import Reply, refused, response

PAYLOAD = b'{"title":"Checked","body":"A report","labels":["bug","needs triage"]}'
INTENT = intent_for(ISSUE, PAYLOAD, key="weekly")
DIGEST = sha256(b"weekly").hexdigest()
BODY = (
    f"A report\n\n<!-- kora:intent:{INTENT.digest()} -->\n<!-- kora:dedup:{DIGEST} -->"
)
ITEM: JsonObject = {
    "title": "Checked",
    "body": BODY,
    "user": {"id": 45},
    "number": 3,
    "html_url": "https://github.com/team/widgets/issues/3",
    "labels": [{"name": "needs triage"}, {"name": "bug"}],
}
PRE = [
    USER,
    REPO,
    response(200, {"name": "bug"}),
    response(200, {"name": "needs triage"}),
]
ISSUES = ROOT + "/issues"
HISTORY = ISSUES + "?state=all&per_page=100"


def link(page: int, relation: str) -> str:
    return f'<https://api.github.com{HISTORY}&page={page}>; rel="{relation}"'


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 403, 302, 500])
async def test_missing_label_prevents_issue_write(tmp_path: Path, status: int) -> None:
    with running(tmp_path, ISSUE, [*PRE[:-1], refused(status)]) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        result = await publisher.publish_once()

    assert (result.status, result.reason) == ("refused", "label_not_found")
    assert host.reads[-2:] == [ROOT + "/labels/bug", ROOT + "/labels/needs%20triage"]
    assert host.writes == []


@pytest.mark.asyncio
async def test_publish_and_read_back_exact_issue_excluding_pulls(
    tmp_path: Path,
) -> None:
    pull = {**ITEM, "pull_request": {}}
    history = response(200, [pull, ITEM])
    replies = [
        *PRE,
        response(200, [pull]),
        response(201, ITEM),
        USER,
        REPO,
        history,
        *PRE,
        history,
    ]
    with running(tmp_path, ISSUE, replies) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        created = await publisher.publish_once()
        observed = await publisher.lookup_readonly()
        replay = await publisher.publish_once()

    created.verify(INTENT, "created")
    observed.verify(INTENT, "observed")
    assert replay == observed
    assert observed.number == 3
    assert host.reads.count(HISTORY) == 3
    assert host.writes == [
        (ISSUES, {"title": "Checked", "body": BODY, "labels": ["bug", "needs triage"]})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_history_checks_every_page_and_ignores_pull_requests(
    tmp_path: Path, duplicate: bool
) -> None:
    items: list[JsonObject] = [{"body": None, "number": n} for n in range(4, 103)]
    items.append(ITEM if duplicate else {**ITEM, "pull_request": {}})
    first = response(200, items, (link(2, "next") + ", " + link(2, "last"),))
    last = response(200, [ITEM], (link(1, "prev") + ", " + link(1, "first"),))
    with running(tmp_path, ISSUE, [*PRE, first, last]) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        result = await publisher.publish_once()

    assert host.reads[-2:] == [HISTORY, HISTORY + "&page=2"]
    assert (result.status, result.number) == (
        ("unknown", None) if duplicate else ("observed", 3)
    )
    assert not host.writes


@pytest.mark.asyncio
async def test_history_stops_at_page_limit_even_with_a_match(tmp_path: Path) -> None:
    pages = [
        response(200, [ITEM] if n == 1 else [{"body": None}], (link(n + 1, "next"),))
        for n in range(1, 11)
    ]
    with running(tmp_path, ISSUE, [*PRE, *pages]) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        result = await publisher.publish_once()

    assert result.status == "unknown"
    assert host.reads[-1] == HISTORY + "&page=10"
    assert not host.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("edited", [False, True])
async def test_cross_run_key_matches_original_marker(
    tmp_path: Path, edited: bool
) -> None:
    later = INTENT.model_copy(update={"run_id": "1" * 26})
    item: JsonObject = {**ITEM, "labels": [{"name": "triaged"}]} if edited else ITEM
    with running(tmp_path, ISSUE, [*PRE, response(200, [item])]) as (host, binding):
        publisher = binding.prepare(later, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        observed = await publisher.publish_once()

    observed.verify(later, "observed")
    assert observed.number == 3
    assert not host.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history",
    [
        response(200, [], ("more",)),
        response(200, [], (link(2, "next"), link(2, "next"))),
        response(200, [], (link(3, "next"),)),
        response(200, [], (link(2, "last"),)),
        response(200, [ITEM, ITEM]),
        response(200, [{**ITEM, "user": {"id": 44}}]),
        response(200, [{**ITEM, "labels": []}]),
        response(200, [{**ITEM, "body": BODY + "broken"}]),
        response(200, [{**ITEM, "html_url": "https://github.com/other/repo/issues/3"}]),
        response(200, [{}]),
    ],
)
async def test_incomplete_or_conflicting_history_stops_creation(
    tmp_path: Path, history: Reply
) -> None:
    with running(tmp_path, ISSUE, [*PRE, history, USER, REPO, history]) as (
        host,
        binding,
    ):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        result = await publisher.publish_once()
        lookup = await publisher.lookup_readonly()

    assert result.status == lookup.status == "unknown"
    assert host.writes == []


@pytest.mark.asyncio
async def test_lost_create_recovered_without_resending(tmp_path: Path) -> None:
    replies = [
        *PRE,
        response(200, []),
        None,
        *PRE,
        response(200, []),
        USER,
        REPO,
        response(200, [ITEM]),
    ]
    with running(tmp_path, ISSUE, replies) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        lost = await publisher.publish_once()
        stale = await publisher.publish_once()
        recovered = await publisher.lookup_readonly()

    assert lost.status == stale.status == "unknown"
    assert recovered.status == "observed"
    assert len(host.writes) == 1


@pytest.mark.asyncio
async def test_configured_mentions_are_separate_and_safe_to_retry(
    tmp_path: Path,
) -> None:
    body = f"@alice @bob\n\n<!-- kora:notify:{INTENT.digest()} -->"
    comment: JsonObject = {"user": {"id": 45}, "body": body}
    pre = [USER, REPO, response(200, ITEM)]
    replies = [
        *pre,
        response(200, []),
        response(201, comment),
        *pre,
        response(200, [comment]),
    ]
    with running(tmp_path, ISSUE, replies) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        first, second = await asyncio.gather(
            publisher.post_mention_notification(3),
            publisher.post_mention_notification(3),
        )

    assert (first.status, second.status) == ("created", "observed")
    assert host.writes == [(ISSUES + "/3/comments", {"body": body})]
    assert host.reads.count(ISSUES + "/3/comments?per_page=100") == 2


@pytest.mark.asyncio
async def test_mentions_require_explicit_recipients_and_complete_history(
    tmp_path: Path,
) -> None:
    disabled = ISSUE.model_copy(update={"notify_mentions": ()})
    replies = [USER, REPO, response(200, ITEM), response(200, [], ("next",))]
    with running(tmp_path, ISSUE, replies) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        ambiguous = await publisher.post_mention_notification(3)
    with running(tmp_path, disabled, []) as (empty, other):
        silent = other.prepare(intent_for(disabled, PAYLOAD), PAYLOAD)
        assert isinstance(silent, GitHubIssue)
        denied = await silent.post_mention_notification(3)

    assert ambiguous.status == "unknown"
    assert denied.status == "refused"
    assert not host.writes
    assert not empty.reads
    assert not empty.writes


@pytest.mark.parametrize(
    "payload",
    [
        PAYLOAD.replace(b"bug", b"other"),
        PAYLOAD.replace(b"A report", b"@unconfigured"),
        PAYLOAD.replace(b"A report", b"<!-- kora:intent:forged -->"),
    ],
)
def test_payload_cannot_expand_label_grant_or_set_markers(
    tmp_path: Path, payload: bytes
) -> None:
    with running(tmp_path, ISSUE, []) as (host, binding):
        intent = intent_for(ISSUE, payload)

        with pytest.raises(PublisherRefused):
            binding.prepare(intent, payload)

    assert host.reads == host.writes == []


@pytest.mark.parametrize(
    "payload", [b'{"private":', b'{"title":["private"],"body":""}']
)
def test_invalid_issue_payload_is_refused_privately(
    tmp_path: Path, payload: bytes
) -> None:
    with running(tmp_path, ISSUE, []) as (host, binding):
        intent = intent_for(ISSUE, payload)

        with pytest.raises(PublisherRefused) as error:
            binding.prepare(intent, payload)

    assert str(error.value) == str(PublisherRefused())
    assert error.value.__suppress_context__
    assert host.reads == host.writes == []


@pytest.mark.parametrize(
    "label", [".", "..", "../bug", "bug/./triage", "bug/..", "bug\\triage"]
)
def test_unsafe_label_paths_are_refused_at_configuration(label: str) -> None:
    target = ISSUE.model_dump() | {"allowed_labels": [label]}

    with pytest.raises(ValidationError) as error:
        GitHubIssueTarget.model_validate(target)

    assert error.value.error_count() == 1
