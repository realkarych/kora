import json
import ssl
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key
from pydantic import ValidationError

from kora.conformance.capture import Capture, captured
from kora.conformance.common import CONFORMANCE_COMPONENT
from kora.engine.publication_authority import review_question
from kora.ir.json import JsonObject
from kora.models.action_status import PublicationAction
from kora.observability import Level, LoggingSettings
from kora.plugins.publisher.live import App, GitHubTools, live_binding, live_bindings
from kora.plugins.publisher.offline import Simulation
from kora.plugins.publisher.telegram import Telegram
from kora.plugins.vcs.git.github_app import assertion
from kora.plugins.vcs.git.github_http import (
    ISSUE_HISTORY,
    ISSUE_RECHECK,
    GitHubTransportError,
    github_exchange,
)
from kora.protocols.publisher import (
    Binding,
    ConfluenceTarget,
    Destination,
    GitHubIssueTarget,
    Grant,
    PublicationIntent,
    PublisherCatalog,
    PublisherRefused,
    PublisherReply,
    RepositoryTarget,
    TelegramTarget,
    UnsupportedLiveProviderError,
)
from kora.protocols.secret_value import SecretRevealRefused
from kora.protocols.time import SystemClock
from tests.plugins.publisher.issue_history import single_history
from tests.support.github_host import (
    GitHubState,
    PublishedGit,
    Reply,
    github_host,
    response,
)
from tests.support.https_fixture import create_authority

TOOLS = GitHubTools(github_exchange, GitHubTransportError, assertion)
PAT = "github_pat_" + "a" * 82
BOT = "123456:" + "z" * 35
KEY = "0" * 26
ROOT = "/repos/team/widgets"
BASE = "a" * 40
ISSUE = GitHubIssueTarget(
    name="github_issue:tracker",
    repo="team/widgets",
    repository_id="32",
    account_id="45",
    allowed_labels=("bug", "needs triage"),
    notify_mentions=("alice", "bob"),
    require_approval=False,
    personal_direct=True,
)
PR = RepositoryTarget(
    kind="github",
    name="github:reviews",
    repo=ISSUE.repo,
    repository_id="32",
    account_id="45",
    base_branch="main",
    require_approval=False,
    personal_direct=True,
)
CHAT = TelegramTarget(
    name="telegram:alerts",
    chat_id="-91",
    max_bytes=16,
    require_approval=False,
    personal_direct=True,
)
REPO = response(200, {"id": 32, "full_name": "team/widgets"})
USER = response(200, {"id": 45})


@contextmanager
def logs() -> Generator[Capture]:
    with captured(
        CONFORMANCE_COMPONENT,
        LoggingSettings(level=Level.DEBUG),
        "publishers",
        SystemClock().now,
    ) as capture:
        yield capture


def intent_for(
    target: Destination,
    payload: bytes,
    *,
    commit: str | None = None,
    base: str = BASE,
    key: str | None = None,
) -> PublicationIntent:
    return PublicationIntent(
        grant=Grant(
            namespace_id=KEY,
            graph_id=KEY,
            graph_version_id=KEY,
            step="publish",
            destination=target.name,
        ),
        target=target,
        run_id=KEY,
        node_id=KEY,
        approval_id=None,
        approval_revision=None,
        artifact_id=KEY,
        artifact_digest=sha256(payload).hexdigest(),
        checks={"verified": "b" * 64},
        commit=commit,
        base_commit=base if commit else None,
        dedup_key=key,
    )


class Host(GitHubState):
    def __init__(self, root: Path, replies: Sequence[Reply | None]) -> None:
        super().__init__(PublishedGit(root, "", "", ""))
        self.replies = list(replies)
        self.reads: list[str] = []
        self.writes: list[tuple[str, JsonObject]] = []
        self.headers: list[str] = []
        self.queries: list[JsonObject] = []

    def get(self, path: str, authorization: str, origin: str) -> Reply:
        self.headers.append(authorization)
        self.reads.append(path)
        reply = self.replies.pop(0)
        assert reply is not None
        return reply

    def record_query(self, payload: JsonObject) -> None:
        assert payload.keys() == {"query", "variables"}
        assert payload["query"] in (ISSUE_HISTORY, ISSUE_RECHECK)
        self.queries.append(payload)

    def post(self, path: str, authorization: str, payload: JsonObject) -> Reply | None:
        self.headers.append(authorization)
        if path == "/graphql":
            self.record_query(payload)
        else:
            self.writes.append((path, payload))
        return self.replies.pop(0)


@contextmanager
def running(
    root: Path,
    target: Destination,
    replies: Sequence[Reply | None],
    *,
    app: App | None = None,
    pem: str = "",
) -> Generator[tuple[Host, Binding]]:
    authority = create_authority(root)
    state = Host(root, replies)
    with logs() as capture, github_host(state, root / "server.pem") as server:
        secret = BOT if isinstance(target, TelegramTarget) else pem if app else PAT
        binding = live_binding(
            target,
            capture.scope.admit(secret),
            capture.diagnostics,
            github=TOOLS,
            app=app,
            api_origin=server.origin,
            tls=ssl.create_default_context(cafile=authority.bundle),
        )
        yield state, binding
    diagnostics = capture.reader.data.decode()
    assert secret not in diagnostics
    assert "private-history-error" not in diagnostics
    assert "opaque+/" not in diagnostics
    assert "query IssueHistory" not in diagnostics


def test_team_rejects_personal_bindings_and_issue_review() -> None:
    approved_issue = ISSUE.model_copy(
        update={"personal_direct": False, "require_approval": True}
    )

    for target in (PR, CHAT, approved_issue):
        grant = intent_for(ISSUE, b"").grant.model_copy(
            update={"destination": target.name}
        )
        catalog = PublisherCatalog((Simulation(target).binding(),), (grant,))
        with pytest.raises(PublisherRefused):
            catalog.preflight(grant)
    with pytest.raises(PublisherRefused):
        review_question(approved_issue)

    assert approved_issue.require_approval


def test_private_configuration_releases_credentials_and_checks_intent(
    tmp_path: Path,
) -> None:
    path = tmp_path / "publishers.json"
    path.write_text(
        json.dumps(
            {
                "targets": [
                    {"target": target.model_dump(), "secret": secret}
                    for target, secret in ((CHAT, BOT), (PR, PAT), (ISSUE, PAT))
                ]
            }
        )
    )
    path.chmod(0o600)
    intent = intent_for(CHAT, b"checked")

    with (
        logs() as capture,
        live_bindings(path, capture.diagnostics, github=TOOLS) as bindings,
    ):
        binding = bindings[CHAT.name]
        adapter = binding.prepare(intent, b"checked")
        with pytest.raises(PublisherRefused):
            binding.prepare(intent, b"changed")
        with pytest.raises(PublisherRefused):
            bindings[ISSUE.name].prepare(intent, b"checked")

    assert set(bindings) == {CHAT.name, PR.name, ISSUE.name}
    assert isinstance(adapter, Telegram)
    assert BOT not in repr(adapter)

    with pytest.raises(SecretRevealRefused):
        adapter.token.reveal()


@pytest.mark.parametrize("fault", ["public", "symlink", "duplicate", "token", "json"])
def test_config_refuses_unsafe_input(tmp_path: Path, fault: str) -> None:
    path = tmp_path / "publishers.json"
    entry = {"target": CHAT.model_dump(), "secret": PAT if fault == "token" else BOT}
    path.write_text(
        '{"targets":[],"targets":[' + json.dumps(entry) + "]}"
        if fault == "json"
        else json.dumps({"targets": [entry] * (2 if fault == "duplicate" else 1)})
    )
    path.chmod(0o644 if fault == "public" else 0o600)
    if fault == "symlink":
        link = tmp_path / "link"
        link.symlink_to(path)
        path = link

    with (
        logs() as capture,
        pytest.raises(PublisherRefused) as error,
        live_bindings(path, capture.diagnostics),
    ):
        pytest.fail("invalid configuration accepted")

    assert BOT not in str(error.value)


@pytest.mark.parametrize(
    "target",
    [
        ConfluenceTarget(
            name="confluence:test", site="test", space="SPACE", parent_page="1"
        ),
        PR.model_copy(update={"kind": "gitlab", "name": "gitlab:test"}),
    ],
)
def test_unavailable_providers_never_simulate(target: Destination) -> None:
    with logs() as capture:
        secret = capture.scope.admit(PAT)

        with pytest.raises(UnsupportedLiveProviderError) as caught:
            live_binding(target, secret, capture.diagnostics)

        assert isinstance(caught.value, PublisherRefused)


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1:43",
        "https://example.com",
        "https://127.0.0.1:443/secret",
        "https://api.github.com",
    ],
)
def test_custom_tls_requires_loopback(origin: str) -> None:
    with logs() as capture:
        secret = capture.scope.admit(PAT)

        with pytest.raises(PublisherRefused):
            live_binding(
                PR,
                secret,
                capture.diagnostics,
                api_origin=origin,
                tls=ssl.create_default_context(),
                github=TOOLS,
            )


def test_issue_receipt_requires_repository_and_forbids_draft_evidence() -> None:
    intent = intent_for(ISSUE, b"report", key="same-report")
    reply = PublisherReply(
        intent_digest=intent.digest(),
        status="observed",
        number=1,
        url="https://github.com/team/widgets/issues/1",
        account_id="45",
    )

    receipt = PublicationAction.from_reply(
        intent, reply, datetime.now(UTC), deduplicated=True
    )

    assert receipt.action_kind == "github_issue"
    assert receipt.status == "reconciled"
    assert receipt.external_id == ISSUE.repository_id
    assert receipt.bound_commit_sha is receipt.confirmed_draft is None
    assert receipt.dedup_key == "same-report"
    assert receipt.deduplicated
    assert not receipt.dry_run
    for update in (
        {"url": "https://github.com/team/widgets/pull/1"},
        {"external_id": None},
        {"confirmed_draft": True},
        {"bound_commit_sha": BASE},
        {"personal_direct": False},
    ):
        with pytest.raises(ValidationError):
            PublicationAction.model_validate(receipt.model_dump() | update)
    with pytest.raises(PublisherRefused):
        reply.model_copy(update={"account_id": "46"}).verify(intent, "observed")


@pytest.mark.asyncio
@pytest.mark.parametrize("other_repo", [False, True])
async def test_app_mints_single_repo_scoped_installation_token(
    tmp_path: Path, other_repo: bool
) -> None:
    key = generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    app = App(app_id=33, client_id="app-client", installation_id=88)
    payload = b'{"title":"Report","body":"Checked"}'
    intent = intent_for(ISSUE, payload)
    permissions: JsonObject = {"metadata": "read", "issues": "read"}
    token = "ghs_" + "j" * 40
    item: JsonObject = {
        "id": 3_000_000_007,
        "number": 7,
        "html_url": "https://github.com/team/widgets/issues/7",
        "user": {"id": 45},
        "labels": [],
        "title": "Report",
        "body": f"Checked\n\n<!-- kora:intent:{intent.digest()} -->",
    }
    replies = [
        response(200, {"id": 33, "client_id": "app-client"}),
        response(
            200, {"id": 88, "app_id": 33, "target_type": "User", "suspended_at": None}
        ),
        response(
            201,
            {
                "token": token,
                "expires_at": (datetime.now(UTC) + timedelta(minutes=55)).isoformat(),
                "permissions": permissions,
                "repositories": [{"id": 99 if other_repo else 32}],
            },
        ),
        REPO,
        *single_history(item),
        response(200, item),
    ]
    with running(tmp_path, ISSUE, replies, app=app, pem=pem) as (host, binding):
        publisher = binding.prepare(intent, payload)

        result = await publisher.lookup_readonly()

    assert result.status == ("unknown" if other_repo else "observed")
    assert (
        jwt.decode(
            host.headers[0].removeprefix("Bearer "),
            key.public_key(),
            algorithms=["RS256"],
        )["iss"]
        == "app-client"
    )
    assert host.writes == [
        (
            "/app/installations/88/access_tokens",
            {"repository_ids": [32], "permissions": permissions},
        )
    ]
    assert host.headers[3:] == ([] if other_repo else ["Bearer " + token] * 4)
    assert token not in result.model_dump_json()
