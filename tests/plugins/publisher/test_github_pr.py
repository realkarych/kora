from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.action_status import PublicationAction
from kora.plugins.publisher.github_pr import Change, GitHubPR, Signature, VerifiedCommit
from kora.protocols.publisher import PublicationIntent, PublisherRefused
from tests.plugins.publisher.test_live import (
    BASE,
    PAT,
    PR,
    REPO,
    ROOT,
    USER,
    intent_for,
    running,
)
from tests.plugins.vcs.git_support import git
from tests.support.github_host import Reply, refused, response

SIGNATURE = Signature(
    name="Seed Author", email="seed@example.invalid", date="2026-10-20T12:00:00Z"
)
CHANGES = (
    Change(path="src/one", mode="100644", content=b64encode(b"updated\n").decode()),
    Change(path="two", mode="100755", content=b64encode(b"\x00binary\xff").decode()),
    Change(path="old", mode="100644", content=None),
)
COMMIT = VerifiedCommit(
    base_commit=BASE,
    tree="c" * 40,
    message="change\n",
    author=SIGNATURE,
    committer=SIGNATURE,
    changes=CHANGES,
)
PAYLOAD = COMMIT.model_dump_json().encode()
INTENT = intent_for(PR, PAYLOAD, commit=COMMIT.commit, key="bug-42")
MARKER = "<!-- kora:dedup:" + sha256(b"bug-42").hexdigest() + " -->"


def ref(branch: str, sha: str, status: int = 200) -> Reply:
    return response(
        status,
        {"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": sha}},
    )


def draft(intent: PublicationIntent) -> JsonObject:
    return {
        "user": {"id": 45},
        "state": "open",
        "draft": True,
        "number": 7,
        "html_url": "https://github.com/team/widgets/pull/7",
        "head": {"ref": intent.branch, "repo": {"id": 32}, "sha": intent.commit},
        "base": {"ref": "main", "repo": {"id": 32}, "sha": intent.base_commit},
        "body": f"\n\n<!-- kora:intent:{intent.digest()} -->\n{MARKER}",
    }


async def posted_draft(tmp_path: Path, verified: VerifiedCommit) -> JsonObject:
    payload = canonical_bytes(verified.model_dump(mode="json", exclude_unset=True))
    intent = intent_for(PR, payload, commit=verified.commit, key="bug-42")
    digest = sha256(canonical_bytes(intent.model_dump(mode="json"))).hexdigest()
    replies = [
        USER,
        REPO,
        ref("main", BASE),
        ref(intent.branch, verified.commit),
        response(200, []),
        response(201, draft(intent)),
    ]
    with running(tmp_path, PR, replies) as (host, binding):
        publisher = binding.prepare(intent, payload)
        assert isinstance(publisher, GitHubPR)

        result = await publisher.create_request()

    assert result.status == "created"
    result.verify(intent, "created")
    assert result.intent_digest == digest
    assert publisher.api.intent.artifact_digest == sha256(payload).hexdigest()
    assert (
        canonical_bytes(publisher.payload.model_dump(mode="json", exclude_unset=True))
        == payload
    )
    [(path, request)] = host.writes
    assert path == ROOT + "/pulls"
    body = request["body"]
    markers = f"\n\n<!-- kora:intent:{digest} -->\n{MARKER}"
    assert isinstance(body, str)
    assert body.endswith(markers)
    return {"title": request["title"], "body": body.removesuffix(markers)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "title", "body"),
    [
        (
            (Change(path="src/empty_file.py", mode="100644", content=""),),
            "Review changes to src/empty_file.py",
            "1 file written.\n\n- src/empty_file.py (written)",
        ),
        (
            (CHANGES[2],),
            "Review deletion of old",
            "1 file deleted.\n\n- old (deleted)",
        ),
        (
            (
                Change(path="ui/v2/card.test.vue", mode="100644", content=""),
                Change(path=".github/workflows/ci-2.yml", mode="100644", content=""),
            ),
            "Review changes to .github/workflows/ci-2.yml (+1 file)",
            "2 files written.\n\n"
            "- .github/workflows/ci-2.yml (written)\n- ui/v2/card.test.vue (written)",
        ),
        (
            CHANGES,
            "Review changes to old (+2 files)",
            "2 files written, 1 file deleted.\n\n"
            "- old (deleted)\n- src/one (written)\n- two (written)",
        ),
        (
            (Change(path="@team", mode="100644", content=None),),
            "Review changes to 1 file ({head})",
            "1 file deleted.",
        ),
        (
            tuple(
                Change(path=f"file{i:02d}.txt", mode="100644", content="")
                for i in range(13)
            ),
            "Review changes to file00.txt (+12 files)",
            "13 files written.\n\n"
            + "\n".join(f"- file{i:02d}.txt (written)" for i in range(13)),
        ),
    ],
)
async def test_draft_describes_only_verified_changes(
    tmp_path: Path, changes: tuple[Change, ...], title: str, body: str
) -> None:
    verified = COMMIT.model_copy(
        update={
            "changes": changes,
            "message": "Private output @someone #37 /home/user https://example.org",
        }
    )

    request = await posted_draft(tmp_path, verified)

    head = verified.commit[:8]
    assert request == {
        "title": title.format(head=head),
        "body": f"Base {BASE[:8]} → head {head}\n\n{body}",
    }


def test_largest_safe_change_list_fits_draft_limits(tmp_path: Path) -> None:
    paths = [f"src/{i:03d}/{'a' * 88}" for i in range(256)]
    changes = tuple(Change(path=p, mode="100644", content="") for p in reversed(paths))
    verified = COMMIT.model_copy(update={"changes": changes})
    payload = canonical_bytes(verified.model_dump(mode="json", exclude_unset=True))
    intent = intent_for(PR, payload, commit=verified.commit, key="bug-42")
    with running(tmp_path, PR, []) as (host, binding):
        publisher = binding.prepare(intent, payload)
        assert isinstance(publisher, GitHubPR)

        title, body = publisher.draft_text()

    assert title == f"Review changes to {paths[0]} (+255 files)"
    assert len(title) <= 256
    assert len((body + "\n\n" + publisher.api.markers).encode()) <= 65000
    assert body.splitlines()[4:] == [f"- {path} (written)" for path in paths]
    assert host.reads == host.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "@someone",
        "src/#123",
        "GH-123",
        "a`b",
        "```",
        "<!-- kora:intent:fake -->",
        "www.example.org",
        "docs/WWW.example.org",
        "https:example.org",
        "example.com/link",
        "[label](target)",
        "<b>html",
        "__bold__",
        "run_" + "0" * 26,
        "a/" * 100 + "b",
    ],
)
async def test_one_unsafe_path_hides_every_path(tmp_path: Path, path: str) -> None:
    unsafe = Change(path=path, mode="100644", content=None)
    verified = COMMIT.model_copy(update={"changes": (CHANGES[0], unsafe)})

    request = await posted_draft(tmp_path, verified)

    assert request == {
        "title": f"Review changes to 2 files ({verified.commit[:8]})",
        "body": (
            f"Base {BASE[:8]} → head {verified.commit[:8]}\n\n"
            "1 file written, 1 file deleted."
        ),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"title": "A supplied title", "body": "  First line\n\nSecond line\n"},
        {"title": "A supplied title"},
        {"body": "An explicit body"},
        {"body": ""},
        {"title": "Review checked changes"},
    ],
)
async def test_explicit_draft_text_is_preserved(
    tmp_path: Path, fields: dict[str, str]
) -> None:
    verified = COMMIT.model_copy(update=fields)

    request = await posted_draft(tmp_path, verified)

    assert request == {"title": verified.title, "body": verified.body}


@pytest.mark.asyncio
async def test_verified_git_objects_publish_once_then_open_draft(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()

    def local(*args: str) -> str:
        return git(tmp_path, *args, cwd=root)

    local("init", "-q")
    (root / "old").write_text("old")
    (root / "src").mkdir()
    (root / "src/one").write_text("before")
    local("add", ".")
    local("commit", "-qm", "base")
    base = local("rev-parse", "HEAD")
    before = local("rev-parse", "HEAD^{tree}")
    (root / "old").unlink()
    (root / "src/one").write_bytes(b"updated\n")
    (root / "two").write_bytes(b"\x00binary\xff")
    (root / "two").chmod(0o755)
    local("add", ".")
    local("commit", "-qm", "change")
    head = local("rev-parse", "HEAD")
    tree = local("rev-parse", "HEAD^{tree}")
    blobs = [local("rev-parse", "HEAD:" + entry.path) for entry in CHANGES[:-1]]
    verified = COMMIT.model_copy(update={"base_commit": base, "tree": tree})
    payload = verified.model_dump_json().encode()
    intent = intent_for(PR, payload, commit=head, base=base, key="bug-42")
    tip, branch = ref("main", base), ref(intent.branch, head)
    record = draft(intent)
    replies = [
        USER,
        REPO,
        tip,
        refused(404),
        response(200, {"sha": base, "tree": {"sha": before}}),
        *(response(201, {"sha": sha}) for sha in blobs),
        response(201, {"sha": tree}),
        response(201, {"sha": head, "tree": {"sha": tree}, "parents": [{"sha": base}]}),
        REPO,
        tip,
        refused(404),
        ref(intent.branch, head, 201),
        tip,
        branch,
        USER,
        REPO,
        tip,
        branch,
        USER,
        REPO,
        tip,
        branch,
        response(200, []),
        response(201, record),
        USER,
        REPO,
        tip,
        branch,
        response(200, [record]),
        USER,
        REPO,
        response(200, [record]),
    ]
    with running(tmp_path, PR, replies) as (host, binding):
        publisher = binding.prepare(intent, payload)
        assert isinstance(publisher, GitHubPR)

        published = await publisher.publish_ref()
        repeated = await publisher.publish_ref()
        created = await publisher.create_request()
        existing = await publisher.create_request()
        observed = await publisher.lookup_readonly()

    published.verify(intent, "published")
    assert repeated.status == "refused"
    created.verify(intent, "created")
    observed.verify(intent, "observed")
    assert existing == observed
    assert observed.number == 7
    assert [path.removeprefix(ROOT) for path, _ in host.writes] == [
        "/git/blobs",
        "/git/blobs",
        "/git/trees",
        "/git/commits",
        "/git/refs",
        "/pulls",
    ]
    assert host.writes[2][1]["tree"] == [
        {"path": entry.path, "mode": entry.mode, "type": "blob", "sha": sha}
        for entry, sha in zip(CHANGES, [*blobs, None], strict=True)
    ]
    assert host.writes[4][1] == {"ref": "refs/heads/" + intent.branch, "sha": head}
    assert host.writes[5][1] == {
        "title": verified.title,
        "body": record["body"],
        "draft": True,
        "base": "main",
        "head": intent.branch,
    }
    assert parse_qs(urlsplit(host.reads[-1]).query) == {
        "state": ["all"],
        "head": ["team:" + intent.branch],
        "base": ["main"],
        "per_page": ["100"],
    }
    assert set(host.headers) == {"Bearer " + PAT}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies",
    [
        [response(200, {"id": 46})],
        [USER, response(200, {"id": 33})],
        [USER, REPO, ref("main", "b" * 40), response(200, {"status": "diverged"})],
        [USER, REPO, ref("main", BASE), ref(INTENT.branch, "b" * 40)],
    ],
)
async def test_identity_base_and_ref_conflicts_prevent_writes(
    tmp_path: Path, replies: list[Reply]
) -> None:
    with running(tmp_path, PR, replies) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubPR)

        result = await publisher.publish_ref()

    assert result.status == "refused"
    assert host.writes == []


@pytest.mark.asyncio
async def test_newer_base_must_contain_pinned_commit_and_blob_must_match(
    tmp_path: Path,
) -> None:
    tip = "d" * 40
    replies = [
        USER,
        REPO,
        ref("main", tip),
        response(
            200,
            {
                "status": "ahead",
                "base_commit": {"sha": BASE},
                "merge_base_commit": {"sha": BASE},
            },
        ),
        refused(404),
        response(200, {"sha": BASE, "tree": {"sha": "f" * 40}}),
        response(201, {"sha": "e" * 40}),
    ]
    with running(tmp_path, PR, replies) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubPR)

        result = await publisher.publish_ref()

    assert result.status == "unknown"
    assert host.reads[3] == f"{ROOT}/compare/{BASE}...{tip}?per_page=1"
    assert [path for path, _ in host.writes] == [ROOT + "/git/blobs"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"state": "closed"},
        {"draft": False},
        {"number": True},
        {"body": ""},
        {"user": {"id": 46}},
        {"head": {"ref": INTENT.branch, "repo": {"id": 32}, "sha": BASE}},
        {"base": {"ref": "main", "repo": {"id": 33}}},
        {"base": {"ref": "master", "repo": {"id": 32}}},
        {"html_url": "https://example.org/pull/7"},
    ],
)
async def test_creation_and_lookup_reject_unverified_drafts(
    tmp_path: Path, change: JsonObject
) -> None:
    item = draft(INTENT) | change
    replies = [
        USER,
        REPO,
        ref("main", BASE),
        ref(INTENT.branch, COMMIT.commit),
        response(200, []),
        response(201, item),
        USER,
        REPO,
        response(200, [item]),
    ]
    with running(tmp_path, PR, replies) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubPR)

        created = await publisher.create_request()
        lookup = await publisher.lookup_readonly()

    assert created.status == lookup.status == "unknown"
    assert len(host.writes) == 1
    assert host.writes[0][1]["draft"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history",
    [response(200, [], ("more",)), response(200, [draft(INTENT), draft(INTENT)])],
)
async def test_ambiguous_history_prevents_draft_and_dedup(
    tmp_path: Path, history: Reply
) -> None:
    replies = [
        USER,
        REPO,
        ref("main", BASE),
        ref(INTENT.branch, COMMIT.commit),
        history,
        USER,
        REPO,
        history,
        USER,
        REPO,
        history,
    ]
    with running(tmp_path, PR, replies) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubPR)

        created = await publisher.create_request()
        lookup = await publisher.lookup_readonly()
        existing = await publisher.find_existing_by_dedup_key("bug-42")

    assert existing is not None
    assert created.status == lookup.status == existing.status == "unknown"
    assert not host.writes


@pytest.mark.asyncio
async def test_cross_run_dedup_distinguishes_absence_and_verified_draft(
    tmp_path: Path,
) -> None:
    later = INTENT.model_copy(update={"run_id": "1" * 26})
    replies = [
        USER,
        REPO,
        response(200, []),
        USER,
        REPO,
        response(200, [draft(INTENT)]),
    ]
    with running(tmp_path, PR, replies) as (host, binding):
        publisher = binding.prepare(later, PAYLOAD)
        assert isinstance(publisher, GitHubPR)

        missing = await publisher.find_existing_by_dedup_key("bug-42")
        existing = await publisher.find_existing_by_dedup_key("bug-42")

    assert missing is None
    assert existing is not None
    existing.verify(later, "observed")
    assert existing.number == 7
    assert not host.writes


@pytest.mark.asyncio
async def test_cross_run_dedup_reports_existing_head_without_publishing(
    tmp_path: Path,
) -> None:
    candidate = COMMIT.model_copy(update={"message": "second run"})
    payload = candidate.model_dump_json().encode()
    later = intent_for(PR, payload, commit=candidate.commit, key="bug-42").model_copy(
        update={"run_id": "1" * 26}
    )
    history = response(200, [draft(INTENT)])
    replies = [USER, REPO, history, USER, REPO, history]
    with running(tmp_path, PR, replies) as (host, binding):
        publisher = binding.prepare(later, payload)
        assert isinstance(publisher, GitHubPR)

        existing = await publisher.find_existing_by_dedup_key("bug-42")
        ordinary = await publisher.lookup_readonly()

    assert existing is not None
    assert existing.status == "observed"
    assert existing.number == 7
    assert existing.head_sha == INTENT.commit != later.commit
    assert ordinary.status == "unknown"
    assert not host.writes
    receipt = PublicationAction.from_reply(
        later, existing, datetime.now(UTC), deduplicated=True
    )
    assert receipt.bound_commit_sha == later.commit
    assert receipt.observed_head_sha == INTENT.commit
    with pytest.raises(PublisherRefused):
        existing.verify(later, "observed")
    for update in (
        {"deduplicated": False},
        {"dedup_key": None},
        {"status": "created"},
        {"observed_head_sha": None},
    ):
        with pytest.raises(ValidationError):
            PublicationAction.model_validate(receipt.model_dump() | update)


@pytest.mark.asyncio
@pytest.mark.parametrize("sha", [None, "invalid", "b" * 64])
async def test_cross_run_dedup_requires_a_valid_head(
    tmp_path: Path, sha: str | None
) -> None:
    item = draft(INTENT)
    item["head"] = {"ref": INTENT.branch, "repo": {"id": 32}, "sha": sha}
    with running(tmp_path, PR, [USER, REPO, response(200, [item])]) as (host, binding):
        publisher = binding.prepare(INTENT, PAYLOAD)
        assert isinstance(publisher, GitHubPR)

        existing = await publisher.find_existing_by_dedup_key("bug-42")

    assert existing is not None
    assert existing.status == "unknown"
    assert not host.writes


@pytest.mark.parametrize(
    "payload",
    [
        b'{"private":',
        b'{"message":"private"}',
        PAYLOAD.replace(b64encode(b"updated\n"), b"private!"),
        PAYLOAD.replace(b"2026-10-20", b"2026-13-32"),
    ],
)
def test_invalid_commit_payload_is_refused_privately(
    tmp_path: Path, payload: bytes
) -> None:
    with running(tmp_path, PR, []) as (host, binding):
        intent = intent_for(PR, payload, commit=COMMIT.commit)

        with pytest.raises(PublisherRefused) as error:
            binding.prepare(intent, payload)

    assert str(error.value) == str(PublisherRefused())
    assert error.value.__suppress_context__
    assert host.reads == host.writes == []


def test_changed_commit_fails_before_network(tmp_path: Path) -> None:
    with running(tmp_path, PR, []) as (host, binding):
        changed = INTENT.model_copy(update={"commit": "f" * 40})

        with pytest.raises(PublisherRefused):
            binding.prepare(changed, PAYLOAD)

    assert not host.reads
