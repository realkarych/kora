import asyncio
import json
import socket
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select, update

from kora.api.application import create_application
from kora.api.console_routes import CSRF
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.inbox import InboxRoutes
from kora.db.tables import approval_request, artifact_version, attempt, wait
from kora.db.tables import run as runs
from kora.db.team_authentication import TeamDirectory
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.models.inbox import InboxPage, InboxReview
from kora.models.run_result import RunResult
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.protocols.inbox import InboxItem
from kora.standalone.team_authentication import team_routes
from tests.api.support import lifespan
from tests.cli.process import kora
from tests.cli.test_compile_command import compile_json
from tests.client.support import write_tls_material
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import SUBJECT
from tests.team_authorization.test_git_release import tools
from tests.team_authorization.test_team_browser import CALLBACK
from tests.team_authorization.test_team_clients import pair, serve
from tests.team_authorization.test_team_worker import (
    ANSWER,
    ORIGIN,
    ConsoleAssets,
    TeamCase,
    api_capture,
    case,
    client,
    preparer,
    signer,
    storage_dir,
)

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


async def configure(team: TeamCase, directory: TeamDirectory) -> None:
    compiled = await compile_json(Path("examples/review/graph.py").resolve())
    team.ir.clear()
    team.ir.update(
        ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    )
    child(team.ir, "graph", "nodes", "triage", "config")["harness"] = (
        team.service.harness
    )
    async with team.service.database.transaction() as writer:
        await writer.execute(
            update(directory.membership)
            .where(directory.membership.c.owner_id == team.colleague)
            .values(approve=True)
        )


INBOX = "/api/v1/namespaces/default/inbox"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action", ["approve", "reject", "expired", "changed", "recovery", "wait"]
)
@pytest.mark.parametrize("team_harness", ["codex", "pi"])
async def test_review(case: TeamCase, directory: TeamDirectory, action: str) -> None:
    await configure(case, directory)
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        outsider = await case.login(browser, "stranger")
        reviewer = await case.login(browser, "colleague")
        _, version = await case.publish(browser, operator)
        run = await case.start(browser, operator, version)
        async with asyncio.timeout(30):
            await worker.run_once()

        denied = await browser.get(INBOX, headers=operator)
        foreign = await browser.get(INBOX, headers=outsider)
        page = await browser.get(INBOX, headers=reviewer)
        assert page.status_code == 200, page.text
        (item,) = InboxPage.model_validate_json(page.content).items
        url = f"{INBOX}/{item.id}"
        detail = await browser.get(url, headers=reviewer)
        assert detail.status_code == 200, detail.text
        review = InboxReview.model_validate_json(detail.content)
        decision = "reject" if action == "reject" else "approve"
        answer = {
            "decision": decision,
            "comments": "Checked",
            "revision": review.revision,
        }
        respond = url + "/respond"
        stale = await browser.post(
            respond, json={**answer, "revision": "0" * 64}, headers=reviewer
        )
        headers = {"sec-fetch-site": "same-origin", "origin": ORIGIN}
        session = await browser.get(
            "/api/v1/auth/current-session?limit=100", headers=headers
        )
        csrf = await browser.post("/console" + respond, json=answer, headers=headers)
        if action == "changed":
            async with case.service.database.transaction() as writer:
                await writer.execute(
                    update(artifact_version)
                    .where(artifact_version.c.id == item.result_id)
                    .values(digest="a" * 64)
                )
        if action in ("wait", "recovery"):
            async with case.service.database.transaction() as writer:
                if action == "wait":
                    now = case.service.clock.now()
                    await writer.execute(
                        insert(wait).values(
                            id=case.service.identifiers.new(),
                            node_instance_id=item.id,
                            kind="admission",
                            status="open",
                            created_at=now,
                            updated_at=now,
                        )
                    )
                else:
                    await writer.execute(update(attempt).values(recovery_required=True))
        if action == "expired":
            clock = case.service.clock
            assert isinstance(clock, AuthorityClock)
            clock.moment = item.deadline
        if action == "reject":
            headers["x-csrf-token"] = browser.cookies[CSRF]
            result = await browser.post(
                "/console" + respond, json=answer, headers=headers
            )
        else:
            result = await browser.post(respond, json=answer, headers=reviewer)
        repeated = await browser.post(respond, json=answer, headers=reviewer)
        async with case.service.database.read_transaction() as reader:
            row = (await reader.execute(select(approval_request))).one()

        assert session.headers.get("x-kora-inbox") == "default"
        assert item.run_id == run
        assert item.graph_version_id == version
        assert review.result.output == ANSWER
        assert review.item == item
        assert denied.status_code == foreign.status_code == csrf.status_code == 403
        assert stale.status_code == repeated.status_code == 409, repeated.text
        if action in ("changed", "expired", "wait", "recovery"):
            assert result.status_code == 409, result.text
            assert (
                "expired" if action == "expired" else "no longer matches"
            ) in result.json()["error"]["message"]
            assert row.status == ("expired" if action == "expired" else "pending")
            assert row.response is None
            assert row.approver is None
        else:
            assert "already been answered" in repeated.json()["error"]["message"]
            assert result.status_code == 200, result.text
            assert result.json() == {
                "id": item.id,
                "decision": decision,
                "run_status": "succeeded" if decision == "approve" else "failed",
            }
            assert row.response == {"version": 1, **answer}
            assert row.approver["owner"] == case.colleague


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex", "pi"])
async def test_review_clients(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    await configure(case, directory)
    service = case.service
    tls = write_tls_material(tmp_path)
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        await case.login(browser, "colleague")
        cli, mcp = await pair(browser)
        _, version = await case.publish(browser, operator)
        await case.start(browser, operator, version)
        async with asyncio.timeout(30):
            await worker.run_once()
        expected = await browser.get(
            INBOX, headers={"authorization": "Bearer " + cli.token}
        )
        (item,) = InboxPage.model_validate_json(expected.content).items
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
            common = {"KORA_URL": origin, "KORA_CA_BUNDLE": str(tls.authority)}
            env = common | {"KORA_NAMESPACE": "default", "KORA_TOKEN": cli.token}
            async with AsyncClient(trust_env=False) as transport:
                team = team_routes(
                    origin,
                    ConsoleAssets(b"doc", {}),
                    service.database,
                    service.clock,
                    replace(client, redirect_uri=origin + CALLBACK),
                    transport,
                )
                app = await service.application(preparer, team)
                async with (
                    serve(app, listener, tls),
                    tools(
                        common | {"KORA_MCP_TOKEN": mcp.token}, "operating"
                    ) as session,
                ):

                    async def tool(operation: str, **kw: str) -> JsonObject:
                        wire = await session.request(
                            "tools/call",
                            {
                                "name": "kora_" + operation,
                                "arguments": {"namespace": "default", **kw},
                            },
                        )
                        return child(wire, "result", "structuredContent")

                    page = await kora(["inbox", "--json"], env)
                    listed = await tool("inbox")
                    result = await kora(["inbox", item.id, "--json"], env)
                    reviewed = await tool("inbox", item=item.id)
                    stale = await tool(
                        "respond", item=item.id, decision="approve", revision="0" * 64
                    )
                    accepted = await kora(
                        [
                            "respond",
                            item.id,
                            "--decision",
                            "approve",
                            "--revision",
                            item.revision(),
                            "--json",
                        ],
                        env,
                    )
                    repeated = await tool(
                        "respond",
                        item=item.id,
                        decision="approve",
                        revision=item.revision(),
                    )

                    assert json.loads(page.stdout) == listed == expected.json()
                    assert json.loads(result.stdout) == reviewed
                    assert child(reviewed, "result", "output") == ANSWER
                    assert (
                        child(stale, "error")["code"]
                        == child(repeated, "error")["code"]
                        == "API006"
                    )
                    assert json.loads(accepted.stdout) == {
                        "id": item.id,
                        "decision": "approve",
                        "run_status": "succeeded",
                    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["revoked", "expired", "invalid", "race", "access"])
async def test_wait_lifecycle(
    case: TeamCase, directory: TeamDirectory, stop: str
) -> None:
    await configure(case, directory)
    database = case.service.database
    async with case.open() as (worker, browser), asyncio.timeout(45):
        operator = await case.login(browser, SUBJECT)
        reviewer = await case.login(browser, "colleague")
        graph, version = await case.publish(browser, operator)
        run = await case.start(browser, operator, version)

        if stop == "revoked":
            while True:
                async with database.read_transaction() as reader:
                    if await reader.scalar(select(attempt.c.status)) == "created":
                        break
            await case.enable(graph, False)
        else:
            if stop == "invalid":
                case.runner.answer = {**ANSWER, "M1": "unsupported"}
            await worker.run_once()
        page = await browser.get(INBOX, headers=reviewer)
        items = InboxPage.model_validate_json(page.content).items
        if stop in ("race", "expired", "access"):
            (item,) = items
            body = {"decision": "approve", "revision": item.revision()}
            url = f"{INBOX}/{item.id}/respond"
            if stop == "expired":
                clock = case.service.clock
                assert isinstance(clock, AuthorityClock)
                clock.moment = item.deadline
            elif stop == "access":

                async def revoke() -> AsyncIterator[bytes]:
                    async with database.transaction() as writer:
                        await writer.execute(
                            update(directory.membership)
                            .where(directory.membership.c.owner_id == case.colleague)
                            .values(approve=False)
                        )
                    yield b""

                delayed = await browser.request(
                    "GET",
                    INBOX + "?cursor=" + case.service.identifiers.new(),
                    headers=reviewer,
                    content=revoke(),
                )
                response = await browser.post(url, json=body, headers=reviewer)
                denied = await browser.get(INBOX, headers=reviewer)

                assert (
                    delayed.status_code
                    == denied.status_code
                    == response.status_code
                    == 403
                )
                return
            else:
                answers = await asyncio.gather(
                    *[browser.post(url, json=body, headers=reviewer) for _ in range(2)]
                )

                assert sorted(answer.status_code for answer in answers) == [200, 409]
        while True:
            async with database.read_transaction() as reader:
                status = await reader.scalar(
                    select(runs.c.status).where(~runs.c.needs_scheduling)
                )
                if status in ("succeeded", "failed", "cancelled"):
                    break
        path = f"/api/v1/namespaces/default/runs/{run}"
        events = await browser.get(path + "/events", headers=reviewer)
        result = await browser.get(path + "/result", headers=reviewer)

        assert events.status_code == 200, events.text
        assert status == {"race": "succeeded", "revoked": "cancelled"}.get(
            stop, "failed"
        )
        if stop in ("invalid", "revoked"):
            assert not items
        if stop == "race":
            assert result.status_code == 200, result.text
            assert result.json()["output"] == ANSWER
        else:
            assert result.status_code != 200


@pytest.mark.asyncio
async def test_scheduler_expires_review_before_response_lock(
    case: TeamCase, directory: TeamDirectory, client: OidcClient
) -> None:
    await configure(case, directory)
    service = case.service
    clock = service.clock
    assert isinstance(clock, AuthorityClock)

    async def delayed(namespace: str, item: InboxItem) -> RunResult | None:
        result = await service.records.review(namespace, item)
        clock.moment = item.deadline
        while True:
            async with service.database.read_transaction() as reader:
                if await reader.scalar(select(approval_request.c.status)) == "expired":
                    return result

    async with (
        case.open() as (worker, browser),
        AsyncClient(trust_env=False) as transport,
    ):
        operator = await case.login(browser, SUBJECT)
        reviewer = await case.login(browser, "colleague")
        _, version = await case.publish(browser, operator)
        await case.start(browser, operator, version)
        async with asyncio.timeout(30):
            await worker.run_once()
        page = await browser.get(INBOX, headers=reviewer)
        (item,) = InboxPage.model_validate_json(page.content).items
        team = team_routes(
            ORIGIN,
            ConsoleAssets(b"doc", {}),
            service.database,
            clock,
            replace(client, redirect_uri=ORIGIN + CALLBACK),
            transport,
        )
        app = create_application(
            team.authenticator,
            service.diagnostics,
            clock,
            service.identifiers.new,
            team=team,
            inbox=InboxRoutes(
                team.console,
                service.namespace_id,
                delayed,
                service.identifiers,
                service.profile.limits,
            ),
        )
        async with (
            lifespan(app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url=ORIGIN, trust_env=False
            ) as second,
        ):
            response = await second.post(
                f"{INBOX}/{item.id}/respond",
                headers=reviewer,
                json={"revision": item.revision(), "decision": "approve"},
            )
            async with service.database.read_transaction() as reader:
                state = (
                    await reader.execute(
                        select(approval_request.c.status, approval_request.c.response)
                    )
                ).one()

            assert response.status_code == 409, response.text
            assert response.json()["error"]["message"] == "This question has expired."
            assert state == ("expired", None)
