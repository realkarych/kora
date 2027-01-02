import asyncio
import json
import re
import ssl
import sys
from base64 import b64decode, b64encode
from collections.abc import Generator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import Connection, event, select, update
from sqlalchemy.exc import SQLAlchemyError

from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.personal_inbox import selector as inbox_selector
from kora.cel_eval.thread import Evaluator
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.bootstrap import initialize
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import (
    attempt,
    personal_inbox_item,
    personal_notification_delivery,
    personal_publication_action,
)
from kora.engine.publication_store import Reservation, reserve
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref import parse_vcs_ref
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.action_status import PublicationAction
from kora.models.console import SessionSelection
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.plugins.harness.workspace import AgentWorkspace
from kora.plugins.publisher.github_pr import GitHubPR, git_id
from kora.plugins.publisher.live import live_binding
from kora.plugins.vcs.git.github_http import ISSUE_HISTORY
from kora.protocols.publisher import Binding, Destination, Grant, PublisherReply
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.console import InstalledConsole
from kora.standalone.personal_outbox import PersonalOutbox
from kora.standalone.personal_publication import (
    PersonalPublications,
    VerificationFailed,
    verify_command,
)
from kora.standalone.personal_repositories import PersonalRepositories
from kora.standalone.personal_service import personal_console
from tests.api.deployment_cases import evaluator
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_mcp import running_worker, tool, tools
from tests.api.test_console_sessions import CURRENT_SESSION, SAME_ORIGIN
from tests.api.test_personal_extensions import LocalService, until, worker
from tests.api.test_report_scenario import recorded_service
from tests.api.test_runtime_foundations import source
from tests.cli.process import kora
from tests.client.support import running_app
from tests.engine.claim_support import claim_case
from tests.engine.test_attempt_heartbeats import sealed_request
from tests.ir.vcs_ref_cases import example
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.publisher.issue_history import single_history
from tests.plugins.publisher.test_github_pr import COMMIT, draft
from tests.plugins.publisher.test_live import (
    BOT,
    CHAT,
    ISSUE,
    PAT,
    PR,
    REPO,
    ROOT,
    TOOLS,
    USER,
    Host,
    intent_for,
    running,
)
from tests.plugins.vcs.git_support import git
from tests.plugins.vcs.test_personal_worktree import checkout
from tests.support.github_host import Reply, github_host, response
from tests.support.https_fixture import create_authority

__all__ = ["api_capture", "evaluator", "preparer", "storage_dir"]

RECEIPT = """
class Receipt(BaseModel):
    destination: str
    dry_run: bool
    status: str
    intent_digest: str

"""


def declaration(destination: str, options: str = "") -> str:
    return f"""from pydantic import BaseModel
from kora.graph import PARAMS, Input, Runtime, graph, node

class Data(BaseModel):
    title: str
    body: str
    text: str
    key: str

{RECEIPT}
@graph(namespace="default",runtime=Runtime.LOCAL,params=Data)
def send() -> None:
    _publish = node.publish("publish", inputs=[Input("data",PARAMS)],
        destination="{destination}",mode="live",output_schema=Receipt,{options})
"""


def submission(path: Path, code: str, graph: str = "send") -> DeployRequest:
    path.write_text(code)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    return DeployRequest(graph=graph, ir=OpaqueObject(compiled.document), resources=())


async def trigger(
    client: KoraClient, request: DeployRequest, key: str, *, success: bool = True
) -> str:
    version = (await client.deploy("default", request)).response.graph_version_id
    params: JsonObject = (
        {
            "title": "Broken build",
            "body": "Check the logs",
            "text": "Hi!",
            "key": "issue-1",
        }
        if request.graph == "send"
        else {}
    )
    start = TriggerRequest(params=OpaqueObject(params), graph_version=version)
    accepted = (await client.trigger("default", request.graph, start, key)).response
    assert isinstance(accepted, AcceptedRun)
    await until(client, accepted.run_id, "run.succeeded" if success else "run.failed")
    return accepted.run_id


async def action(client: KoraClient, run_id: str) -> PublicationAction:
    [record] = (await client.list_run_actions("default", run_id)).response.items
    assert isinstance(record, PublicationAction)
    return record


class Tracker(Host):
    def __init__(self, root: Path) -> None:
        super().__init__(root, [])
        self.issue: JsonObject | None = None
        self.comments: list[JsonObject] = []
        self.fail_comment = True
        self.lost_issue = False
        self.hide_issue = False
        self.lose_comment = False
        self.root = root
        self.drafts: dict[str, JsonObject] = {}
        self.refs: dict[str, str] = {}
        self.head = ""

    def local(self, *args: str) -> str:
        return git(self.root, *args, cwd=self.root / "demo")

    def get(self, path: str, authorization: str, origin: str) -> Reply:
        self.reads.append(path)
        assert authorization == "Bearer " + PAT
        if path == "/user":
            return USER
        if path == ROOT:
            return REPO
        if path == ROOT + "/labels/bug":
            return response(200, {"name": "bug"})
        if path == ROOT + "/issues/3":
            assert self.issue is not None
            return response(200, self.issue)
        if path.startswith(ROOT + "/issues/3/comments?"):
            return response(200, self.comments)
        if path.startswith(ROOT + "/pulls?"):
            [head] = parse_qs(urlsplit(path).query)["head"]
            draft = self.drafts.get(head)
            return response(200, [] if draft is None else [draft])
        if path.startswith(ROOT + "/git/ref/heads/"):
            branch = path.split("/heads/")[1]
            if branch == "main" or branch in self.refs:
                return response(
                    200,
                    {
                        "ref": "refs/heads/" + branch,
                        "object": {
                            "type": "commit",
                            "sha": self.local("rev-parse", "HEAD")
                            if branch == "main"
                            else self.refs[branch],
                        },
                    },
                )
        if path.startswith(ROOT + "/git/commits/"):
            return response(
                200,
                {
                    "sha": self.local("rev-parse", "HEAD"),
                    "tree": {"sha": self.local("rev-parse", "HEAD^{tree}")},
                },
            )
        return response(404, {})

    def post(self, path: str, authorization: str, payload: JsonObject) -> Reply | None:
        if path == "/graphql":
            assert authorization == "Bearer " + PAT
            self.record_query(payload)
            first, second = single_history(None if self.hide_issue else self.issue)
            return first if payload["query"] == ISSUE_HISTORY else second
        self.writes.append((path, payload))
        if path.startswith("/bot"):
            return response(
                200, {"ok": True, "result": {"message_id": 81, "chat": {"id": -91}}}
            )
        assert authorization == "Bearer " + PAT
        if path == ROOT + "/issues":
            assert self.issue is None
            self.issue = {
                **payload,
                "labels": [{"name": "bug"}],
                "id": 3_000_000_003,
                "number": 3,
                "html_url": "https://github.com/team/widgets/issues/3",
                "user": {"id": 45},
            }
            if self.lost_issue:
                self.hide_issue = True
                return None
            return response(201, self.issue)
        if path == ROOT + "/issues/3/comments":
            if self.fail_comment:
                self.fail_comment = False
                return response(503, {})
            comment: JsonObject = {
                **payload,
                "user": {"id": 45},
                "id": 987,
                "html_url": "https://github.com/team/widgets/issues/3#issuecomment-987",
            }
            self.comments.append(comment)
            return None if self.lose_comment else response(201, comment)
        if path == ROOT + "/git/blobs":
            return response(
                201, {"sha": git_id("blob", b64decode(str(payload["content"])))}
            )
        if path == ROOT + "/git/trees":
            entries = payload["tree"]
            assert isinstance(entries, list)
            [data] = [e for e in entries if isinstance(e, dict) and e["path"] == "data"]
            refs = self.local(
                "for-each-ref", "--format=%(objectname)", "refs/heads/kora/change"
            ).splitlines()
            commits = [
                ref
                for ref in refs
                if self.local("rev-parse", ref + ":data") == data["sha"]
            ]
            assert len(commits) == 1
            self.head = commits[0]
            return response(
                201, {"sha": self.local("rev-parse", self.head + "^{tree}")}
            )
        if path == ROOT + "/git/commits":
            return response(
                201,
                {
                    "sha": self.head,
                    "tree": {"sha": payload["tree"]},
                    "parents": [{"sha": self.local("rev-parse", "HEAD")}],
                },
            )
        if path == ROOT + "/git/refs":
            branch = str(payload["ref"]).removeprefix("refs/heads/")
            assert branch not in self.refs
            assert payload["sha"] == self.head
            self.refs[branch] = self.head
            return response(
                201,
                {"ref": payload["ref"], "object": {"type": "commit", "sha": self.head}},
            )
        if path == ROOT + "/pulls":
            assert payload["draft"] is True
            branch = str(payload["head"])
            number = 7 + len(self.drafts)
            draft: JsonObject = {
                **payload,
                "user": {"id": 45},
                "state": "open",
                "number": number,
                "html_url": f"https://github.com/team/widgets/pull/{number}",
                "head": {"ref": branch, "repo": {"id": 32}, "sha": self.refs[branch]},
                "base": {"ref": "main", "repo": {"id": 32}},
            }
            assert "team:" + branch not in self.drafts
            self.drafts["team:" + branch] = draft
            return response(201, draft)
        raise AssertionError(path)


@contextmanager
def fixture(
    root: Path,
    target: Destination,
    capture: Capture,
    tracker: type[Tracker] = Tracker,
) -> Generator[tuple[Tracker, Binding]]:
    authority = create_authority(root)
    host = tracker(root)
    with github_host(host, root / "server.pem") as server:
        binding = live_binding(
            target,
            capture.scope.admit(BOT if target == CHAT else PAT),
            capture.diagnostics,
            github=TOOLS,
            api_origin=server.origin,
            tls=ssl.create_default_context(cafile=authority.bundle),
        )
        yield host, binding
    assert PAT not in capture.reader.data.decode()


@pytest.mark.asyncio
async def test_live_services_and_explicit_failures(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    path = storage_dir / "graph.py"
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )

    with fixture(storage_dir, CHAT, api_capture) as (host, binding):
        service.bindings[CHAT.name] = binding
        async with (
            running_app(service.application(preparer)) as url,
            worker(service),
            KoraClient(url, issued.cli_credential) as client,
        ):
            failures: list[str | None] = []
            for provider in ("gitlab:main", "confluence:space", "telegram:missing"):
                run = await trigger(
                    client,
                    submission(path, declaration(provider)),
                    provider,
                    success=False,
                )
                failures.append((await action(client, run)).reason)
            live = await trigger(
                client, submission(path, declaration(CHAT.name)), "chat"
            )
            receipt = await action(client, live)
            result = (await client.get_run_result("default", live)).response

    assert failures == [
        "unsupported_live_provider",
        "unsupported_live_provider",
        "target_not_configured",
    ]
    assert receipt.number == 81
    assert result.output["dry_run"] is False
    assert len(host.writes) == 1
    assert host.writes[0][1] == {"chat_id": "-91", "text": "Hi!"}


async def check_ack(
    http: httpx.AsyncClient, endpoint: str, headers: dict[str, str], ack: object
) -> None:
    for body in (b"", b"{}"):
        for content in ({}, {"content-type": "application/json"}):
            result = await http.post(endpoint, content=body, headers=headers | content)

            assert result.status_code == 200
            assert result.json() == ack


def test_personal_inbox_cursor_requires_the_original_filter_and_limit() -> None:
    payload = (
        b'{"operation":"personal_inbox","namespace":"01ARZ3NDEKTSV4RRFFQ69G5FAV",'
        b'"status":"unread","limit":1,"before":"01ARZ3NDEKTSV4RRFFQ69G5FAW"}'
    )
    cursor = b64encode(payload, altchars=b"-_").rstrip(b"=")
    namespace = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    raw = b"status=unread&limit=1&cursor=" + cursor

    query, before = inbox_selector(raw, namespace)

    assert query.cursor == cursor.decode("ascii")
    assert before == "01ARZ3NDEKTSV4RRFFQ69G5FAW"
    with pytest.raises(ValueError, match="^$"):
        inbox_selector(b"status=unread&limit=2&cursor=" + cursor, namespace)
    with pytest.raises(ValueError, match="^$"):
        inbox_selector(b"status=read&limit=1&cursor=" + cursor, namespace)
    with pytest.raises(ValidationError):
        inbox_selector(raw + b"=", namespace)


@pytest.mark.asyncio
async def test_issue_delivery_and_inbox(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    path = storage_dir / "graph.py"
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    code = declaration(
        ISSUE.name,
        'dedup_key="inputs.data.key",labels=["bug"],notify_inbox=True,notify_mentions=["alice"]',
    )
    bad = submission(path, code.replace('["bug"]', '["needs triage"]'))
    valid = submission(path, code)
    skip = submission(path, code.replace("notify_inbox=True", 'on_existing="skip"'))
    fail = submission(path, code.replace("notify_inbox=True", 'on_existing="fail"'))

    settings = personal_console({"KORA_PERSONAL_CODEX": "/unused"}, 0)
    assert settings
    console = InstalledConsole(settings.origin, ConsoleAssets(b"document", {}))
    with fixture(storage_dir, ISSUE, api_capture) as (host, binding):
        service.bindings[ISSUE.name] = binding
        async with (
            running_app(service.application(preparer, console)) as url,
            worker(service),
            KoraClient(url, issued.cli_credential) as client,
        ):
            env = {
                "KORA_URL": url,
                "KORA_TOKEN": issued.cli_credential,
                "KORA_NAMESPACE": "default",
            }
            rejected = await trigger(client, bad, "missing", success=False)
            missing = await action(client, rejected)
            assert missing.reason == "label_not_found"
            assert not host.writes
            run = await trigger(client, valid, "issue")
            async with asyncio.timeout(20):
                while (
                    created := await action(client, run)
                ).notification_status != "delivered":
                    await asyncio.sleep(0.05)
            async with database.read_snapshot() as reader:
                delivery = (
                    (await reader.execute(select(personal_notification_delivery)))
                    .mappings()
                    .one()
                )
            page = await client.list_personal_inbox("default", status="unread")
            [item] = page.response.items
            cli = await kora(["personal-inbox", "--status", "unread", "--json"], env)
            async with tools(url, issued, "operating") as session:
                listed = await tool(
                    session, "kora_personal_inbox", {"namespace": "default"}
                )
                ack = await tool(
                    session,
                    "kora_personal_inbox",
                    {"namespace": "default", "mode": "ack", "item": item.item_id},
                )
            repeat = await kora(["personal-inbox", "ack", item.item_id, "--json"], env)
            unread = await client.list_personal_inbox("default", status="unread")
            async with httpx.AsyncClient(
                base_url=url,
                headers={"Authorization": "Bearer " + issued.cli_credential},
                trust_env=False,
            ) as http:
                current = await http.get("/api/v1/auth/current-session")
                denied = await http.get("/api/v1/namespaces/other/personal-inbox")
                inbox = "/api/v1/namespaces/default/personal-inbox"
                endpoint = f"{inbox}/{item.item_id}/ack"
                await check_ack(http, endpoint, {}, ack)
                invalid = await http.post(endpoint, content=b"[]")
                invalid_item = await http.post(f"{inbox}/pinb_bad/ack")
                invalid_cursor = await http.get(inbox, params={"cursor": "!!!"})
            async with httpx.AsyncClient(base_url=url, trust_env=False) as browser:
                link = await client.issue_console_login_link(
                    SessionSelection(destination="session")
                )
                await browser.get(link, headers=REDEMPTION)
                session_page = await browser.get(CURRENT_SESSION, headers=SAME_ORIGIN)
                read = await browser.get("/console" + inbox, headers=SAME_ORIGIN)
                browser_receipts = await browser.get(
                    f"/console/api/v1/namespaces/default/runs/{run}/actions",
                    headers=SAME_ORIGIN,
                )

                denied_ack = await browser.post("/console" + endpoint, content=b"{}")
                headers = {
                    **SAME_ORIGIN,
                    "origin": url,
                    "x-csrf-token": browser.cookies["kora_csrf"],
                }
                await check_ack(browser, "/console" + endpoint, headers, ack)
            reused = await action(client, await trigger(client, valid, "reuse"))
            skipped = await action(client, await trigger(client, skip, "skip"))
            failed = await action(
                client, await trigger(client, fail, "fail", success=False)
            )
            first = (await client.list_personal_inbox("default", limit=1)).response
            second = (
                await client.list_personal_inbox(
                    "default", limit=1, cursor=first.next_cursor
                )
            ).response

    assert created.publication_status == "published"
    assert re.fullmatch("pinb_[0-7][0-9A-HJKMNP-TV-Z]{25}", item.item_id)
    assert (
        invalid.status_code
        == invalid_item.status_code
        == invalid_cursor.status_code
        == 422
    )
    assert session_page.headers["X-Kora-Personal-Inbox"] == "default"
    assert read.json()["items"] == [ack]
    assert browser_receipts.json()["items"] == [created.model_dump(mode="json")]
    assert denied_ack.status_code == 403
    assert item.external_id == "3"
    assert item.run_id == run
    assert item.notification_status == "delivered"
    assert delivery["attempts"] == 2
    assert (
        delivery["external_comment_url"]
        == "https://github.com/team/widgets/issues/3#issuecomment-987"
    )
    assert current.headers["X-Kora-Personal-Inbox"] == "default"
    assert denied.status_code == 403
    assert cli.code == repeat.code == 0
    assert json.loads(cli.stdout) == page.document == listed
    assert json.loads(repeat.stdout) == ack
    assert ack["status"] == "read"
    assert unread.response.items == ()
    assert reused.publication_status == "reused"
    assert reused.deduplicated
    assert skipped.publication_status == "skipped"
    assert failed.reason == "already_exists"
    assert first.next_cursor is not None
    assert second.items[0].item_id == item.item_id
    assert second.next_cursor is None
    assert [path for path, _ in host.writes] == [
        ROOT + "/issues",
        ROOT + "/issues/3/comments",
        ROOT + "/issues/3/comments",
    ]
    assert len(host.comments) == 1
    assert str(host.comments[0]["body"]).startswith("@alice\n\n<!-- kora:notify:")
    assert host.issue is not None
    assert "@" not in str(host.issue["body"])


@pytest.mark.asyncio
async def test_outbox_retries_after_database_error(
    database: Database, api_capture: Capture
) -> None:
    clock = SystemClock()
    stop = asyncio.Event()
    outbox = PersonalOutbox(
        database, clock, IdentifierGenerator(clock.now), {}, asyncio.Event()
    )
    engine = database.writer_engine.sync_engine
    attempts = 0

    def fail_once(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        nonlocal attempts
        if "FROM personal_notification_delivery" in statement:
            attempts += 1
            if attempts == 1:
                raise SQLAlchemyError("private database detail")
            stop.set()
            outbox.wake.set()

    event.listen(engine, "after_cursor_execute", fail_once)

    try:
        async with asyncio.timeout(10):
            await outbox.run(stop)
    finally:
        event.remove(engine, "after_cursor_execute", fail_once)
    records = api_capture.finish()

    assert attempts == 2
    assert database.units_in_flight() == 0
    assert [r["event"] for r in records].count("standalone.personal_outbox_retry") == 1
    assert "private database detail" not in str(records)


@pytest.mark.asyncio
async def test_recovery_skips_invalid_reservation_and_starts_dispatch(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    path = storage_dir / "graph.py"
    invalid = submission(path, declaration("telegram:missing"))
    valid = submission(
        path, declaration(ISSUE.name, 'labels=["bug"],dedup_key="inputs.data.key"')
    )
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    with fixture(storage_dir, ISSUE, api_capture) as (host, binding):
        service.bindings[ISSUE.name] = binding
        host.lost_issue = True
        async with (
            running_app(service.application(preparer)) as url,
            KoraClient(url, issued.cli_credential) as client,
        ):
            async with worker(service):
                bad = await trigger(client, invalid, "bad", success=False)
                lost = await trigger(client, valid, "lost", success=False)
            async with database.transaction() as writer:
                await writer.execute(
                    update(personal_publication_action)
                    .where(
                        personal_publication_action.c.run_id == bad.removeprefix("run_")
                    )
                    .values(
                        state="reserved",
                        action_document={
                            "reservation": {"title": "private reservation"}
                        },
                    )
                )
            host.hide_issue = False
            restarted = LocalService(
                database, storage_dir / "unused", clock, api_capture.diagnostics
            )
            restarted.bindings[ISSUE.name] = binding

            async with worker(restarted):
                run = await trigger(client, valid, "after-restart")
                recovered = await action(client, lost)
                dispatched = await action(client, run)
    records = api_capture.finish()

    assert recovered.publication_status == "reconciled"
    assert dispatched.publication_status == "reused"
    assert len(host.writes) == 1
    assert [r["event"] for r in records].count(
        "standalone.personal_recovery_skipped"
    ) == 1
    assert "private reservation" not in str(records)


@pytest.mark.asyncio
async def test_lost_issue_and_comment_reconcile_without_duplicate(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    request = submission(
        storage_dir / "graph.py",
        declaration(
            ISSUE.name,
            'labels=["bug"],notify_inbox=True,notify_mentions=["alice","bob"],'
            'dedup_key="inputs.data.key"',
        ),
    )
    concurrent = submission(
        storage_dir / "graph.py",
        declaration(ISSUE.name, 'labels=["bug"],dedup_key="inputs.data.key"'),
    )
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )

    with fixture(storage_dir, ISSUE, api_capture) as (host, binding):
        service.bindings[ISSUE.name] = binding
        host.lost_issue = True
        host.lose_comment = True
        host.fail_comment = False
        async with (
            running_app(service.application(preparer)) as url,
            KoraClient(url, issued.cli_credential) as client,
        ):
            async with worker(service):
                run = await trigger(client, request, "lost", success=False)
                uncertain = await action(client, run)
                later = await trigger(client, concurrent, "in-flight", success=False)
                unresolved = await action(client, later)
            host.hide_issue = False
            restarted = LocalService(
                database, storage_dir / "unused", clock, api_capture.diagnostics
            )
            restarted.bindings[ISSUE.name] = binding
            async with worker(restarted), asyncio.timeout(20):
                while (
                    confirmed := await action(client, run)
                ).notification_status != "delivered":
                    await asyncio.sleep(0.05)
            items = (await client.list_personal_inbox("default")).response.items
            duplicate = await action(client, later)

    assert unresolved.publication_status == "uncertain"
    assert duplicate.publication_status == "reused"
    assert duplicate.notification_status == "none"
    assert uncertain.publication_status == "uncertain"
    assert confirmed.publication_status == "reconciled"
    assert len(items) == 1
    assert [path for path, _ in host.writes] == [
        ROOT + "/issues",
        ROOT + "/issues/3/comments",
    ]
    assert len(host.comments) == 1


@pytest.mark.asyncio
async def test_reserved_draft_retries_and_reconciles_legacy_body_without_writes(
    database: Database, evaluator: Evaluator, tmp_path: Path
) -> None:
    case = await claim_case(database, evaluator)
    decision = await case.claim(database)
    assert decision.delivery is not None
    claim = decision.delivery.system
    run = case.binding.run
    grant = Grant(
        namespace_id=run.namespace_id,
        graph_id=run.graph_id,
        graph_version_id=run.version_id,
        step=claim.node_path,
        destination=PR.name,
    )
    payload = canonical_bytes(COMMIT.model_dump(mode="json", exclude_unset=True))
    intent = intent_for(PR, payload, commit=COMMIT.commit, key="bug-42").model_copy(
        update={"grant": grant, "run_id": claim.run_id, "node_id": case.binding.node_id}
    )
    saved = Reservation(
        intent=intent,
        key="bug-42",
        on_existing="reuse",
        notify_inbox=True,
        mentions=(),
        issue=None,
        title="Review checked changes",
        summary=f"Draft for {intent.commit}",
    )
    now = case.clock.now()
    rid = case.identifiers.new()
    digest = sha256(canonical_bytes(intent.model_dump(mode="json"))).hexdigest()
    unknown = PublisherReply(status="unknown", intent_digest=digest)
    pending = PublicationAction.from_reply(intent, unknown, now).model_dump(mode="json")
    pending.update(publication_status="reserved", notification_status="none")
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt)
            .where(attempt.c.id == claim.attempt_id)
            .values(execution_request=sealed_request())
        )
        await reserve(writer, claim, saved, rid, now, pending)
    history = response(200, [draft(intent)])
    with running(tmp_path, PR, [USER, REPO, history]) as (host, binding):
        outbox = PersonalOutbox(
            database,
            AuthorityClock(now),
            case.identifiers,
            {PR.name: binding},
            asyncio.Event(),
        )
        publications = PersonalPublications(outbox, PersonalRepositories())

        publisher = binding.prepare(intent, payload)
        assert isinstance(publisher, GitHubPR)
        retry = saved.model_copy(update={"intent": publisher.api.intent})
        async with database.transaction() as writer:
            reservation = await reserve(
                writer, claim, retry, case.identifiers.new(), now, pending
            )
        await publications.recover()
        async with database.read_snapshot() as reader:
            document = await reader.scalar(
                select(personal_publication_action.c.action_document)
            )
            summary = await reader.scalar(select(personal_inbox_item.c.summary))

    assert reservation == (rid, saved, False)
    assert document is not None
    recovered = PublicationAction.model_validate(document["action"])
    assert recovered.publication_status == "reconciled"
    assert recovered.artifact_digest == sha256(payload).hexdigest()
    assert recovered.intent_digest == digest
    assert recovered.observed_head_sha == intent.commit
    assert summary == f"Head commit {intent.commit}"
    assert not host.writes


@pytest.mark.asyncio
async def test_checked_draft_and_cross_run_replay(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential
    checkout(root)
    repo = root / "demo"
    before = git(root, "status", "--porcelain", cwd=repo)
    config = {
        "site": {
            "path": str(repo),
            "refs": ["HEAD"],
            "commands": {
                "suite": {
                    "argv": [
                        sys.executable,
                        "-c",
                        "assert open('data').read()!='bad'",
                    ],
                    "max_timeout_seconds": 600,
                }
            },
        }
    }
    repositories = PersonalRepositories.configured(
        json.dumps(config), "/usr/bin:/bin", root
    )
    code = (
        source().split("    review =")[0].replace("@graph(", RECEIPT + "@graph(")
        + """
    _publish = node.publish("publish", destination="github:reviews", mode="live",
        inputs=[Input("change", change.change), Input("verification", check.result)],
        output_schema=Receipt, dedup_key="ticket-2", notify_inbox=True)
"""
    )
    request = submission(storage_dir / "graph.py", code, "repair")
    changes = iter(["", "bad", "good", "other"])

    def edit(workspace: AgentWorkspace) -> None:
        content = next(changes)
        if content:
            (workspace.root / "data").write_text(content)
            (workspace.root / "broken.png").unlink()

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        ['{"tested":true}'] * 4,
        [],
        asyncio.Queue(),
        projects=repositories,
        edit=edit,
    )

    try:
        with fixture(root, PR, api_capture) as (host, binding):
            service.bindings[PR.name] = binding
            async with (
                running_app(service.application(preparer)) as url,
                running_worker(service),
                KoraClient(url, issued.cli_credential) as client,
            ):
                empty = await trigger(client, request, "base", success=False)
                reason = (await action(client, empty)).reason
                bad = await trigger(client, request, "bad", success=False)
                failed = (await client.list_run_events("default", bad)).response.items
                assert not host.reads
                assert not host.writes
                good = await trigger(client, request, "good")
                published = await action(client, good)
                writes = len(host.writes)
                reads = len(host.reads)
                second = await trigger(client, request, "second")
                reused = await action(client, second)
                items = (await client.list_personal_inbox("default")).response.items
                checked = len(host.reads)
                result = await kora(
                    ["result", good, "--json"],
                    {
                        "KORA_URL": url,
                        "KORA_TOKEN": issued.cli_credential,
                        "KORA_NAMESPACE": "default",
                    },
                )
                replay = await client.get_run_result("default", second)
                lookup = (
                    await client.list_run_actions(
                        "default", good, lookup=published.intent_digest
                    )
                ).response
    finally:
        await database.close_sqlite_serving()

    assert reason == "empty_patch"
    assert any(
        event.kind == "attempt.failed" and event.node_path == "verify"
        for event in failed
    )
    assert published.confirmed_draft is True
    assert published.bound_commit_sha
    assert host.local("show", published.bound_commit_sha + ":data") == "good"
    assert reused.publication_status == "reused"
    assert reused.number == published.number == 7
    assert reused.observed_head_sha == published.bound_commit_sha
    assert reused.bound_commit_sha != reused.observed_head_sha
    assert {(item.run_id, item.publication_status) for item in items} == {
        (good, "published"),
        (second, "reused"),
    }
    for item in items:
        assert item.title == "GitHub draft #7"
        assert item.summary == f"Head commit {published.bound_commit_sha}"
    assert result.code == 0
    assert replay.response.output["status"] == "reused"
    assert lookup.items == (published,)
    assert len(host.reads) == checked > reads
    assert len(host.writes) == writes
    assert [path for path, _ in host.writes].count(ROOT + "/pulls") == 1
    [(branch, head)] = host.refs.items()
    [(draft_head, draft)] = host.drafts.items()
    assert head == host.head == published.bound_commit_sha
    assert draft_head == f"team:{branch}"
    assert draft["title"] == "Review changes to broken.png (+1 file)"
    base = git(root, "rev-parse", "HEAD", cwd=repo)
    body = draft["body"]
    assert isinstance(body, str)
    assert body.startswith(
        f"Base {base[:8]} → head {head[:8]}\n\n"
        "1 file written, 1 file deleted.\n\n- broken.png (deleted)\n- data (written)"
        f"\n\n<!-- kora:intent:{published.intent_digest} -->\n<!-- kora:dedup:"
    )
    [commit] = [body for path, body in host.writes if path == ROOT + "/git/commits"]
    original_payload = canonical_bytes(
        {
            "base_commit": base,
            "tree": commit["tree"],
            "message": commit["message"],
            "author": commit["author"],
            "committer": commit["committer"],
            "changes": [
                {"path": "broken.png", "mode": "100644", "content": None},
                {
                    "path": "data",
                    "mode": "100644",
                    "content": b64encode(b"good").decode(),
                },
            ],
        }
    )
    assert published.artifact_digest == sha256(original_payload).hexdigest()
    [tree] = [body for path, body in host.writes if path == ROOT + "/git/trees"]
    assert isinstance(tree["tree"], list)
    assert {
        "path": "broken.png",
        "mode": "100644",
        "type": "blob",
        "sha": None,
    } in tree["tree"]
    assert git(root, "status", "--porcelain", cwd=repo) == before


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("passed", False),
        ("passed", 1),
        ("timed_out", True),
        ("timed_out", 0),
        ("exit_code", 1),
        ("exit_code", False),
        ("base_commit", "other"),
        ("change_commit", "other"),
        ("patch_sha256", "other"),
        ("repo", "other"),
    ],
)
def test_live_draft_refuses_unverified_check(field: str, value: JsonValue) -> None:
    change = parse_vcs_ref(example())
    digest = "1" * 64
    report: JsonObject = {
        "passed": True,
        "timed_out": False,
        "exit_code": 0,
        "base_commit": change.base_commit,
        "change_commit": change.commit,
        "patch_sha256": digest,
        "repo": change.repo,
    }

    verify_command(report, change, digest)
    report[field] = value

    with pytest.raises(VerificationFailed):
        verify_command(report, change, digest)


@pytest.mark.parametrize(
    ("destination", "options"),
    [
        ("github:reviews", ""),
        ("github_issue:invalid-name", ""),
        ("github_issue:" + "a" * 33, ""),
        ("github_issue:tracker", 'dedup_key="inputs.data"'),
        ("github_issue:tracker", 'on_existing="replace"'),
        ("github_issue:tracker", 'labels=["bug","BUG"]'),
        ("github_issue:tracker", "labels=" + repr([str(i) for i in range(17)])),
        ("github_issue:tracker", 'notify_mentions=["@alice"]'),
        ("github_issue:tracker", "notify_mentions=" + repr([str(i) for i in range(9)])),
        ("github_issue:tracker", "notify_inbox=1"),
        ("telegram:alerts", 'notify_mentions=["alice"]'),
    ],
)
def test_reject_invalid_publication(
    tmp_path: Path, destination: str, options: str
) -> None:
    path = tmp_path / "graph.py"
    path.write_text(declaration(destination, options))

    result = compile_graph(path)

    assert not isinstance(result, CompiledGraph)


@pytest.mark.asyncio
async def test_service_installs_private_bindings(
    database: Database, storage_dir: Path, api_capture: Capture
) -> None:
    clock = SystemClock()
    await initialize(database, clock.now)
    prepare_directory(storage_dir)
    path = storage_dir / "publishers.json"
    binary = storage_dir / "gh"
    binary.write_text('#!/bin/sh\ntouch "$0.ran"\nexit 1\n')
    binary.chmod(0o700)
    gh = {
        "hostname": "github.com",
        "user": "operator",
        "executable": str(binary),
        "operations": ["issues", "mentions"],
    }
    path.write_text(
        json.dumps(
            {
                "targets": [
                    {"target": CHAT.model_dump(), "secret": BOT},
                    {"target": ISSUE.model_dump(), "gh": gh},
                ]
            }
        )
    )
    path.chmod(0o600)
    service = LocalService(
        database,
        storage_dir / "unused",
        clock,
        api_capture.diagnostics,
        environment={"KORA_PERSONAL_PUBLISHERS": str(path)},
    )

    async with worker(service), asyncio.timeout(20):
        while CHAT.name not in service.bindings:
            await asyncio.sleep(0.01)
        installed = service.bindings[CHAT.name]
        tracker = service.bindings[ISSUE.name]

    assert installed.target == CHAT
    assert BOT not in repr(installed)
    assert tracker.target == ISSUE
    assert str(binary) not in repr(tracker)
    assert not (storage_dir / "gh.ran").exists()
    assert not service.bindings


class ReplacedIntent(Tracker):
    def post(self, path: str, authorization: str, payload: JsonObject) -> Reply | None:
        reply = super().post(path, authorization, payload)
        if path == ROOT + "/issues":
            assert self.issue is not None
            self.issue["body"] = re.sub(
                r"kora:intent:[0-9a-f]{64}",
                "kora:intent:" + "a" * 64,
                str(self.issue["body"]),
            )
            self.hide_issue = False
        return reply


@pytest.mark.asyncio
async def test_lost_issue_requires_exact_intent_after_restart(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    request = submission(
        storage_dir / "graph.py",
        declaration(
            ISSUE.name,
            'labels=["bug"],notify_mentions=["alice"],dedup_key="inputs.data.key"',
        ),
    )
    original = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    restart = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    with fixture(storage_dir, ISSUE, api_capture, ReplacedIntent) as (host, binding):
        original.bindings[ISSUE.name] = restart.bindings[ISSUE.name] = binding
        host.lost_issue = True

        async with (
            running_app(original.application(preparer)) as url,
            KoraClient(url, issued.cli_credential) as client,
        ):
            async with worker(original):
                first = await trigger(client, request, "first", success=False)
                lost = await action(client, first)
            async with worker(restart):
                later = await trigger(client, request, "later")
                recovered = await action(client, first)
                prior = await action(client, later)

    assert lost.publication_status == recovered.publication_status == "uncertain"
    assert lost.notification_status == recovered.notification_status == "none"
    assert prior.publication_status == "reused"
    assert prior.notification_status == "none"
    assert [path for path, _ in host.writes] == [ROOT + "/issues"]
    assert len(host.queries) == 8
