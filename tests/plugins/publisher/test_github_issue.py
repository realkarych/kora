import asyncio
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import ValidationError

from kora.ir.json import JsonObject
from kora.plugins.publisher.github_issue import GitHubIssue
from kora.plugins.publisher.live import Unproven
from kora.protocols.publisher import GitHubIssueTarget, PublisherRefused
from tests.plugins.publisher.issue_history import (
    history_reads,
    history_reply,
    issue_node,
    issue_page,
    single_history,
)
from tests.plugins.publisher.test_live import (
    ISSUE,
    PAT,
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
    "id": 3_000_000_003,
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
EMPTY = single_history(None)
MATCH = [*single_history(ITEM), response(200, ITEM)]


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
    replies = [
        *PRE,
        *EMPTY,
        response(201, ITEM),
        USER,
        REPO,
        *MATCH,
        *PRE,
        *MATCH,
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
    assert len(host.queries) == 6
    assert host.reads.count(ISSUES + "/3") == 2
    assert not any(path.startswith(ISSUES + "?") for path in host.reads)
    assert host.writes == [
        (ISSUES, {"title": "Checked", "body": BODY, "labels": ["bug", "needs triage"]})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1347, 3200])
async def test_history_checks_every_page_and_ignores_pull_requests(
    tmp_path: Path, count: int
) -> None:
    nodes = [
        issue_node(i + 4, "x" * (4200 if count == 1347 else 0))
        for i in range(count - 1)
    ]
    nodes.append(issue_node(3, BODY))
    pages = [
        issue_page(*nodes[i : i + 100], total=count, more=i + 100 < count)
        for i in range(0, count, 100)
    ]
    replies = [*PRE, *history_reads(*pages), response(200, ITEM)]
    with running(tmp_path, ISSUE, replies) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        result = await publisher.publish_once()

    assert (result.status, result.number) == ("observed", 3)
    assert len(host.queries) == (18 if count == 1347 else 40)
    assert host.reads[-1] == ISSUES + "/3"
    assert not host.writes
    assert not host.replies
    assert host.headers == ["Bearer " + PAT] * (len(host.queries) + len(PRE) + 1)
    for request in host.queries:
        query = str(request["query"])
        assert request.keys() == {"query", "variables"}
        assert "followRenames: false" in query
        assert "states: [OPEN, CLOSED]" in query
        assert "field: CREATED_AT, direction: ASC" in query
        assert "nodes { __typename fullDatabaseId number createdAt body }" in query
        assert "issues(first: 100, after:" in query
        assert "pullRequests" not in query
        assert "mutation" not in query
        assert "search(" not in query
        assert "labels" not in query
        assert "weekly" not in str(request)
    starts = [None, *(f"opaque+/{end + 3}=" for end in range(100, count, 100))]
    for index, cursor in enumerate(starts):
        assert host.queries[index]["variables"] == {
            "owner": "team",
            "name": "widgets",
            "after": cursor,
        }
    for group, request in enumerate(host.queries[len(starts) :]):
        batch = starts[group * 4 : group * 4 + 4]
        assert request["variables"] == {
            "owner": "team",
            "name": "widgets",
            "useB": len(batch) > 1,
            "useC": len(batch) > 2,
            "useD": len(batch) > 3,
            **dict(zip("abcd", batch, strict=False)),
        }


@pytest.mark.asyncio
async def test_history_stops_at_page_limit_even_with_a_match(tmp_path: Path) -> None:
    first = issue_page(
        issue_node(3, BODY),
        *(issue_node(n) for n in range(4, 103)),
        total=3201,
        more=True,
    )
    with running(tmp_path, ISSUE, [*PRE, history_reply(issues=first)]) as (
        host,
        binding,
    ):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        result = await publisher.publish_once()

    assert result.status == "unknown"
    assert len(host.queries) == 1
    assert not host.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("edited", [False, True])
async def test_cross_run_key_matches_original_marker(
    tmp_path: Path, edited: bool
) -> None:
    later = INTENT.model_copy(update={"run_id": "1" * 26})
    item: JsonObject = {**ITEM, "labels": [{"name": "triaged"}]} if edited else ITEM
    with running(
        tmp_path, ISSUE, [*PRE, *single_history(item), response(200, item)]
    ) as (host, binding):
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
        [Reply(200, EMPTY[0].body, ("more",))],
        [Reply(200, EMPTY[0].body, ("next", "next"))],
        [Reply(200, EMPTY[0].body, ('<https://host/?page=3>; rel="next"',))],
        [Reply(200, EMPTY[0].body, ('<https://host/?page=2>; rel="last"',))],
        [
            Reply(
                200,
                b'{"errors":[{"message":"private-history-error"}],' + EMPTY[0].body[1:],
            )
        ],
        [Reply(200, b'{"errors":[],' + EMPTY[0].body[1:])],
        [Reply(200, EMPTY[0].body.replace(b'"32"', b'"33"'))],
        [Reply(200, EMPTY[0].body.replace(b"team/widgets", b"other/widgets"))],
        [response(200, {"data": {"repository": None}})],
        [history_reply(issues=issue_page(issue_node(3), issue_node(3)))],
        [
            history_reply(
                issues=issue_page(issue_node(3), {**issue_node(3), "number": 4})
            )
        ],
        [
            history_reply(
                issues=issue_page(
                    issue_node(3),
                    {**issue_node(4), "createdAt": "2026-01-01T00:00:00Z"},
                )
            )
        ],
        [history_reply(issues=issue_page(total=1, more=True))],
        [history_reply(issues=issue_page(issue_node(3), total=101, more=True))],
        [history_reply(issues=issue_page(issue_node(3), more=True))],
        [
            history_reply(
                issues=issue_page({**issue_node(3), "__typename": "PullRequest"})
            )
        ],
        [history_reply(issues=issue_page({**issue_node(3), "body": None}))],
        [history_reply(issues=issue_page({**issue_node(3), "number": True}))],
        [history_reply(issues=issue_page({**issue_node(3), "fullDatabaseId": "03"}))],
        [
            history_reply(
                issues=issue_page(
                    {**issue_node(3), "createdAt": "2026-02-30T00:00:00Z"}
                )
            )
        ],
        [history_reply(issues={**issue_page(), "totalCount": False})],
        [history_reply(issues={**issue_page(), "pageInfo": {"hasNextPage": False}})],
        [
            history_reply(
                issues={
                    **issue_page(),
                    "pageInfo": {"hasNextPage": 0, "endCursor": None},
                }
            )
        ],
        [
            history_reply(
                issues={
                    **issue_page(issue_node(3)),
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            )
        ],
        [EMPTY[0], history_reply(b=issue_page())],
        [EMPTY[0], history_reply(a=issue_page(), b=issue_page())],
        [EMPTY[0], Reply(200, b'{"errors":[{}],' + EMPTY[1].body[1:])],
        [EMPTY[0], refused(429)],
        [EMPTY[0], Reply(201, EMPTY[1].body)],
        [*single_history(ITEM), refused(404)],
        [*single_history(ITEM), response(200, ITEM, ("next",))],
        [*single_history(ITEM), response(200, {**ITEM, "pull_request": {}})],
        [*single_history(ITEM), response(200, {**ITEM, "id": 8})],
        [*single_history(ITEM), response(200, {**ITEM, "user": None})],
        [*single_history(ITEM), response(200, {**ITEM, "title": "Edited"})],
        [
            *single_history(ITEM),
            response(
                200,
                {
                    **ITEM,
                    "number": 4,
                    "html_url": "https://github.com/team/widgets/issues/4",
                },
            ),
        ],
        [history_reply(issues=issue_page(issue_node(3, BODY), issue_node(4, BODY)))],
        [history_reply(issues=issue_page({}))],
        [*single_history(ITEM), response(200, {**ITEM, "user": {"id": 44}})],
        [*single_history(ITEM), response(200, {**ITEM, "labels": []})],
        [*single_history(ITEM), response(200, {**ITEM, "body": BODY + "broken"})],
        [
            *single_history(ITEM),
            response(
                200, {**ITEM, "html_url": "https://github.com/other/repo/issues/3"}
            ),
        ],
    ],
)
async def test_incomplete_or_conflicting_history_stops_creation(
    tmp_path: Path, history: list[Reply]
) -> None:
    with running(tmp_path, ISSUE, [*PRE, *history, USER, REPO, *history]) as (
        host,
        binding,
    ):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        result = await publisher.publish_once()
        lookup = await publisher.lookup_readonly()

    assert result.status == lookup.status == "unknown"
    assert not host.replies
    assert host.writes == []
    assert "private" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_lost_create_recovered_without_resending(tmp_path: Path) -> None:
    replies = [
        *PRE,
        *EMPTY,
        None,
        *PRE,
        *EMPTY,
        USER,
        REPO,
        *MATCH,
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed",
    [
        issue_page(),
        issue_page(issue_node(1), issue_node(2)),
        issue_page(issue_node(1, "edited")),
        issue_page(issue_node(1, BODY)),
        issue_page({**issue_node(1), "fullDatabaseId": "918273"}),
        issue_page({**issue_node(1), "number": 99}),
        {
            **issue_page(issue_node(1)),
            "pageInfo": {"endCursor": "new", "hasNextPage": False},
        },
    ],
)
async def test_drift_between_complete_reads_blocks_creation(
    tmp_path: Path, changed: JsonObject
) -> None:
    replies = [
        *PRE,
        history_reply(issues=issue_page(issue_node(1))),
        history_reply(a=changed),
    ]
    with running(tmp_path, ISSUE, replies) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        result = await publisher.publish_once()

    assert result.status == "unknown"
    assert not host.writes
    assert not host.replies


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["duplicate", "cursor", "count", "short", "edit"])
async def test_early_match_never_short_circuits_history(
    tmp_path: Path, fault: str
) -> None:
    first = issue_page(
        issue_node(3, BODY),
        *(issue_node(i) for i in range(4, 103)),
        total=101,
        more=True,
    )
    last = issue_page(issue_node(103, BODY if fault == "duplicate" else ""), total=101)
    if fault == "cursor":
        last["pageInfo"] = {"endCursor": "opaque+/102=", "hasNextPage": False}
    elif fault == "count":
        last = issue_page(issue_node(103), issue_node(104), total=102)
    elif fault == "short":
        last = issue_page(total=101)
    replies = [*PRE, history_reply(issues=first), history_reply(issues=last)]
    if fault == "edit":
        replies.append(
            history_reply(a=first, b=issue_page(issue_node(103, "edited"), total=101))
        )
    with running(tmp_path, ISSUE, replies) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        result = await publisher.publish_once()

    assert result.status == "unknown"
    assert not host.writes
    assert not host.replies


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix",
    ["<!-- kora:intent:" + "a" * 64 + " -->", "<!-- kora:dedup:" + "b" * 64 + " -->"],
)
async def test_competing_prior_markers_refuse_reuse(
    tmp_path: Path, prefix: str
) -> None:
    later = INTENT.model_copy(update={"run_id": "1" * 26})
    item: JsonObject = {**ITEM, "body": prefix + "\n" + BODY}
    replies = [*PRE, *single_history(item), response(200, item)]
    with running(tmp_path, ISSUE, replies) as (host, binding):
        publisher = binding.prepare(later, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        result = await publisher.publish_once()

    assert result.status == "unknown"
    assert not host.writes


@pytest.mark.asyncio
async def test_recovery_cannot_adopt_another_intent_by_key(tmp_path: Path) -> None:
    later = INTENT.model_copy(update={"run_id": "1" * 26})
    replies = [
        *PRE,
        *EMPTY,
        None,
        USER,
        REPO,
        *single_history(ITEM),
        USER,
        REPO,
        *MATCH,
    ]
    with running(tmp_path, ISSUE, replies) as (host, binding):
        publisher = binding.prepare(later, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        lost = await publisher.publish_once()
        recovery = await publisher.lookup_readonly()
        prior = await publisher.lookup_readonly(prior=True)

    assert lost.status == recovery.status == "unknown"
    assert (prior.status, prior.number) == ("observed", 3)
    assert len(host.writes) == 1
    assert not host.replies


@pytest.mark.asyncio
async def test_stop_after_last_recheck_prevents_the_create(tmp_path: Path) -> None:
    with running(tmp_path, ISSUE, [*PRE, *EMPTY]) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        def check() -> None:
            if len(host.queries) == 2:
                raise Unproven

        result = await publisher.publish_once(check=check)

    assert result.status == "unknown"
    assert not publisher.attempted.is_set()
    assert not host.replies
    assert not host.writes


@pytest.mark.asyncio
async def test_keyless_creation_requires_both_complete_reads(tmp_path: Path) -> None:
    intent = intent_for(ISSUE, PAYLOAD)
    item: JsonObject = {
        **ITEM,
        "body": f"A report\n\n<!-- kora:intent:{intent.digest()} -->",
    }
    pages = [
        issue_page(*(issue_node(i) for i in range(4, 104)), total=101, more=True),
        issue_page(issue_node(104), total=101),
    ]
    replies = [
        *PRE,
        *history_reads(*pages),
        response(201, item),
        USER,
        REPO,
        *single_history(item),
        response(200, item),
    ]
    with running(tmp_path, ISSUE, replies) as (host, binding):
        publisher = binding.prepare(intent, PAYLOAD)
        assert isinstance(publisher, GitHubIssue)

        created = await publisher.publish_once()
        observed = await publisher.lookup_readonly()

    created.verify(intent, "created")
    observed.verify(intent, "observed")
    assert len(host.queries) == 5
    assert not host.replies
    assert host.writes == [
        (
            ISSUES,
            {
                "title": "Checked",
                "body": item["body"],
                "labels": ["bug", "needs triage"],
            },
        )
    ]
