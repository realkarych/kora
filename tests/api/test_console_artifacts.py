import asyncio
from dataclasses import dataclass, replace
from unittest.mock import create_autospec

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import event, insert, update
from sqlalchemy.util import await_
from starlette.types import Scope

from kora.api.application import create_application
from kora.api.artifact_routes import (
    ArtifactDetailRoute,
    ArtifactLineageRoute,
    RunArtifactsRoute,
)
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION, SESSION
from kora.api.console_sessions import TEAM_SESSION_LIFETIME
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_limits import MAX_REQUEST_BYTES
from kora.api.team_routes import TokenReceipt
from kora.conformance.capture import Capture
from kora.db.artifact_reads import METADATA_JSON_MAX_BYTES, PREVIEW_MAX_BYTES
from kora.db.connection import Database
from kora.db.tables import artifact_lineage, artifact_version
from kora.db.team_authentication import TeamDirectory
from kora.models.artifacts import ArtifactDetail, ArtifactPage, LineagePage
from kora.models.console import LOGIN_LINK_PATH
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.standalone.console import InstalledConsole
from kora.standalone.team_authentication import team_routes
from tests.api.run_read_support import authorization, token
from tests.api.support import RequestIds, api_capture, lifespan
from tests.api.test_console_sessions import LOGOUT, ORIGIN, SAME_ORIGIN
from tests.api.test_run_events import DisconnectableEventPage
from tests.db.closing import ConnectionLedger
from tests.db.seed import DIGEST, Seeder
from tests.db.test_run_event_reads import seed_run
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, issued, signer
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    CODE,
    LOGIN,
    TOKENS,
    mutation,
    person,
    sign_in_query,
)
from tests.team_authorization.test_team_clients import grant

__all__ = ["api_capture", "client", "signer"]

ASSETS = ConsoleAssets(b"<html><head></head><body></body></html>", {})
HINT = '<meta name="kora-artifacts" content="enabled" />'
BASE = "/console/api/v1/namespaces/default"
READERS = ("list", "detail", "lineage")
PREVIEW = "private-preview-canary"


@dataclass(frozen=True)
class Artifacts:
    namespace: str
    run: str
    report: str
    sources: tuple[str, str]

    @property
    def paths(self) -> tuple[str, str, str]:
        detail = f"{BASE}/artifacts/art_{self.report}"
        return f"{BASE}/runs/run_{self.run}/artifacts", detail, detail + "/lineage"


@pytest_asyncio.fixture
async def artifacts(database: Database) -> Artifacts:
    async with database.transaction() as writer:
        scope = await seed_run(writer)
        seed = Seeder(writer)
        report, first, second = seed.new_id(), seed.new_id(), seed.new_id()
        for name, key in (("report", report), ("first", first), ("second", second)):
            await writer.execute(
                insert(artifact_version).values(
                    id=key,
                    run_id=scope.run_id,
                    node_instance_id=scope.node_id,
                    attempt_id=scope.attempt_id,
                    output_name=name,
                    type_name="Report",
                    contract_digest=DIGEST,
                    validation_result={"valid": True},
                    digest_selection={"mode": "full"},
                    digest=DIGEST,
                    storage_ref="blob://private",
                    size=128,
                    inline={"answer": PREVIEW},
                    payload_digest=DIGEST,
                    status="published",
                    payload_state="present",
                    **seed.stamps(),
                )
            )
            if key != report:
                await writer.execute(
                    insert(artifact_lineage).values(
                        artifact_version_id=report,
                        input_name=name,
                        consumed_artifact_version_id=key,
                        relation="direct",
                        **seed.stamps(),
                    )
                )
    return Artifacts(scope.namespace_id, scope.run_id, report, (first, second))


def local_app(
    database: Database,
    capture: Capture,
    readers: tuple[str, ...] = READERS,
    *,
    console_database: Database | None = None,
) -> ApiExchange:
    clock = AuthorityClock()
    auth = StaticTokenAuthenticator({}, database)
    console = InstalledConsole(ORIGIN, ASSETS)
    return create_application(
        auth,
        capture.diagnostics,
        clock,
        RequestIds(),
        console=console.routes(console_database or database, clock, auth),
        run_artifacts=RunArtifactsRoute(database, clock) if "list" in readers else None,
        artifact_detail=ArtifactDetailRoute(database) if "detail" in readers else None,
        artifact_lineage=ArtifactLineageRoute(database, clock)
        if "lineage" in readers
        else None,
    )


def browser_for(app: ApiExchange) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
    )


async def redeem(browser: httpx.AsyncClient, bearer: dict[str, str]) -> None:
    link = await browser.post(
        LOGIN_LINK_PATH, headers=bearer, json={"destination": "session"}
    )
    assert link.status_code == 201
    login = await browser.get(link.json()["url"], headers=REDEMPTION)
    assert login.status_code == 303


@pytest.mark.asyncio
@pytest.mark.parametrize("readers", [(), ("list",), ("detail",), ("lineage",), READERS])
async def test_optional_readers_mount_individually_and_only_advertise_a_complete_set(
    database: Database,
    api_capture: Capture,
    artifacts: Artifacts,
    readers: tuple[str, ...],
) -> None:
    app = local_app(database, api_capture, readers)
    framework = app.application
    assert isinstance(framework, FastAPI)

    async with lifespan(app), browser_for(app) as browser:
        documents = [
            await browser.get(path)
            for path in (
                "/console/session",
                f"/console/runs/default/run_{artifacts.run}",
            )
        ]
        responses = [
            await browser.get(path, headers=SAME_ORIGIN) for path in artifacts.paths
        ]
        paths = framework.openapi()["paths"]

    assert all(doc.text.count(HINT) == int(readers == READERS) for doc in documents)
    assert [response.status_code for response in responses] == [
        401 if name in readers else 404 for name in READERS
    ]
    assert not any(path.startswith("/console/") for path in paths)
    assert sum("/artifacts" in path for path in paths) == len(readers)


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", READERS)
async def test_console_rejects_a_reader_on_another_database(
    database: Database, api_capture: Capture, reader: str
) -> None:
    other = Database(database.settings)

    try:
        with pytest.raises(ValueError, match="same database"):
            local_app(database, api_capture, (reader,), console_database=other)
    finally:
        await other.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("index", range(3), ids=READERS)
async def test_mirrors_accept_only_same_origin_session_gets(
    database: Database, api_capture: Capture, artifacts: Artifacts, index: int
) -> None:
    await token(database, artifacts.namespace, transcripts=True)
    app = local_app(database, api_capture)
    path = artifacts.paths[index]
    params = {"direction": "upstream"} if index == 2 else {}
    public = path.removeprefix("/console")
    async with lifespan(app), browser_for(app) as browser:
        await redeem(browser, authorization())

        session = await browser.get(path, params=params, headers=SAME_ORIGIN)
        bearer = await browser.get(public, params=params, headers=authorization())
        cookie_only = await browser.get(public, params=params, headers=SAME_ORIGIN)
        wrong_method = await browser.post(path, headers=SAME_ORIGIN)
        malformed = await browser.get(path + "/extra", headers=SAME_ORIGIN)
        encoded = await browser.get(
            path.replace("default", "%64efault"), headers=SAME_ORIGIN
        )
        forbidden = [
            await browser.get(path, params=params, headers=headers)
            for headers in (
                {},
                {"sec-fetch-site": "cross-site"},
                SAME_ORIGIN | {"origin": "https://other.test"},
                SAME_ORIGIN | {"host": "other.test"},
                SAME_ORIGIN | authorization(),
                SAME_ORIGIN | {"Authorization": ""},
            )
        ]
        oversized = await browser.request(
            "GET",
            path,
            params=params,
            headers=SAME_ORIGIN,
            content=b"x" * (MAX_REQUEST_BYTES + 1),
        )

    assert session.status_code == bearer.status_code == 200
    assert session.json() == bearer.json()
    assert cookie_only.status_code == 401
    assert wrong_method.status_code == 405
    assert wrong_method.headers["allow"] == "GET"
    assert malformed.status_code == encoded.status_code == 404
    assert oversized.status_code == 422
    assert all(response.status_code == 403 for response in forbidden)
    assert all(
        response.headers["cache-control"] == "no-store"
        for response in (
            session,
            bearer,
            cookie_only,
            wrong_method,
            oversized,
            *forbidden,
        )
    )
    assert all(PREVIEW not in response.text for response in forbidden)


@pytest.mark.asyncio
async def test_list_and_lineage_cursors_are_scoped_and_paginate_in_order(
    database: Database, api_capture: Capture, artifacts: Artifacts
) -> None:
    await token(database, artifacts.namespace)
    app = local_app(database, api_capture)
    listing, detail, lineage = artifacts.paths
    peer = lineage.replace(artifacts.report, artifacts.sources[0])
    async with lifespan(app), browser_for(app) as browser:
        await redeem(browser, authorization())
        browser.headers.update(SAME_ORIGIN)

        page = ArtifactPage.model_validate_json(
            (await browser.get(listing + "?limit=1")).content
        )
        edges = LineagePage.model_validate_json(
            (await browser.get(lineage + "?direction=upstream&limit=1")).content
        )
        next_page = await browser.get(f"{listing}?limit=1&cursor={page.next_cursor}")
        next_edges = await browser.get(
            f"{lineage}?direction=upstream&limit=1&cursor={edges.next_cursor}"
        )
        downstream = await browser.get(peer + "?direction=downstream")
        invalid = [
            await browser.get(url)
            for url in (
                f"{listing}?limit=2&cursor={page.next_cursor}",
                f"{listing}?limit=1&cursor={edges.next_cursor}",
                f"{lineage}?direction=upstream&limit=2&cursor={edges.next_cursor}",
                f"{lineage}?direction=upstream&limit=1&cursor={edges.next_cursor}=",
                f"{lineage}?direction=downstream&limit=1&cursor={edges.next_cursor}",
                f"{peer}?direction=upstream&limit=1&cursor={edges.next_cursor}",
                listing + "?limit=101",
                detail + "?limit=1",
                lineage,
            )
        ]

    assert page.next_cursor
    assert edges.next_cursor
    assert (
        page.items[0].id
        < ArtifactPage.model_validate_json(next_page.content).items[0].id
    )
    assert edges.items[0].input_name == "first"
    assert (
        LineagePage.model_validate_json(next_edges.content).items[0].input_name
        == "second"
    )
    assert (
        LineagePage.model_validate_json(downstream.content).items[0].artifact.id
        == "art_" + artifacts.report
    )
    assert all(response.status_code == 422 for response in invalid)
    assert PREVIEW not in next_page.text + next_edges.text + downstream.text


@pytest.mark.asyncio
async def test_detail_truncates_large_previews_and_refuses_oversized_metadata(
    database: Database, api_capture: Capture, artifacts: Artifacts
) -> None:
    await token(database, artifacts.namespace, transcripts=True)
    app = local_app(database, api_capture)
    detail = artifacts.paths[1]
    async with database.transaction() as writer:
        await writer.execute(
            update(artifact_version)
            .where(artifact_version.c.id == artifacts.report)
            .values(inline={"answer": "x" * (PREVIEW_MAX_BYTES + 1)})
        )
        await writer.execute(
            update(artifact_version)
            .where(artifact_version.c.id == artifacts.sources[0])
            .values(validation_result={"data": "y" * (METADATA_JSON_MAX_BYTES + 1)})
        )
    async with lifespan(app), browser_for(app) as browser:
        await redeem(browser, authorization())

        large = await browser.get(detail, headers=SAME_ORIGIN)
        refused = await browser.get(
            detail.replace(artifacts.report, artifacts.sources[0]), headers=SAME_ORIGIN
        )

    model = ArtifactDetail.model_validate_json(large.content)
    assert model.preview is None
    assert model.preview_source == "inline"
    assert model.preview_truncated
    assert not model.preview_redacted
    assert refused.status_code == 409
    assert refused.json()["error"]["details"]["reason"] == "read_projection_too_large"
    assert refused.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_oidc_and_cli_link_recheck_viewer_and_transcript_grants(
    database: Database,
    api_capture: Capture,
    artifacts: Artifacts,
    client: OidcClient,
    signer: RSAPrivateKey,
) -> None:
    directory = TeamDirectory()
    owner = await person(database, directory)
    await grant(database, directory, owner, artifacts.namespace)
    clock = AuthorityClock()
    transport = create_autospec(AsyncClient, instance=True)
    team = team_routes(
        ORIGIN,
        ASSETS,
        database,
        clock,
        replace(client, redirect_uri=ORIGIN + CALLBACK),
        transport,
    )
    app = create_application(
        team.authenticator,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        team=team,
        run_artifacts=RunArtifactsRoute(database, clock),
        artifact_detail=ArtifactDetailRoute(database),
        artifact_lineage=ArtifactLineageRoute(database, clock),
    )
    listing, detail, lineage = artifacts.paths
    async with lifespan(app), browser_for(app) as direct, browser_for(app) as linked:
        query = sign_in_query(await direct.get(LOGIN))
        transport.send.return_value = httpx.Response(
            200, json=issued(signer, query["nonce"])
        )
        login = await direct.get(
            CALLBACK, params={"state": query["state"], "code": CODE}
        )
        assert login.status_code == 303
        receipt = await direct.post(
            TOKENS, headers=mutation(direct), json={"purpose": "cli"}
        )
        cli = TokenReceipt.model_validate_json(receipt.content)
        await redeem(linked, authorization(cli.token))
        sessions = (direct, linked)
        change = update(directory.membership).where(
            directory.membership.c.owner_id == owner
        )

        initial = [
            await session.get(path, headers=SAME_ORIGIN)
            for session in sessions
            for path in (listing, lineage + "?direction=upstream")
        ]
        redacted = [
            await session.get(detail, headers=SAME_ORIGIN) for session in sessions
        ]
        async with database.transaction() as writer:
            await writer.execute(change.values(transcripts=True))
        visible = [
            await session.get(detail, headers=SAME_ORIGIN) for session in sessions
        ]
        async with database.transaction() as writer:
            await writer.execute(change.values(viewer=False))
        denied = [
            await session.get(path, headers=SAME_ORIGIN)
            for session in sessions
            for path in artifacts.paths
        ]
        revoked = await direct.delete(
            f"{TOKENS}/{cli.token_id}", headers=mutation(direct)
        )
        stale = await linked.get(detail, headers=SAME_ORIGIN)
        clock.moment += TEAM_SESSION_LIFETIME
        expired = await direct.get(detail, headers=SAME_ORIGIN)

    assert all(response.status_code == 200 for response in initial)
    for response in redacted:
        model = ArtifactDetail.model_validate_json(response.content)
        assert model.preview_redacted
        assert not model.preview_truncated
        assert model.preview is None
        assert model.preview_source is None
    for response in visible:
        model = ArtifactDetail.model_validate_json(response.content)
        assert not model.preview_redacted
        assert not model.preview_truncated
        assert model.preview_source == "inline"
        assert model.preview == {"answer": PREVIEW}
    assert all(response.status_code == 403 for response in denied)
    assert revoked.status_code == 204
    assert stale.status_code == expired.status_code == 401
    assert all(
        PREVIEW not in response.text
        for response in (*initial, *redacted, *denied, stale, expired)
    )
    assert PREVIEW not in str(api_capture.finish())


class SessionRead(DisconnectableEventPage):
    def scope(self) -> Scope:
        return {**super().scope(), "scheme": "https"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["disconnect", "cancel", "logout"])
async def test_interrupted_read_settles_authority_and_snapshot(
    database: Database, api_capture: Capture, artifacts: Artifacts, stop: str
) -> None:
    await token(database, artifacts.namespace, transcripts=True)
    app = local_app(database, api_capture)
    engine = database.reader_engine.sync_engine
    ledger = ConnectionLedger(database)
    entered, release = asyncio.Event(), asyncio.Event()
    target = "FROM artifact_version" if stop == "cancel" else "FROM api_token"

    def hold_read(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if target in statement:
            entered.set()
            await_(release.wait())

    async with lifespan(app), browser_for(app) as browser:
        await redeem(browser, authorization())
        call = SessionRead(
            artifacts.paths[1],
            headers=[
                (b"host", ORIGIN.removeprefix("https://").encode()),
                (b"sec-fetch-site", b"same-origin"),
                (b"cookie", f"{SESSION}={browser.cookies[SESSION]}".encode()),
            ],
            body_finished=True,
        )
        event.listen(engine, "before_cursor_execute", hold_read)

        pending = asyncio.create_task(call.run(app))
        try:
            async with asyncio.timeout(10):
                await entered.wait()
                if stop == "cancel":
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                else:
                    if stop == "logout":
                        logout = await browser.delete(LOGOUT, headers=mutation(browser))
                        assert logout.status_code == 204
                        release.set()
                    else:
                        call.dropped.set()
                    await pending
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            event.remove(engine, "before_cursor_execute", hold_read)

    if stop == "cancel":
        assert not call.messages
    else:
        assert call.status == (401 if stop == "logout" else 503)
    assert PREVIEW.encode() not in call.body
    assert ledger.outstanding == database.units_in_flight() == 0
