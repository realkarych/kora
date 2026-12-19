import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient, Response
from sqlalchemy import event, select, update
from sqlalchemy.util import await_

from kora.api.application import create_application
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.weekly import WeeklyRunner
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import graph_default, graph_version
from kora.db.tokens import revoke_token
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.run_read_support import VIEWER_CREDENTIAL, authorization, token
from tests.api.support import (
    RequestIds,
    api_capture,
    application,
    client_for,
    deployment_services,
)
from tests.api.test_launchable_graphs import PATH, publish
from tests.api.test_schedules import CREDENTIAL, DUE, SET, schedule
from tests.db.closing import ConnectionLedger
from tests.db.seed import Seeder
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import AuthorityClock, seed_case

__all__ = ["api_capture", "preparer"]
BASE = "/api/v1/namespaces/default/graphs/report"
DEFAULT = BASE + "/default-version"
ORIGIN = "http://127.0.0.1"


@dataclass(frozen=True)
class Releases:
    app: ApiExchange
    token_id: str
    first: str
    second: str

    def rollback(self) -> dict[str, str]:
        return {"graph_version": self.first, "expected_graph_version": self.second}


@pytest_asyncio.fixture
async def releases(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> Releases:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    token_id = await token(database, ns)
    await token(database, ns, "worker", "service")
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    async with KoraClient(ORIGIN, VIEWER_CREDENTIAL, asgi_app=app) as author:
        first = await publish(author)
        second = await publish(author, revision=2)
    return Releases(app, token_id, first, second)


@pytest.mark.asyncio
async def test_only_an_active_version_of_this_graph_can_be_selected(
    database: Database, releases: Releases
) -> None:
    async with KoraClient(ORIGIN, VIEWER_CREDENTIAL, asgi_app=releases.app) as author:
        foreign = await publish(author, name="other")
    change = releases.rollback()
    headers = authorization()
    async with client_for(releases.app) as http:
        absent = await http.put(DEFAULT, json=change)
        worker = await http.put(DEFAULT, headers=authorization("worker"), json=change)
        invalid = [
            await http.put(DEFAULT, headers=headers, json=body)
            for body in (
                {"graph_version": releases.first},
                {**change, "graph_version": "invalid"},
                {**change, "force": True},
            )
        ]
        wrong = await http.put(
            DEFAULT, headers=headers, json={**change, "graph_version": foreign}
        )
        selected = await http.put(DEFAULT, headers=headers, json=change)
        async with database.transaction() as writer:
            await writer.execute(
                update(graph_version)
                .where(graph_version.c.id == releases.first[3:])
                .values(status="retired")
            )
        hidden = await http.get(PATH + "/report", headers=headers)
        page = await http.get(PATH, headers=headers)
        refused = await http.post(
            BASE + "/runs", headers=headers, json={"params": {"name": "inactive"}}
        )
        inactive = await http.put(DEFAULT, headers=headers, json=change)
        recovered = await http.put(
            DEFAULT,
            headers=headers,
            json={
                "graph_version": releases.second,
                "expected_graph_version": releases.first,
            },
        )

    assert absent.status_code == 401
    assert worker.status_code == 403
    assert all(response.status_code == 422 for response in invalid)
    assert wrong.status_code == hidden.status_code == inactive.status_code == 404
    assert selected.headers["cache-control"] == "no-store"
    assert selected.status_code == recovered.status_code == 200
    assert selected.json() == {
        "graph": "report",
        "number": 1,
        "graph_version_id": releases.first,
    }
    assert recovered.json()["graph_version_id"] == releases.second
    assert [item["graph"] for item in page.json()["items"]] == ["other"]
    assert refused.status_code == 500
    assert refused.json()["error"]["code"] == "API010"
    assert not (await start_rows(database))["run"]
    assert database.units_in_flight() == 0


@asynccontextmanager
async def pause_default_change(
    database: Database,
    http: AsyncClient,
    path: str,
    headers: dict[str, str],
    change: dict[str, str],
) -> AsyncGenerator[asyncio.Task[Response]]:
    engine = database.reader_engine.sync_engine
    entered, release = asyncio.Event(), asyncio.Event()

    def hold(connection: object, cursor: object, statement: str, *args: object) -> None:
        if not entered.is_set() and "graph_version_read_admission" in statement:
            entered.set()
            await_(release.wait())

    event.listen(engine, "after_cursor_execute", hold)
    pending = asyncio.create_task(http.put(path, headers=headers, json=change))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        yield pending
    finally:
        release.set()
        try:
            if not pending.done():
                await pending
        finally:
            event.remove(engine, "after_cursor_execute", hold)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "race", ["publish", "select", "retire", "contract", "revoke", "cancel"]
)
async def test_default_change_rechecks_selection_and_access_after_preparation(
    database: Database, releases: Releases, preparer: DeploymentPreparer, race: str
) -> None:
    ledger = ConnectionLedger(database)
    async with (
        client_for(releases.app) as http,
        KoraClient(ORIGIN, VIEWER_CREDENTIAL, asgi_app=releases.app) as author,
    ):
        third = ""
        async with pause_default_change(
            database, http, DEFAULT, authorization(), releases.rollback()
        ) as pending:
            if race == "publish":
                third = await publish(author, revision=3)
            elif race == "select":
                winner = await http.put(
                    DEFAULT, headers=authorization(), json=releases.rollback()
                )
                assert winner.status_code == 200
            elif race == "cancel":
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(pending, 10)
            else:
                async with database.transaction() as writer:
                    if race in ("retire", "contract"):
                        change = (
                            {"status": "retired"}
                            if race == "retire"
                            else {"execution_contract_digest": "1" * 64}
                        )
                        await writer.execute(
                            update(graph_version)
                            .where(graph_version.c.id == releases.first[3:])
                            .values(**change)
                        )
                    else:
                        await revoke_token(writer, releases.token_id)

        if race != "cancel":
            result = await pending
            expected = {
                "publish": 409,
                "select": 409,
                "retire": 404,
                "contract": 404,
                "revoke": 403,
            }
            assert result.status_code == expected[race]
        if race == "publish":
            assert (
                await author.get_launchable_graph("default", "report")
            ).response.graph_version_id == third
        async with database.read_transaction() as reader:
            selected = await reader.scalar(select(graph_default.c.number))

    assert selected == (1 if race == "select" else None)
    assert not preparer.busy
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_schedule_fires_on_b_after_rollback_and_new_publication_selects_c(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    await seed_case(database, "default")
    clock = AuthorityClock(DUE - timedelta(minutes=1))
    services = deployment_services(database, preparer, HARNESS)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        services,
    )
    headers = authorization(CREDENTIAL)
    async with (
        KoraClient(ORIGIN, CREDENTIAL, asgi_app=app) as author,
        client_for(app) as http,
    ):
        first = await publish(author)
        second = await publish(author, revision=2)
        configured = await http.put(SET, headers=headers, json=schedule(second))

        selected = await http.put(
            DEFAULT,
            headers=headers,
            json={
                "graph_version": first,
                "expected_graph_version": second,
            },
        )
        clock.moment = DUE
        fired = await WeeklyRunner(services, clock).tick()
        rows = await start_rows(database)
        third = await publish(author, revision=3)
        card = await author.get_launchable_graph("default", "report")
        manual = await http.post(
            BASE + "/runs", headers=headers, json={"params": {"name": "after"}}
        )

    assert configured.status_code == selected.status_code == 200
    assert fired
    assert [row["graph_version_id"] for row in rows["run"]] == [second[3:]]
    assert manual.status_code == 201
    assert manual.json()["graph_version_id"] == card.response.graph_version_id == third
    assert card.response.number == 3
