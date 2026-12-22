import asyncio
import json

import httpx
import pytest
from sqlalchemy import event, update
from sqlalchemy.util import await_
from starlette.types import Message

from kora.api.application import create_application
from kora.api.graph_deployment_worker import MAX_READ_WAITERS, DeploymentPreparer
from kora.api.launchable_graphs import page_entries
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.graph_catalog import GraphEntry
from kora.db.graph_deployment_reads import StoredGraphVersion
from kora.db.tables import api_token, graph_version
from kora.db.tokens import revoke_token
from kora.ir.json import JsonObject
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.launchable_graphs import LaunchableGraphs
from kora.models.runs import AcceptedRun, TriggerRequest
from tests.api.deployment_cases import HARNESS, preparer, skeleton_ir
from tests.api.run_read_support import VIEWER_CREDENTIAL, authorization, token
from tests.api.support import (
    RequestIds,
    api_capture,
    application,
    client_for,
    deployment_services,
)
from tests.api.test_run_events import (
    DisconnectableEventPage,
    ObservedCurrentAuthenticator,
)
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.closing import ConnectionLedger, until
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import LocalTeamAuthenticator, membership

__all__ = ["api_capture", "preparer"]
PATH = "/api/v1/namespaces/default/launchable-graphs"
PRIVATE = "private-prompt-canary"
SCHEMA: JsonObject = {
    "type": "object",
    "properties": {"name": {"type": "string", "description": "Client name"}},
    "required": ["name"],
}


async def publish(client: KoraClient, name: str = "report", revision: int = 1) -> str:
    ir = skeleton_ir(graph=name, namespace="default")
    child(ir, "graph")["params"] = SCHEMA
    child(ir, "graph", "nodes", "agent", "config")["prompt"] = f"{PRIVATE} {revision}"
    result = await client.deploy(
        "default", DeployRequest(graph=name, ir=OpaqueObject(ir), resources=())
    )
    return result.response.graph_version_id


@pytest.mark.asyncio
async def test_list_inspect_and_start_an_explicit_graph_across_clients(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    await token(database, ns, "author")
    await token(database, ns)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    async with KoraClient("http://127.0.0.1", "author", asgi_app=app) as author:
        version = await publish(author)
    entry = {"graph": "report", "number": 1, "graph_version_id": version}
    async with (
        running_app(app) as origin,
        KoraClient(origin, VIEWER_CREDENTIAL) as reader,
        httpx.AsyncClient(
            base_url=origin, trust_env=False, headers=authorization()
        ) as client,
    ):
        env = {
            "KORA_URL": origin,
            "KORA_TOKEN": VIEWER_CREDENTIAL,
            "KORA_NAMESPACE": "default",
        }
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )

        try:
            page = await client.get(PATH)
            details = await client.get(PATH + "/report")
            listed = await reader.list_launchable_graphs("default")
            card = await reader.get_launchable_graph("default", "report")
            cli = await kora(["launchable-graphs", "--json"], env)
            selected = await kora(["launchable-graphs", "report", "--json"], env)
            human = await kora(["launchable-graphs", "report"], env)
            missing = await kora(["launchable-graphs", "absent", "--json"], env)
            invalid = await kora(["launchable-graphs", "--limit", "0", "--json"], env)
            mcp = [
                child(
                    await session.request(
                        "tools/call",
                        {
                            "name": "kora_launchable_graphs",
                            "arguments": {"namespace": "default", **arguments},
                        },
                    ),
                    "result",
                )
                for arguments in (
                    {},
                    {"graph": "report"},
                    {"graph": "absent"},
                    {"limit": 0},
                )
            ]
            await publish(reader, revision=2)
            await publish(reader, name="second")
            next_steps = await kora(
                ["launchable-graphs", "--namespace", "default", "--limit", "1"],
                {**env, "KORA_NAMESPACE": "other"},
            )
            receipt = await reader.trigger(
                "default",
                "report",
                TriggerRequest(
                    params=OpaqueObject({"name": "private-parameter-canary"}),
                    graph_version=card.response.graph_version_id,
                ),
            )
        finally:
            code, stderr = await session.close()

    assert page.status_code == details.status_code == 200
    assert (
        page.headers["cache-control"] == details.headers["cache-control"] == "no-store"
    )
    assert code == cli.code == selected.code == 0
    assert (
        page.json()
        == listed.document
        == json.loads(cli.stdout)
        == mcp[0]["structuredContent"]
        == {"items": [entry], "next_cursor": None}
    )
    assert (
        details.json()
        == card.document
        == json.loads(selected.stdout)
        == mcp[1]["structuredContent"]
        == {**entry, "params_schema": SCHEMA}
    )
    assert next_steps.code == 0
    assert (
        b"kora launchable-graphs --namespace default --limit 1 --cursor "
        in next_steps.stdout
    )
    assert b"kora launchable-graphs GRAPH --namespace default" in next_steps.stdout
    assert human.code == 0
    assert b"Client name" in human.stdout
    assert (
        f"kora trigger report --namespace default --graph-version {version}".encode()
        in human.stdout
    )
    assert PRIVATE.encode() not in human.stdout
    assert invalid.code == 1
    assert mcp[3]["isError"] is True
    assert (
        child(mcp[3], "structuredContent", "error")["code"]
        == json.loads(invalid.stdout)["error"]["code"]
        == "API003"
    )
    assert missing.code == 1
    assert mcp[2]["isError"] is True
    assert (
        child(mcp[2], "structuredContent", "error")["code"]
        == json.loads(missing.stdout)["error"]["code"]
        == "API001"
    )
    assert isinstance(receipt.response, AcceptedRun)
    assert receipt.response.graph_version_id == version
    assert receipt.response.run_id.startswith("run_")
    assert PRIVATE.encode() not in stderr + cli.stderr + selected.stderr
    records = api_capture.finish()
    assert any(
        row["event"] == "api.launchable_graphs.finished" and row["rows"] == 1
        for row in records
    )
    assert PRIVATE not in str(records)
    assert "private-parameter-canary" not in str(records)
    assert "Client name" not in str(records)
    assert database.units_in_flight() == 0
    assert not preparer.busy


@pytest.mark.asyncio
async def test_graph_pages_recheck_authority_and_bind_namespace_and_limit(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        other = await seed.namespace("other")
        await seed.graph(ns, "empty")
    viewer = await token(database, ns)
    await token(database, ns, "worker", "service")
    await token(database, other, "other")
    authentication = ObservedCurrentAuthenticator(database)
    app = create_application(
        authentication,
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
    )
    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as author:
        await publish(author)
        retired = await publish(author, revision=2)
    async with database.transaction() as writer:
        await writer.execute(
            update(graph_version)
            .where(graph_version.c.id == retired[3:])
            .values(status="retired")
        )
    authentication.current.clear()

    async with client_for(app) as client:
        first = await client.get(PATH + "?limit=1", headers=authorization())
        cursor = first.json()["next_cursor"]
        query = {"limit": 1, "cursor": cursor}
        following = await client.get(PATH, params=query, headers=authorization())
        details = await client.get(PATH + "/report", headers=authorization())
        foreign = await client.get(
            PATH.replace("default", "other"),
            params=query,
            headers=authorization("other"),
        )
        refused = [
            await client.get(PATH + tail, headers=authorization())
            for tail in (
                "?limit=01",
                "?limit=101",
                "?limit=1&limit=1",
                "?q=private-text",
                "?cursor=bad",
                "?cursor=" + cursor,
                "/report?version=1",
                "/bad-name",
            )
        ]
        body = await client.request(
            "GET", PATH, headers=authorization(), content=b"data"
        )
        anonymous = await client.get(PATH)
        worker = await client.get(PATH, headers=authorization("worker"))
        wrong = await client.get(PATH + "/report", headers=authorization("other"))
        async with database.transaction() as writer:
            await writer.execute(
                update(api_token).where(api_token.c.id == viewer).values(namespaces=[])
            )
        denied = await client.get(PATH + "?limit=bad", headers=authorization())
        async with database.transaction() as writer:
            await revoke_token(writer, viewer)
        revoked = await client.get(PATH, params=query, headers=authorization())

    assert first.json()["items"] == []
    assert following.json() == {"items": [], "next_cursor": None}
    assert details.status_code == 404
    assert all(r.status_code == 422 for r in [foreign, body, *refused])
    assert anonymous.status_code == revoked.status_code == 401
    assert worker.status_code == wrong.status_code == denied.status_code == 403
    assert all(
        r.headers["cache-control"] == "no-store" for r in [anonymous, worker, *refused]
    )
    assert authentication.current == [True] * (len(refused) + 10)
    assert "private-text" not in str(api_capture.finish())
    assert database.units_in_flight() == 0


class DisconnectableGraphRead(DisconnectableEventPage):
    async def receive(self) -> Message:
        if not self.receives:
            self.receives += 1
            return {"type": "http.request", "body": b"", "more_body": False}
        return await super().receive()


@pytest.mark.asyncio
async def test_concurrent_graph_reads_wait_without_holding_snapshots(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        await seed.namespace("other")
    await token(database, ns)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as author:
        older = await publish(author)
        current = await publish(author, revision=2)
    ledger = ConnectionLedger(database)
    card = PATH + "/report"
    foreign = card.replace("default", "other")
    dropped = DisconnectableGraphRead(
        card, headers=[(b"authorization", authorization()["Authorization"].encode())]
    )
    async with client_for(app) as client, asyncio.TaskGroup() as group:
        client.headers.update(authorization())

        async with preparer.hold():
            denied = [
                group.create_task(client.get(foreign)) for _ in range(MAX_READ_WAITERS)
            ]
            await until(
                lambda: (
                    all(task.done() for task in denied)
                    or preparer.waiting_reads == MAX_READ_WAITERS
                )
            )
            unauthorized_waiters = preparer.waiting_reads
        async with preparer.hold():
            disconnect = group.create_task(dropped.run(app))
            await until(lambda: preparer.waiting_reads == 1)
            dropped.dropped.set()
            await disconnect
            after_disconnect = preparer.waiting_reads
            details = group.create_task(client.get(f"{card}?graph_version={current}"))
            topology = group.create_task(
                client.get(f"{card}/topology?graph_version={older}")
            )
            pages = [
                group.create_task(client.get(PATH)) for _ in range(MAX_READ_WAITERS - 2)
            ]
            await until(lambda: preparer.waiting_reads == MAX_READ_WAITERS)
            overflow = await client.get(card)
            unauthorized = await client.get(foreign + "?limit=bad")
            forbidden = await client.get(foreign)
            bad_page = await client.get(PATH + "?limit=0")
            bad_card = await client.get(card + "?version=1")
            bad_body = await client.request("GET", card, content=b"private")
            waiting = preparer.waiting_reads
            connections = ledger.outstanding
            units = database.units_in_flight()
            write = await client.put(
                "/api/v1/namespaces/default/graphs/report/default-version",
                json={"graph_version": older, "expected_graph_version": current},
            )

    assert unauthorized_waiters == 0
    assert all(task.result().status_code == 403 for task in denied)
    assert forbidden.status_code == 403
    assert unauthorized.status_code == 404
    assert bad_page.status_code == bad_card.status_code == bad_body.status_code == 422
    assert dropped.status == 503
    assert after_disconnect == 0
    assert overflow.status_code == 503
    assert overflow.json()["error"]["code"] == "API011"
    assert waiting == MAX_READ_WAITERS
    assert connections == units == 0
    assert write.status_code == 503
    assert write.json()["error"]["code"] == "API011"
    assert details.result().status_code == topology.result().status_code == 200
    assert details.result().json()["graph_version_id"] == current
    assert topology.result().json()["graph_version_id"] == older
    assert all(page.result().status_code == 200 for page in pages)
    assert not preparer.busy
    assert (
        preparer.waiting_reads == ledger.outstanding == database.units_in_flight() == 0
    )


@pytest.mark.asyncio
async def test_graph_details_refuse_corruption_and_release_preparation(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    await token(database, ns)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as author:
        await publish(author)

    async with client_for(app) as client:
        async with preparer.hold(), asyncio.TaskGroup() as group:
            pending = group.create_task(
                client.get(PATH + "/report", headers=authorization())
            )
            await until(lambda: preparer.waiting_reads == 1)
            busy = await pending
            remaining = preparer.waiting_reads
        async with database.transaction() as writer:
            await writer.execute(update(graph_version).values(ir_digest="0" * 64))
        damaged = await client.get(PATH + "/report", headers=authorization())
        damaged_page = await client.get(PATH, headers=authorization())
        async with database.transaction() as writer:
            await writer.execute(update(graph_version).values(status="retired"))
        retired = await client.get(PATH + "/report", headers=authorization())
        page = await client.get(PATH, headers=authorization())

    assert busy.status_code == 503
    assert busy.json()["error"]["code"] == "API011"
    assert remaining == 0
    assert damaged.status_code == damaged_page.status_code == 500
    assert PRIVATE not in damaged.text
    assert retired.status_code == 404
    assert page.json() == {"items": [], "next_cursor": None}
    assert not preparer.busy
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_interrupted_card_releases_snapshot_and_preparation(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture, cancel: bool
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    await token(database, ns)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as author:
        version = await publish(author)
    card = PATH + "/report"
    ledger = ConnectionLedger(database)
    engine = database.reader_engine.sync_engine

    async def interrupt(client: httpx.AsyncClient, path: str) -> None:
        reading = asyncio.Event()
        release = asyncio.Event()

        def hold(
            connection: object, cursor: object, statement: str, *args: object
        ) -> None:
            if preparer.busy and "graph_version_read_admission" in statement:
                reading.set()
                await_(release.wait())

        event.listen(engine, "before_cursor_execute", hold)
        try:
            task = asyncio.create_task(client.get(path, headers=authorization()))
            await asyncio.wait_for(reading.wait(), 10)
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10)
            else:
                refused = await asyncio.wait_for(task, 10)
                assert refused.status_code == 409
                assert refused.json()["error"]["details"] == {
                    "reason": "read_budget_exceeded"
                }
                assert "page limit" not in refused.text
        finally:
            release.set()
            event.remove(engine, "before_cursor_execute", hold)

    async with client_for(app) as client:
        for path in (card, f"{card}/topology?graph_version={version}"):
            await interrupt(client, path)

            assert ledger.outstanding == database.units_in_flight() == 0
            assert not preparer.busy

            available = await client.get(path, headers=authorization())

            assert available.status_code == 200
            assert ledger.outstanding == database.units_in_flight() == 0
            assert not preparer.busy


@pytest.mark.asyncio
async def test_graph_discovery_requires_viewer_separately_from_start(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    await token(database, ns)
    auth = LocalTeamAuthenticator(database)
    app = create_application(
        auth,
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
    )
    auth.memberships["saved-actor"] = (membership(ns, editor=True),)
    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as editor:
        version = await publish(editor)
    start_path = "/api/v1/namespaces/default/graphs/report/runs"
    payload = {"params": {"name": "example"}, "graph_version": version}
    topology_path = PATH + f"/report/topology?graph_version={version}"

    async with client_for(app) as client:
        auth.memberships["saved-actor"] = (membership(ns, viewer=True),)
        page = await client.get(PATH, headers=authorization())
        details = await client.get(PATH + "/report", headers=authorization())
        topology = await client.get(topology_path, headers=authorization())
        denied = await client.post(start_path, headers=authorization(), json=payload)
        auth.memberships["saved-actor"] = (membership(ns, operator=True, admin=True),)
        hidden = await client.get(PATH, headers=authorization())
        revoked = await client.get(PATH + "/report", headers=authorization())
        concealed = await client.get(topology_path, headers=authorization())
        auth.memberships["saved-actor"] = (membership(ns, viewer=True, operator=True),)
        started = await client.post(start_path, headers=authorization(), json=payload)

    assert page.json()["items"][0]["graph_version_id"] == version
    assert details.json()["params_schema"] == SCHEMA
    assert topology.status_code == 200
    assert concealed.status_code == 404
    assert version not in concealed.text
    assert denied.status_code == hidden.status_code == revoked.status_code == 403
    assert started.status_code == 201
    assert AcceptedRun.model_validate_json(started.content).graph_version_id == version
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_catalog_omits_versions_incompatible_with_current_installation(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    await token(database, ns)
    original = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=original
    ) as author:
        await publish(author)
    changed = application(
        database, api_capture, deployment_services(database, preparer, "codex")
    )

    async with client_for(changed) as client:
        page = await client.get(PATH, headers=authorization())
        details = await client.get(PATH + "/report", headers=authorization())

    assert page.json() == {"items": [], "next_cursor": None}
    assert details.status_code == 404
    assert not preparer.busy
    assert database.units_in_flight() == 0


def test_catalog_stops_before_the_next_expensive_check_or_eleventh_version() -> None:
    entries = (GraphEntry("inactive", "missing", None),) + tuple(
        GraphEntry(f"report_{i}", str(i), StoredGraphVersion(str(i), 1))
        for i in range(11)
    )
    times = iter((0.0, 2.5, 2.5))

    fast = tuple(page_entries(entries, 4.75, lambda: 0.0))
    slow = tuple(page_entries(entries, 4.75, lambda: next(times)))
    rest = tuple(page_entries(entries[len(slow) :], 4.75, lambda: 0.0))

    assert fast == entries[:11]
    assert slow == entries[:2]
    assert slow + rest == entries


async def walk_catalog(
    client: httpx.AsyncClient, count: int, *, limit: int | None = None
) -> list[LaunchableGraphs]:
    pages: list[LaunchableGraphs] = []
    query = {} if limit is None else {"limit": str(limit)}
    for _ in range(count):
        response = await client.get(PATH, params=query, headers=authorization())
        assert response.status_code == 200
        page = LaunchableGraphs.model_validate_json(response.content)
        pages.append(page)
        if page.next_cursor is None:
            break
        query["cursor"] = page.next_cursor
    return pages


@pytest.mark.asyncio
async def test_catalog_walk_bounds_checks_and_excludes_non_object_inputs(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    await token(database, ns)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as author:
        schemas: dict[str, JsonObject] = {
            "a": {"type": "array"},
            "b": {"type": ["string", "null"]},
            "c": {"type": ["object", "array"]},
        }
        for name, schema in schemas.items():
            ir = skeleton_ir(graph=name, namespace="default")
            child(ir, "graph")["params"] = schema
            await author.deploy(
                "default", DeployRequest(graph=name, ir=OpaqueObject(ir), resources=())
            )
        names = (
            "report_a",
            "report9",
            "report_",
            "reporta",
            "report",
            "report10",
            "report_0",
            "report0",
        )
        for name in names:
            await publish(author, name=name)

    async with client_for(app) as client:
        small = await walk_catalog(client, 11, limit=2)
        pages = await walk_catalog(client, 11)
        hidden = [
            await client.get(f"{PATH}/{name}", headers=authorization())
            for name in ("a", "b")
        ]
        available = await client.get(f"{PATH}/c", headers=authorization())

    assert not small[0].items
    assert all(len(page.items) <= 2 for page in small)
    assert len(pages[0].items) <= 8
    for walk in (small, pages):
        assert walk[0].next_cursor is not None
        assert walk[-1].next_cursor is None
        assert [item.graph for page in walk for item in page.items] == [
            "c",
            *sorted(names),
        ]
    assert all(response.status_code == 404 for response in hidden)
    assert available.json()["params_schema"] == {"type": ["object", "array"]}
    assert not preparer.busy
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_inspect_an_older_graph_without_changing_the_default(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        other = await seed.namespace("other")
    await token(database, ns)
    await token(database, other, "other")
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    async with (
        running_app(app) as origin,
        KoraClient(origin, VIEWER_CREDENTIAL) as client,
        httpx.AsyncClient(
            base_url=origin, trust_env=False, headers=authorization()
        ) as http,
    ):
        older = await publish(client)
        current = await publish(client, revision=2)
        foreign = await publish(client, "alternate")
        path = PATH + "/report"
        other_path = path.replace("default", "other")
        env = {
            "KORA_URL": origin,
            "KORA_TOKEN": VIEWER_CREDENTIAL,
            "KORA_NAMESPACE": "default",
        }
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )

        try:
            details = await client.get_launchable_graph(
                "default", "report", graph_version=older
            )
            cli = [
                await kora(
                    [
                        "launchable-graphs",
                        "report",
                        "--graph-version",
                        version,
                        "--json",
                    ],
                    env,
                )
                for version in (older, foreign)
            ]
            mcp = [
                child(
                    await session.request(
                        "tools/call",
                        {
                            "name": "kora_launchable_graphs",
                            "arguments": {
                                "namespace": "default",
                                "graph": "report",
                                "graph_version": version,
                            },
                        },
                    ),
                    "result",
                )
                for version in (older, foreign)
            ]
            hidden = [
                await http.get(path, params={"graph_version": version})
                for version in (foreign, "gv_" + "0" * 26)
            ]
            denied = await http.get(other_path, params={"graph_version": older})
            hidden.append(
                await http.get(
                    other_path,
                    params={"graph_version": older},
                    headers=authorization("other"),
                )
            )
            invalid = [
                await http.get(path + suffix)
                for suffix in (
                    "?graph_version=",
                    "?graph_version=invalid",
                    f"?graph_version={older}&graph_version={current}",
                    f"?graph_version={older}&limit=1",
                )
            ]
            listed = await client.list_launchable_graphs("default")
            default = await client.get_launchable_graph("default", "report")
        finally:
            code, stderr = await session.close()

    assert code == cli[0].code == 0
    assert (
        details.document
        == json.loads(cli[0].stdout)
        == mcp[0]["structuredContent"]
        == {
            "graph": "report",
            "graph_version_id": older,
            "number": 1,
            "params_schema": SCHEMA,
        }
    )
    assert cli[1].code == 1
    assert mcp[1]["isError"] is True
    assert (
        json.loads(cli[1].stdout)["error"]["code"]
        == child(mcp[1], "structuredContent", "error")["code"]
        == "API001"
    )
    assert PRIVATE.encode() not in stderr + cli[0].stdout + cli[1].stdout
    assert denied.status_code == 404
    assert denied.json()["error"]["code"] == "API001"
    assert all(
        response.status_code == 404 and response.json()["error"]["code"] == "API001"
        for response in hidden
    )
    assert all(response.status_code == 422 for response in invalid)
    assert (
        listed.response.items[-1].graph_version_id
        == default.response.graph_version_id
        == current
    )
    assert not preparer.busy
    assert database.units_in_flight() == 0
