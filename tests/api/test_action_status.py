import json
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import event, insert, select, update

from kora.api.action_status import RunActionsRoute
from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION
from kora.api.exchange import ApiExchange
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import approval_request, wait
from kora.ir.json import JsonObject
from kora.models.action_status import (
    ActionsQuery,
    ExternalActionItem,
    ExternalActionPage,
)
from kora.models.console import LOGIN_LINK_PATH
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.standalone.console import InstalledConsole
from tests.api.run_read_support import VIEWER_CREDENTIAL, authorization, token
from tests.api.support import RequestIds, api_capture, client_for, lifespan
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.api.test_run_events import DisconnectableEventPage
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.closing import ConnectionLedger
from tests.db.seed import START, Seeder
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import LocalTeamAuthenticator, membership

__all__ = ["api_capture"]

PATH = "/api/v1/namespaces/{ns}/runs/{run}/actions"
SHA = "a" * 40


async def seed_actions(database: Database) -> tuple[str, str, str, list[str]]:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        graph = await seed.graph(namespace)
        version = await seed.graph_version(graph)
        run = await seed.run(namespace, graph, version, status="failed")
        empty = await seed.run(namespace, graph, version)
        ids: list[str] = []
        for index, status in enumerate(("approved", "rejected", "approved", "pending")):
            node = await seed.node(run, f"review[{index}]", status="succeeded")
            timer, key = seed.new_id(), seed.new_id()
            if status == "approved":
                ids.append(key)
            await writer.execute(
                insert(wait).values(
                    id=timer,
                    node_instance_id=node,
                    kind="approval",
                    status="resolved",
                    observation={
                        "bound_commit_sha": SHA,
                        "gate_digests": {"check": "b" * 64},
                    },
                    **seed.stamps(),
                )
            )
            await writer.execute(
                insert(approval_request).values(
                    id=key,
                    node_instance_id=node,
                    wait_id=timer,
                    channel="inbox",
                    status=status,
                    bound_commit_sha=SHA,
                    observed_head_sha=SHA,
                    form={"prompt": "private-prompt"},
                    run_cost={},
                    response={"text": "private-response"},
                    **seed.stamps(),
                )
            )
    await token(database, namespace)
    return namespace, "run_" + run, "run_" + empty, sorted(ids)


async def save_created_action(
    database: Database, ids: list[str], *, failure: str | None = None
) -> None:
    action: JsonObject = {
        "approval_id": ids[0],
        "bound_commit_sha": SHA,
        "intent_digest": "f" * 64,
        "create_attempted": True,
        "acknowledged_create": True,
        "status": "created",
        "observed_head_sha": SHA,
        "external_id": "1",
        "number": 42,
        "url": "https://github.com/acme/repo/pull/42",
        "reason": "draft_created",
        "error_class": None,
        "observed_at": START.isoformat(),
    }
    if failure == "oversized":
        action["url"] = "private-" + "x" * 8192
    if failure == "malformed":
        action["url"] = "https://github.com/acme/repo/pull/42?private-token"
    if failure == "foreign":
        action["approval_id"] = ids[1]
    async with database.transaction() as writer:
        await writer.execute(
            update(wait)
            .where(
                wait.c.id
                == (
                    select(approval_request.c.wait_id)
                    .where(approval_request.c.id == ids[0])
                    .scalar_subquery()
                )
            )
            .values(observation={"bound_commit_sha": SHA, "draft_action": action})
        )


def application(database: Database, capture: Capture) -> ApiExchange:
    clock = AuthorityClock()
    return create_application(
        StaticTokenAuthenticator({}, database),
        capture.diagnostics,
        clock,
        RequestIds(),
        run_actions=RunActionsRoute(database, clock),
    )


@pytest.mark.asyncio
async def test_action_pages_scope_cursor_and_exclude_approval_content(
    database: Database,
    api_capture: Capture,
) -> None:
    _, run, empty, ids = await seed_actions(database)
    path = PATH.format(ns="default", run=run)
    other = PATH.format(ns="default", run=empty)
    app = application(database, api_capture)

    async with client_for(app) as client:
        first = await client.get(path + "?limit=1", headers=authorization())
        page = ExternalActionPage.model_validate(first.json())
        cursor = page.next_cursor
        next_page = await client.get(
            f"{path}?limit=1&cursor={cursor}", headers=authorization()
        )
        blank = await client.get(other, headers=authorization())
        rejected = [
            await client.get(url, headers=authorization())
            for url in (
                f"{path}?limit=2&cursor={cursor}",
                f"{path}?limit=1&cursor={cursor}=",
                f"{other}?limit=1&cursor={cursor}",
                path + "?cursor=broken",
                path + "?limit=1&limit=1",
                path + "?limit=101",
                path + "?limit=0",
                path + "?q=1",
            )
        ]

    assert first.status_code == next_page.status_code == 200
    assert first.headers["cache-control"] == "no-store"
    assert cursor is not None
    last = ExternalActionPage.model_validate(next_page.json())
    assert [item.approval_id for item in (*page.items, *last.items)] == ids
    assert last.next_cursor is None
    assert blank.json()["items"] == []
    assert page.items[0].status == "pending_dispatch"
    assert page.items[0].confirmed_draft is None
    assert page.items[0].bound_commit_sha == SHA
    assert all(response.status_code == 422 for response in rejected)
    assert "private-" not in first.text + next_page.text
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_clients_read_the_same_action_page(
    database: Database, api_capture: Capture
) -> None:
    _, run, _, ids = await seed_actions(database)
    await save_created_action(database, ids)
    app = application(database, api_capture)
    tool: JsonObject = {
        "name": "kora_actions",
        "arguments": {"namespace": "default", "run_id": run, "limit": 1},
    }

    async with (
        running_app(app) as origin,
        KoraClient(origin, VIEWER_CREDENTIAL) as client,
    ):
        env = {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL}
        page = await client.list_run_actions("default", run, limit="1")
        cli = await kora(
            ["actions", run, "--namespace", "default", "--limit", "1", "--json"], env
        )
        human = await kora(["actions", run, "--namespace", "default"], env)
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        try:
            listed = await session.request("tools/list", {})
            called = await session.request("tools/call", tool)
            refused = await kora(
                ["actions", run, "--namespace", "other", "--json"], env
            )
            denied = await session.request(
                "tools/call",
                {
                    "name": "kora_actions",
                    "arguments": {"namespace": "other", "run_id": run},
                },
            )
        finally:
            code, _ = await session.close()

    tools = cast("list[JsonObject]", cast("JsonObject", listed["result"])["tools"])
    schema = next(
        item["inputSchema"] for item in tools if item["name"] == "kora_actions"
    )
    assert isinstance(schema, dict)
    assert schema["type"] == "object"
    assert not {"oneOf", "anyOf", "allOf"}.intersection(schema)
    properties = schema["properties"]
    assert isinstance(properties, dict)
    for selector, definition in ActionsQuery.model_json_schema()["properties"].items():
        assert properties[selector] == definition
    assert code == cli.code == human.code == 0
    assert refused.code == 1
    assert json.loads(refused.stdout)["error"]["code"] == "API005"
    failure = cast("JsonObject", denied["result"])
    assert failure["isError"] is True
    assert "API005" in str(failure["structuredContent"])
    assert ids[0] not in str(failure["structuredContent"])
    assert ids[0].encode() in human.stdout
    assert b"pending_dispatch" in human.stdout
    assert b"https://github.com/acme/repo/pull/42" in human.stdout
    assert page.response.items[0].status == "created"
    assert "intent_digest" not in str(page.document)
    assert (
        page.document
        == json.loads(cli.stdout)
        == cast("JsonObject", called["result"])["structuredContent"]
    )


@pytest.mark.asyncio
async def test_actions_require_current_viewer_and_same_origin_session(
    database: Database,
    api_capture: Capture,
) -> None:
    namespace, run, _, ids = await seed_actions(database)
    await save_created_action(database, ids)
    async with database.transaction() as writer:
        other = await Seeder(writer).namespace("other")
    authentication = LocalTeamAuthenticator(database)
    authentication.memberships["saved-actor"] = (
        membership(namespace, viewer=True),
        membership(other, viewer=True),
    )
    clock = AuthorityClock()
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
    app = create_application(
        authentication,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_actions=RunActionsRoute(database, clock),
        console=console.routes(database, clock, authentication),
    )
    framework = app.application
    assert isinstance(framework, FastAPI)
    path = PATH.format(ns="default", run=run)
    session = "/console" + path
    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):
        anonymous = await browser.get(session, headers=SAME_ORIGIN)
        link = await browser.post(
            LOGIN_LINK_PATH,
            json={"namespace": "default", "run_id": run},
            headers=authorization(),
        )
        login = await browser.get(link.json()["url"], headers=REDEMPTION)
        assert login.status_code == 303

        public = await browser.get(path, headers=authorization())
        mirror = await browser.get(session, headers=SAME_ORIGIN)
        mixed = await browser.get(session, headers={**SAME_ORIGIN, **authorization()})
        foreign = await browser.get(
            session, headers={**SAME_ORIGIN, "origin": "https://other.test"}
        )
        outside = await browser.get(
            PATH.format(ns="other", run=run), headers=authorization()
        )
        unauthenticated = await browser.get(path)
        authentication.memberships["saved-actor"] = (membership(other, viewer=True),)
        stale = await browser.get(session, headers=SAME_ORIGIN)
        denied = await browser.get(path, headers=authorization())

    assert "/console" + PATH not in framework.openapi()["paths"]
    assert public.status_code == mirror.status_code == 200
    assert public.json() == mirror.json()
    assert mirror.json()["items"][0]["confirmed_draft"] is True
    assert "intent_digest" not in mirror.text
    assert anonymous.status_code == unauthenticated.status_code == 401
    assert outside.status_code == 404
    assert (
        mixed.status_code
        == foreign.status_code
        == stale.status_code
        == denied.status_code
        == 403
    )
    for response in (
        mixed,
        foreign,
        anonymous,
        stale,
        denied,
        unauthenticated,
        outside,
    ):
        assert response.headers["cache-control"] == "no-store"
        assert ids[0] not in response.text


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "https://github.com.evil.test/user/repo/pull/1",
        "https://github.com/user/../pull/1",
        "https://github.com/user/repo/pull/1?secret=x",
        "https://github.com/user/repo/pull/2",
        "https://github.com@evil.test/user/repo/pull/1",
    ],
)
def test_external_actions_reject_unsafe_or_mismatched_urls(url: str) -> None:
    item = ExternalActionItem(
        approval_id="0" * 26,
        node_instance_id="node_" + "0" * 26,
        step="review",
        bound_commit_sha=SHA,
        observed_head_sha=SHA,
        action_kind="draft_change_request",
        status="created",
        confirmed_draft=True,
        external_id="42",
        number=1,
        url="https://github.com/user/repo/pull/1",
        observed_at=START,
        reason="draft_created",
        error_class=None,
    )
    data = item.model_dump()

    with pytest.raises(ValidationError) as rejected:
        ExternalActionItem.model_validate({**data, "url": url})

    assert url not in str(rejected.value)


@pytest.mark.asyncio
async def test_action_disconnect_releases_snapshot(
    database: Database, api_capture: Capture
) -> None:
    _, run, _, _ = await seed_actions(database)
    app = application(database, api_capture)
    call = DisconnectableEventPage(
        PATH.format(ns="default", run=run),
        headers=[(b"authorization", authorization()["Authorization"].encode())],
    )
    engine = database.reader_engine.sync_engine
    ledger = ConnectionLedger(database)

    def disconnect(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if "ORDER BY approval_request.id" in statement:
            call.dropped.set()

    event.listen(engine, "before_cursor_execute", disconnect)

    try:
        await call.run(app)
    finally:
        event.remove(engine, "before_cursor_execute", disconnect)

    assert call.status == 503
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["oversized", "foreign", "malformed"])
async def test_corrupt_action_evidence_fails_closed(
    database: Database, api_capture: Capture, failure: str
) -> None:
    _, run, _, ids = await seed_actions(database)
    app = application(database, api_capture)
    path = PATH.format(ns="default", run=run)
    await save_created_action(database, ids, failure=failure)

    async with client_for(app) as client:
        response = await client.get(path, headers=authorization())

    assert response.status_code == 500
    assert "private-" not in response.text
    assert ids[0] not in response.text
    assert database.units_in_flight() == 0
