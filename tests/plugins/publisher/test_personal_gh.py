import asyncio
import json
import os
import ssl
import sys
from collections.abc import Generator
from contextlib import AbstractAsyncContextManager, contextmanager
from pathlib import Path

import pytest

from kora.ir.json import JsonObject
from kora.plugins.publisher.github_issue import GitHubIssue
from kora.plugins.publisher.github_pr import GitHubPR
from kora.plugins.publisher.live import (
    GITHUB,
    Exchange,
    GitHubTools,
    live_bindings,
)
from kora.plugins.vcs.git.github_http import GitHubTransportError, github_exchange
from kora.protocols.publisher import (
    Binding,
    Destination,
    GitHubIssueTarget,
    PublisherRefused,
)
from kora.protocols.secret_value import SecretRevealRefused, SecretValue
from kora.standalone.personal_github import gh_exchange
from tests.plugins.publisher import test_github_issue as issues
from tests.plugins.publisher import test_github_pr as drafts
from tests.plugins.publisher.test_live import (
    CHAT,
    ISSUE,
    PAT,
    PR,
    REPO,
    ROOT,
    TOOLS,
    Host,
    intent_for,
    logs,
)
from tests.support.github_host import Reply, github_host, response
from tests.support.https_fixture import create_authority

ACCOUNT = response(200, {"id": 45, "login": "operator"})
SUCCESS = 'print("gho_" + "z" * 36)'
FAKE_TOKEN = "gho_" + "z" * 36


def executable(
    root: Path, script: str = SUCCESS, interpreter: str = sys.executable
) -> Path:
    binary = root / "gh"
    binary.write_text(
        f"#!{interpreter} -I\n"
        "import os, sys\n"
        "assert sys.argv[1:] == ['auth', 'token', '--hostname', 'github.com', "
        "'--user', 'operator']\n"
        "assert os.getcwd() == '/'\n"
        "assert os.environ['GH_PROMPT_DISABLED'] == '1'\n"
        "assert os.environ['GH_TELEMETRY'] == '0'\n"
        "assert os.environ['PATH'] == '/usr/bin:/bin'\n"
        "assert not {'GH_HOST', 'GH_TOKEN', 'GITHUB_TOKEN', 'GH_CONFIG_DIR', "
        "'GH_DEBUG', 'KORA_PERSONAL_PUBLISHERS', 'HTTPS_PROXY'} & os.environ.keys()\n"
        "assert sys.stdin.read() == ''\n"
        "print('private-error-detail', file=sys.stderr)\n" + script + "\n"
    )
    binary.chmod(0o700)
    return binary


def config(
    root: Path, binary: Path, target: Destination = ISSUE, /, **changes: object
) -> Path:
    operations = ["drafts"] if target == PR else ["issues"]
    if isinstance(target, GitHubIssueTarget) and target.notify_mentions:
        operations.append("mentions")
    gh = {
        "hostname": "github.com",
        "executable": str(binary),
        "user": "operator",
        "operations": operations,
        **changes,
    }
    entry = {"target": target.model_dump(mode="json"), "gh": gh}
    path = root / "publishers.json"
    path.write_text(json.dumps({"targets": [entry]}))
    path.chmod(0o600)
    return path


@contextmanager
def authorized(
    root: Path,
    replies: list[Reply],
    *,
    script: str = SUCCESS,
    target: Destination = ISSUE,
    interpreter: str = sys.executable,
) -> Generator[tuple[Host, Binding]]:
    binary = executable(root, script, interpreter)
    path = config(root, binary, target)
    authority = create_authority(root)
    tls = ssl.create_default_context(cafile=authority.bundle)
    host = Host(root, replies)
    tokens: list[SecretValue] = []
    with logs() as capture, github_host(host, root / "server.pem") as server:

        def exchange(
            origin: str, context: ssl.SSLContext, token: SecretValue
        ) -> AbstractAsyncContextManager[Exchange]:
            assert origin == GITHUB
            assert context.check_hostname
            assert context.verify_mode == ssl.CERT_REQUIRED
            tokens.append(token)
            return github_exchange(server.origin, tls, token)

        tools = GitHubTools(exchange, GitHubTransportError, gh=gh_exchange)
        with live_bindings(path, capture.diagnostics, github=tools) as bindings:
            yield host, bindings[target.name]
    for token in tokens:
        with pytest.raises(SecretRevealRefused):
            token.reveal()
    assert FAKE_TOKEN not in capture.reader.data.decode()
    assert PAT not in capture.reader.data.decode()
    assert "private-error-detail" not in capture.reader.data.decode()
    assert FAKE_TOKEN not in path.read_text()
    assert FAKE_TOKEN not in repr(bindings)


@pytest.mark.asyncio
async def test_explicit_gh_checks_identity_for_each_issue_operation(
    tmp_path: Path,
) -> None:
    comment: JsonObject = {
        "user": {"id": 45},
        "body": f"@alice @bob\n\n<!-- kora:notify:{issues.INTENT.digest()} -->",
    }
    replies = [
        ACCOUNT,
        REPO,
        *issues.PRE[2:],
        *issues.EMPTY,
        response(201, issues.ITEM),
        ACCOUNT,
        REPO,
        *issues.MATCH,
        ACCOUNT,
        REPO,
        response(200, issues.ITEM),
        response(200, []),
        response(201, comment),
        response(200, {"id": 46, "login": "operator"}),
    ]
    script = "with open(__file__ + '.calls', 'a') as f: f.write('+')\n" + SUCCESS
    with authorized(tmp_path, replies, script=script) as (host, binding):
        adapter = binding.prepare(issues.INTENT, issues.PAYLOAD)
        assert isinstance(adapter, GitHubIssue)

        created = await adapter.publish_once()
        observed = await adapter.lookup_readonly()
        notified = await adapter.post_mention_notification(3)
        switched = await adapter.lookup_readonly()
    retired = await adapter.lookup_readonly()

    created.verify(issues.INTENT, "created")
    observed.verify(issues.INTENT, "observed")
    notified.verify(issues.INTENT, "created")
    assert switched.status == retired.status == "unknown"
    assert (tmp_path / "gh.calls").read_text() == "++++"
    assert host.reads.count("/user") == 4
    assert host.reads.count(ROOT) == 3
    assert len(host.queries) == 4
    assert [path for path, _ in host.writes] == [
        issues.ISSUES,
        issues.ISSUES + "/3/comments",
    ]
    assert host.headers == ["Bearer " + FAKE_TOKEN] * len(replies)
    assert not host.replies


@pytest.mark.asyncio
async def test_gh_fine_grained_login_without_mentions(tmp_path: Path) -> None:
    target = ISSUE.model_copy(update={"notify_mentions": ()})
    intent = intent_for(target, issues.PAYLOAD)
    item: JsonObject = {
        **issues.ITEM,
        "body": f"A report\n\n<!-- kora:intent:{intent.digest()} -->",
    }
    replies = [ACCOUNT, REPO, *issues.PRE[2:], *issues.EMPTY, response(201, item)]
    script = 'print("github_pat_" + "a" * 82)'
    with authorized(tmp_path, replies, script=script, target=target) as (host, binding):
        adapter = binding.prepare(intent, issues.PAYLOAD)
        assert isinstance(adapter, GitHubIssue)

        result = await adapter.publish_once()
        denied = await adapter.post_mention_notification(3, recipients=("alice",))

    result.verify(intent, "created")
    assert denied.status == "refused"
    assert host.headers == ["Bearer " + PAT] * len(replies)
    assert [path for path, _ in host.writes] == [issues.ISSUES]


@pytest.mark.asyncio
@pytest.mark.parametrize("base", ["main", "other"])
async def test_gh_draft_checks_pinned_branch_before_writing(
    tmp_path: Path, base: str
) -> None:
    tip = drafts.ref(base, drafts.BASE)
    replies = [ACCOUNT, REPO, tip]
    if base == "main":
        replies.extend(
            [
                drafts.ref(drafts.INTENT.branch, drafts.COMMIT.commit),
                response(200, []),
                response(201, drafts.draft(drafts.INTENT)),
            ]
        )
    with authorized(tmp_path, replies, target=PR) as (host, binding):
        adapter = binding.prepare(drafts.INTENT, drafts.PAYLOAD)
        assert isinstance(adapter, GitHubPR)

        result = await adapter.create_request()

    assert host.reads[:3] == ["/user", ROOT, ROOT + "/git/ref/heads/main"]
    assert not host.replies
    if base == "main":
        result.verify(drafts.INTENT, "created")
        assert [path for path, _ in host.writes] == [ROOT + "/pulls"]
        assert host.writes[0][1]["base"] == "main"
        assert host.writes[0][1]["draft"] is True
    else:
        assert result.status == "unknown"
        assert not host.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies",
    [
        [response(200, {"id": 46, "login": "operator"})],
        [response(200, {"id": 45, "login": "other"})],
        [response(200, {"id": 45})],
        [Reply(200, ACCOUNT.body, ("next",))],
        [ACCOUNT, Reply(200, REPO.body, ("next",))],
        [ACCOUNT, response(200, {"id": 33, "full_name": "team/widgets"})],
        [ACCOUNT, response(200, {"id": 32, "full_name": "team/other"})],
        [ACCOUNT, response(200, {"id": 32})],
    ],
)
async def test_gh_rejects_unverified_account_or_repository(
    tmp_path: Path, replies: list[Reply]
) -> None:
    with authorized(tmp_path, replies) as (host, binding):
        adapter = binding.prepare(issues.INTENT, issues.PAYLOAD)
        assert isinstance(adapter, GitHubIssue)

        reply = await adapter.publish_once()

    assert reply.status == "refused"
    assert not host.replies
    assert not host.queries
    assert not host.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "script",
    [
        "pass",
        'print("private-error-detail")',
        SUCCESS + "\n" + SUCCESS,
        SUCCESS + "\nsys.exit(1)",
        'print("gho_" + "z" * 35)',
        'print("gho_" + "z" * 36 + " ")',
        "sys.stdout.buffer.write(bytes([255]))",
        'sys.stdout.buffer.write(b"x" * 65536)',
    ],
)
async def test_gh_rejects_malformed_or_failed_output(
    tmp_path: Path, script: str
) -> None:
    with authorized(tmp_path, [], script=script) as (host, binding):
        adapter = binding.prepare(issues.INTENT, issues.PAYLOAD)
        assert isinstance(adapter, GitHubIssue)

        reply = await adapter.publish_once()

    assert reply.status == "refused"
    assert "private-error-detail" not in reply.model_dump_json()
    assert not host.headers


@pytest.mark.parametrize(
    "changes",
    [
        {"hostname": "other.invalid"},
        {"hostname": "api.github.com"},
        {"user": "--hostname"},
        {"executable": "gh"},
        {"operations": ["issues"]},
        {"operations": ["issues", "issues"]},
        {"operations": ["issues", "drafts"]},
        {"operations": ["admin"]},
    ],
)
def test_private_gh_selection_requires_matching_host_and_grant(
    tmp_path: Path, changes: dict[str, object]
) -> None:
    path = config(tmp_path, executable(tmp_path), **changes)
    tools = GitHubTools(TOOLS.exchange, GitHubTransportError, gh=gh_exchange)
    with logs() as capture:
        with pytest.raises(PublisherRefused):
            with live_bindings(path, capture.diagnostics, github=tools):
                pytest.fail("invalid gh selection admitted")


@pytest.mark.parametrize(
    "fault", ["secret", "app", "telegram", "team", "writable", "missing", "disabled"]
)
def test_gh_cannot_override_another_authority(tmp_path: Path, fault: str) -> None:
    binary = executable(tmp_path)
    target = CHAT if fault == "telegram" else ISSUE
    if fault == "team":
        target = ISSUE.model_copy(
            update={"personal_direct": False, "require_approval": True}
        )
    path = config(tmp_path, binary, target)
    if fault in ("secret", "app"):
        path.write_text(path.read_text().replace('"gh":', f'"{fault}": null, "gh":'))
    if fault == "writable":
        binary.chmod(0o777)
    if fault == "missing":
        binary.unlink()
    tools = GitHubTools(TOOLS.exchange, GitHubTransportError, gh=gh_exchange)
    with logs() as capture:
        with pytest.raises(PublisherRefused):
            with live_bindings(
                path,
                capture.diagnostics,
                github=TOOLS if fault == "disabled" else tools,
            ):
                pytest.fail("ambiguous credential source admitted")


@pytest.mark.asyncio
async def test_gh_binary_change_after_activation_blocks_execution(
    tmp_path: Path,
) -> None:
    with authorized(tmp_path, []) as (host, binding):
        adapter = binding.prepare(issues.INTENT, issues.PAYLOAD)
        assert isinstance(adapter, GitHubIssue)
        binary = tmp_path / "gh"
        binary.rename(tmp_path / "original")
        executable(tmp_path, "open(__file__ + '.ran', 'w').close()")

        result = await adapter.publish_once()

    assert result.status == "refused"
    assert not (tmp_path / "gh.ran").exists()
    assert not host.headers


@pytest.mark.asyncio
async def test_gh_refuses_and_reaps_immediate_exit_after_200_bytes(
    tmp_path: Path,
) -> None:
    script = (
        "with open(__file__ + '.pid', 'w') as f: f.write(str(os.getpid()))\n"
        "os.write(1, b'x' * 200)\n"
        "os._exit(0)"
    )
    with authorized(tmp_path, [], script=script) as (host, binding):
        adapter = binding.prepare(issues.INTENT, issues.PAYLOAD)
        assert isinstance(adapter, GitHubIssue)

        result = await adapter.publish_once()

    assert result.status == "refused"
    assert not host.headers
    pid = int((tmp_path / "gh.pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


@pytest.mark.asyncio
async def test_gh_cancellation_wins_over_failed_spawn(tmp_path: Path) -> None:
    interpreter = str(tmp_path / "missing")
    with authorized(tmp_path, [], interpreter=interpreter) as (host, binding):
        adapter = binding.prepare(issues.INTENT, issues.PAYLOAD)
        assert isinstance(adapter, GitHubIssue)
        loop = asyncio.get_running_loop()

        task = asyncio.create_task(adapter.publish_once())
        loop.call_soon(task.cancel)

        with pytest.raises(asyncio.CancelledError):
            await task
    assert not host.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancel", "repeated_cancel", "deadline"])
async def test_gh_cancellation_and_deadline_reap_the_child(
    tmp_path: Path, ending: str
) -> None:
    running = asyncio.Event()
    closed = asyncio.Event()
    repeated = asyncio.Event()
    loop = asyncio.get_running_loop()

    async def connected(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        running.set()
        await reader.read()
        writer.close()
        await writer.wait_closed()
        closed.set()

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    script = (
        "import socket\n"
        "with open(__file__ + '.pid', 'w') as f: f.write(str(os.getpid()))\n"
        f"peer = socket.create_connection(('127.0.0.1', {port}))\n"
        "peer.recv(1)"
    )
    async with server, asyncio.timeout(15):
        with authorized(tmp_path, [], script=script) as (host, binding):
            adapter = binding.prepare(issues.INTENT, issues.PAYLOAD)
            assert isinstance(adapter, GitHubIssue)

            task = asyncio.create_task(adapter.publish_once())
            await running.wait()
            if ending == "deadline":
                result = await task
                assert result.status == "unknown"
            else:
                task.cancel()
                if ending == "repeated_cancel":
                    loop.call_soon(task.cancel)
                    loop.call_soon(repeated.set)
                    await repeated.wait()
                    assert not task.done()
                    task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

            pid = int((tmp_path / "gh.pid").read_text())
            with pytest.raises(ProcessLookupError):
                os.killpg(pid, 0)
            await closed.wait()

    assert not host.headers
