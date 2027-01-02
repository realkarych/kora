import json
from datetime import timedelta
from typing import cast

import httpx
import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import insert, update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION
from kora.api.exchange import ApiExchange
from kora.api.run_list_route import RunListRoute
from kora.client import KoraClient, RunStatuses
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import event, run, run_account
from kora.engine.graph_accounts import GraphAccounts
from kora.ir.json import JsonObject
from kora.models.console import LOGIN_LINK_PATH
from kora.models.run_list import RunListPage
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.identity import instant_wire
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

PATH = "/api/v1/namespaces/default/runs"
TARGET = "orders/42"
SINCE = instant_wire(START)
UNTIL = instant_wire(START + timedelta(seconds=1))


def _app(database: Database, capture: Capture) -> ApiExchange:
    clock = AuthorityClock(START + timedelta(minutes=1))
    return create_application(
        StaticTokenAuthenticator({}, database),
        capture.diagnostics,
        clock,
        RequestIds(),
        run_list=RunListRoute(database, clock),
    )


@pytest.mark.asyncio
async def test_discovery_projects_only_pinned_identity_across_releases(
    database: Database, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph = await seed.graph(ns)
        v1 = await seed.graph_version(graph)
        v2 = await seed.graph_version(graph, 2)
        older = await seed.run(ns, graph, v1, target_key=TARGET)
        newer = await seed.run(ns, graph, v2, target_key=TARGET)
        accounts = GraphAccounts()
        revision = await accounts.set_enabled(writer, ns, graph, True, START)
        await writer.execute(
            insert(run_account).values(
                run_id=newer, graph_id=graph, revision=revision, **seed.stamps()
            )
        )
        await accounts.set_enabled(writer, ns, graph, False, START)
        await writer.execute(
            insert(event).values(
                id=seed.new_id(),
                namespace_id=ns,
                run_id=newer,
                kind="run.created",
                actor={
                    "kind": "user",
                    "owner": "operator",
                    "token_id": "private-token",
                },
                payload={"prompt": "private-prompt"},
                at=START,
                **seed.stamps(),
            )
        )
        await writer.execute(
            update(run)
            .where(run.c.id == newer)
            .values(params={"input": "private-input"}, started_at=START)
        )
        await seed.run(ns, graph, v2, "failed", target_key=TARGET)
        await seed.run(ns, graph, v2, target_key="https://private.example")
        other = await seed.namespace("other")
        foreign = await seed.graph(other)
        await seed.run(
            other, foreign, await seed.graph_version(foreign), target_key=TARGET
        )
    await token(database, ns)
    app = _app(database, api_capture)
    params = {
        "graph": "pipeline",
        "target": TARGET,
        "status": "running",
        "since": SINCE,
        "until": UNTIL,
        "limit": "1",
    }
    async with client_for(app) as client:
        client.headers.update(authorization())
        first = await client.get(PATH, params=params)
        page = RunListPage.model_validate_json(first.content)
        async with database.transaction() as writer:
            await Seeder(writer).run(ns, graph, v2, target_key=TARGET)

        second = await client.get(PATH, params={**params, "cursor": page.next_cursor})
        mismatches = [
            await client.get(
                PATH, params={**params, "cursor": page.next_cursor, key: value}
            )
            for key, value in (
                ("graph", "different"),
                ("target", "another"),
                ("status", "failed"),
                ("since", "2025-01-01T00:00:00Z"),
                ("until", "2027-01-01T00:00:00Z"),
                ("limit", "2"),
                ("cursor", f"{page.next_cursor}="),
            )
        ]
        all_runs = await client.get(PATH)
        denied = await client.get(PATH.replace("default", "other"))
        empty = await client.get(PATH, params={"until": SINCE})

    assert first.status_code == second.status_code == 200
    assert page.next_cursor is not None
    assert page.observed_at == START + timedelta(minutes=1)
    assert first.json()["items"] == [
        {
            "run_id": "run_" + newer,
            "graph": "pipeline",
            "graph_version_id": "gv_" + v2,
            "status": "running",
            "target_key": TARGET,
            "initiator": {"kind": "user", "owner": "operator"},
            "graph_account_id": graph,
            "graph_account_revision": revision,
            "created_at": SINCE,
            "started_at": SINCE,
            "finished_at": None,
        }
    ]
    last = RunListPage.model_validate_json(second.content)
    assert last.next_cursor is None
    (item,) = last.items
    assert item.run_id == "run_" + older
    assert item.graph_version_id == "gv_" + v1
    assert (
        item.initiator is item.graph_account_id is item.graph_account_revision is None
    )
    assert all(response.status_code == 422 for response in mismatches)
    assert all(
        response.json()["error"]["details"]
        == {
            "field_path": "cursor",
            "rule": "invalid_cursor",
            "expected": "cursor from the same query",
        }
        for response in mismatches
    )
    rows = RunListPage.model_validate_json(all_runs.content).items
    assert len(rows) == 5
    assert sum(row.target_key is None for row in rows) == 1
    assert denied.status_code == 403
    assert empty.json()["items"] == []
    assert "private" not in first.text + all_runs.text + str(api_capture.finish())
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_run_page_bounds_and_bad_filters(
    database: Database, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph = await seed.graph(ns)
        version = await seed.graph_version(graph)
        ids = await seed.runs(ns, graph, version, 101)
        await writer.execute(
            update(run)
            .where(run.c.id == ids[0])
            .values(created_at=START + timedelta(microseconds=1))
        )
    await token(database, ns)
    app = _app(database, api_capture)
    limit = ("limit", "invalid_limit", "integer from 1 to 100")
    cursor = ("cursor", "invalid_cursor", "cursor from the same query")
    graph_error = (
        "graph",
        "invalid_id",
        "1-64 lowercase ASCII letters, digits or underscores, starting with a letter",
    )
    target = (
        "target",
        "invalid_id",
        "a target key up to 256 characters, such as repo:orders/123",
    )
    status = ("status", "enum", "pending, running, succeeded, failed or cancelled")
    repeated_status = ("status", "unsupported_option", "supply only once")
    timestamp = "a UTC RFC 3339 timestamp such as 2026-11-05T00:00:00Z"
    interval = ("until", "invalid_interval", "since < until")
    invalid = {
        "limit=0": limit,
        "limit=101": limit,
        "limit=01": limit,
        "limit=1&limit=2": ("limit", "unsupported_option", "supply only once"),
        "status=unknown": status,
        "status=success": status,
        "status=running&status=private": repeated_status,
        "&".join(["status=private"] * 8): repeated_status,
        (
            f"limit=1&graph=report&target=repo&since={SINCE}&until={UNTIL}"
            "&cursor=x&status=running&%73tatus=private"
        ): repeated_status,
        "graph=": graph_error,
        "graph=private-name": graph_error,
        "graph=%C3%A9": graph_error,
        "target=secret%3A%2F%2Fkey": target,
        "target=" + "a" * 257: target,
        "since=2026-01-01": ("since", "invalid_timestamp", timestamp),
        "until=private": ("until", "invalid_timestamp", timestamp),
        "until=2026-02-30T00:00:00Z": ("until", "invalid_timestamp", timestamp),
        "since=2026-02-30T00:00:00Z": ("since", "invalid_timestamp", timestamp),
        "since=2026-10-20T12:00:00-01:00": ("since", "invalid_timestamp", timestamp),
        f"since={UNTIL}&until={SINCE}": interval,
        f"since={SINCE}&until={SINCE}": interval,
        "follow=true": ("follow", "unsupported_option", "omit follow"),
        "cursor=not_a_cursor": cursor,
        "cursor=" + "a" * 8193: cursor,
    }
    async with client_for(app) as client:
        client.headers.update(authorization())

        default = await client.get(PATH)
        maximum = await client.get(PATH, params={"limit": 100})
        bad = [await client.get(PATH + "?" + query) for query in invalid]
        unknown = await client.get(PATH + "?private-key=private&private-key=private")
        extra = await client.get(PATH + "?unknown=1")
        body = await client.request("GET", PATH, content=b"private")
        last = await client.get(
            PATH, params={"limit": 100, "cursor": maximum.json()["next_cursor"]}
        )

    assert len(default.json()["items"]) == 50
    assert len(maximum.json()["items"]) == 100
    assert maximum.json()["items"][0]["run_id"] == "run_" + ids[0]
    assert last.json()["items"][0]["run_id"] == "run_" + ids[1]
    assert last.json()["next_cursor"] is None
    for response in [*bad, body, unknown, extra]:
        assert response.status_code == 422
        assert response.headers["cache-control"] == "no-store"
    for response, (field, rule, expected) in zip(bad, invalid.values(), strict=True):
        assert response.json()["error"]["code"] == "API003"
        assert response.json()["error"]["details"] == {
            "field_path": field,
            "rule": rule,
            "expected": expected,
        }
    assert unknown.json()["error"]["details"] == extra.json()["error"]["details"] == {}
    output = "".join(response.text for response in [*bad, unknown, extra]) + str(
        api_capture.finish()
    )
    assert all(
        value not in output
        for value in ("private", "success", "secret://key", "2026-02-30")
    )
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_run_list_refuses_a_version_from_another_graph(
    database: Database, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph = await seed.graph(ns)
        foreign = await seed.graph(ns, "another")
        await seed.run(ns, graph, await seed.graph_version(foreign))
        await seed.run(ns, graph, await seed.graph_version(graph))
    await token(database, ns)
    app = _app(database, api_capture)

    async with client_for(app) as client:
        response = await client.get(PATH, headers=authorization())

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "API010"
    assert "items" not in response.json()
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", [False, True], ids=["viewer", "revoked"])
async def test_run_list_rechecks_bearer_and_console_viewer_on_continuation(
    database: Database, api_capture: Capture, revoke: bool
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        other = await seed.namespace("other")
        graph = await seed.graph(ns)
        ids = await seed.runs(ns, graph, await seed.graph_version(graph), 2)
    await token(database, ns)
    authentication = LocalTeamAuthenticator(database)
    grants = (membership(other, viewer=True),)
    authentication.memberships["saved-actor"] = (*grants, membership(ns, viewer=True))
    clock = AuthorityClock()
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
    app = create_application(
        authentication,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_list=RunListRoute(database, clock),
        console=console.routes(database, clock, authentication),
    )
    session = "/console" + PATH
    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as client,
    ):
        anonymous = await client.get(session, headers=SAME_ORIGIN)
        link = await client.post(
            LOGIN_LINK_PATH,
            json={"namespace": "default", "run_id": "run_" + ids[0]},
            headers=authorization(),
        )
        login = await client.get(link.json()["url"], headers=REDEMPTION)
        public = await client.get(PATH + "?limit=1", headers=authorization())
        mirror = await client.get(session + "?limit=1", headers=SAME_ORIGIN)
        params = {"limit": "1", "cursor": public.json()["next_cursor"]}
        if revoke:
            authentication.memberships["saved-actor"] = (
                *grants,
                membership(ns, operator=True, transcripts=True),
            )

        continuation = await client.get(PATH, params=params, headers=authorization())
        browser_page = await client.get(session, params=params, headers=SAME_ORIGIN)
        mixed = await client.get(session, headers={**SAME_ORIGIN, **authorization()})
        cross = await client.get(
            session, headers={**SAME_ORIGIN, "Origin": "https://other.example"}
        )
        cookie_only = await client.get(PATH)
        foreign = await client.get(
            PATH.replace("default", "other"), params=params, headers=authorization()
        )

    assert login.status_code == 303
    assert public.status_code == mirror.status_code == 200
    assert public.json() == mirror.json()
    assert anonymous.status_code == cookie_only.status_code == 401
    assert foreign.status_code == 422
    assert mixed.status_code == cross.status_code == 403
    assert (
        continuation.status_code == browser_page.status_code == (403 if revoke else 200)
    )
    if not revoke:
        assert continuation.json() == browser_page.json()
        assert continuation.json()["items"][0]["run_id"] == "run_" + ids[0]
    assert all(
        response.headers["cache-control"] == "no-store"
        for response in (public, mirror, continuation, browser_page)
    )
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_run_list_clients_forward_filters_and_refusals(
    database: Database, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph = await seed.graph(ns)
        version = await seed.graph_version(graph)
        run_id = await seed.run(ns, graph, version, target_key=TARGET)
        await seed.run(ns, graph, version)
    await token(database, ns)
    app = _app(database, api_capture)
    filters = {
        "graph": "pipeline",
        "status": "running",
        "target": TARGET,
        "since": SINCE,
        "until": UNTIL,
        "limit": "1",
    }
    args = [arg for key, value in filters.items() for arg in ("--" + key, value)]
    async with (
        running_app(app) as origin,
        KoraClient("http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app) as local,
        httpx.AsyncClient(base_url=origin, trust_env=False) as client,
    ):
        env = {
            "KORA_URL": origin,
            "KORA_TOKEN": VIEWER_CREDENTIAL,
            "KORA_NAMESPACE": "default",
        }
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        arguments: JsonObject = {
            "mode": "list",
            "namespace": "default",
            **filters,
            "limit": 1,
        }

        remote = await client.get(PATH, params=filters, headers=authorization())
        direct = await local.list_runs(
            "default",
            graph="pipeline",
            status=RunStatuses.RUNNING,
            target=TARGET,
            since=SINCE,
            until=UNTIL,
            limit="1",
        )
        cli = await kora(["runs", *args, "--json"], env)
        human = await kora(["runs", *args], env)
        mcp = await session.request(
            "tools/call", {"name": "kora_runs", "arguments": arguments}
        )
        refused = await kora(["runs", "--namespace", "other", "--json"], env)
        error = await session.request(
            "tools/call",
            {"name": "kora_runs", "arguments": {**arguments, "namespace": "other"}},
        )
        mixed = await session.request(
            "tools/call",
            {
                "name": "kora_runs",
                "arguments": {**arguments, "run_id": "run_" + run_id},
            },
        )
        code, _ = await session.close()

    assert remote.status_code == 200
    assert cli.code == human.code == code == 0
    assert (
        remote.json()
        == direct.document
        == json.loads(cli.stdout)
        == cast("JsonObject", mcp["result"])["structuredContent"]
    )
    assert run_id.encode() in human.stdout
    assert TARGET.encode() in human.stdout
    assert refused.code == 1
    assert json.loads(refused.stdout)["error"]["code"] == "API005"
    assert "API005" in str(cast("JsonObject", error["result"])["structuredContent"])
    assert cast("JsonObject", mixed["result"])["isError"] is True


@pytest.mark.asyncio
async def test_run_list_disconnect_releases_snapshot(
    database: Database, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    await token(database, ns)
    app = _app(database, api_capture)
    call = DisconnectableEventPage(
        PATH, headers=[(b"authorization", authorization()["Authorization"].encode())]
    )
    engine = database.reader_engine.sync_engine
    ledger = ConnectionLedger(database)

    def disconnect(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if "JOIN run_account" in statement:
            call.dropped.set()

    sql_event.listen(engine, "before_cursor_execute", disconnect)
    try:
        await call.run(app)
    finally:
        sql_event.remove(engine, "before_cursor_execute", disconnect)

    assert call.status == 503
    assert ledger.outstanding == database.units_in_flight() == 0
