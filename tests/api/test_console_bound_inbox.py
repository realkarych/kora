from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import create_autospec

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import insert

from kora.api.application import create_application
from kora.api.artifact_routes import (
    ArtifactDetailRoute,
    ArtifactLineageRoute,
    RunArtifactsRoute,
)
from kora.api.bound_inbox import BoundInboxRoutes
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import CSRF, SESSION
from kora.api.exchange import ApiExchange
from kora.api.inbox import InboxRoutes
from kora.api.installed_worker import installed_worker_profile
from kora.api.routes import PROTECTED_ROUTES, ActiveCatalog, RouteName
from kora.api.team_routes import TeamRoutes, TokenReceipt
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import team_membership
from kora.db.team_authentication import TeamDirectory
from kora.models.artifacts import ArtifactPage
from kora.models.inbox import BoundInboxPage, BoundInboxReview
from kora.models.run_result import RunResult
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.protocols.inbox import InboxItem
from kora.standalone.team_authentication import team_routes
from tests.api.support import RequestIds, api_capture, lifespan
from tests.api.test_bound_inbox import pin_graph_account
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.db.seed import Seeder
from tests.engine.test_bound_approval import (
    BoundCase,
    make_spec,
    open_case_approval,
    seed_bound_case,
)
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, issued, signer
from tests.plugins.vcs.git_support import REPO, World, make_world
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    CODE,
    LOGIN,
    TOKENS,
    mutation,
    person,
    sign_in_query,
)

__all__ = ["api_capture", "client", "signer"]

PUBLIC = "/api/v1/namespaces/default/inbox/bound"
BOUND = "/console" + PUBLIC
MARKER = '<meta name="kora-bound-inbox" content="enabled" />'


async def unused_result(namespace: str, item: InboxItem) -> RunResult | None:
    raise AssertionError("A bound review must never read a v1 result.")


@dataclass(frozen=True)
class BoundConsole:
    database: Database
    clock: AuthorityClock
    run: BoundCase
    owner: str
    team: TeamRoutes
    routes: BoundInboxRoutes
    world: World
    capture: Capture
    prepare_login: Callable[[str], None]

    def application(
        self, routes: BoundInboxRoutes | None, *, v1: bool = True
    ) -> ApiExchange:
        inbox = InboxRoutes(
            self.team.console,
            self.run.scope.namespace_id,
            unused_result,
            self.run.identifiers,
            self.routes.limits,
        )
        return create_application(
            self.team.authenticator,
            self.capture.diagnostics,
            self.clock,
            RequestIds(),
            team=self.team,
            inbox=inbox if v1 else None,
            bound_inbox=routes,
        )

    @asynccontextmanager
    async def signed_in(self, app: ApiExchange) -> AsyncGenerator[AsyncClient]:
        async with (
            lifespan(app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url=ORIGIN, trust_env=False
            ) as browser,
        ):
            query = sign_in_query(await browser.get(LOGIN))
            self.prepare_login(query["nonce"])
            callback = await browser.get(
                CALLBACK, params={"state": query["state"], "code": CODE}
            )
            assert callback.status_code == 303, callback.text
            yield browser

    async def open_review(
        self, browser: AsyncClient, *, repo: str = REPO
    ) -> BoundInboxReview:
        spec = make_spec(
            self.run,
            self.world,
            repo=repo,
            wake_at=self.clock.now() + timedelta(minutes=5),
        )
        opened = await open_case_approval(self.database, self.run, spec)
        response = await browser.get(
            f"{BOUND}/{opened.approval_id}", headers=SAME_ORIGIN
        )
        assert response.status_code == 200, response.text
        return BoundInboxReview.model_validate_json(response.content)


@pytest_asyncio.fixture
async def bound_console(
    database: Database,
    api_capture: Capture,
    tmp_path: Path,
    client: OidcClient,
    signer: RSAPrivateKey,
) -> BoundConsole:
    case = await seed_bound_case(database)
    owner = await person(database, TeamDirectory())
    scope = case.scope
    clock = AuthorityClock()
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await writer.execute(
            insert(team_membership).values(
                owner_id=owner,
                namespace_id=scope.namespace_id,
                viewer=True,
                transcripts=True,
                approve=True,
                admin=False,
                operator=False,
                editor=False,
                **seed.stamps(),
            )
        )
        await pin_graph_account(writer, case)
    transport = create_autospec(AsyncClient, instance=True)

    def prepare_login(nonce: str) -> None:
        transport.send.return_value = Response(200, json=issued(signer, nonce))

    team = team_routes(
        ORIGIN,
        ConsoleAssets(b"<html><head></head></html>", {}),
        database,
        clock,
        replace(client, redirect_uri=ORIGIN + CALLBACK),
        transport,
    )
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    world = make_world(tmp_path, api_capture)
    routes = BoundInboxRoutes(
        database, clock, case.identifiers, profile.limits, world.provider, world.context
    )
    return BoundConsole(
        database, clock, case, owner, team, routes, world, api_capture, prepare_login
    )


async def issue_cli(browser: AsyncClient) -> TokenReceipt:
    response = await browser.post(
        TOKENS, headers=mutation(browser), json={"purpose": "cli"}
    )
    assert response.status_code == 201, response.text
    return TokenReceipt.model_validate_json(response.content)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["disabled", "no-reader", "no-context", "enabled"])
async def test_optional_catalog_and_html(
    bound_console: BoundConsole, mode: str
) -> None:
    routes = bound_console.routes
    if mode == "no-reader":
        routes = replace(routes, vcs=None)
    if mode == "no-context":
        routes = replace(routes, vcs_context=None)
    app = bound_console.application(
        None if mode == "disabled" else routes, v1=mode == "disabled"
    )
    framework = app.application
    assert isinstance(framework, FastAPI)
    item = bound_console.run.identifiers.new()

    async with bound_console.signed_in(app) as browser:
        pages = [
            await browser.get(path)
            for path in (
                "/console/session",
                f"/console/runs/default/{bound_console.run.run_id}",
            )
        ]
        listing = await browser.get(BOUND, headers=SAME_ORIGIN)
        answer = await browser.post(
            f"{BOUND}/{item}/respond", headers=mutation(browser), json={}
        )
    catalog = ActiveCatalog(framework)
    names = {route.name for route in catalog.routes}
    schema = framework.openapi()

    for page in pages:
        assert page.status_code == 200
        assert page.text.count(MARKER) == (0 if mode == "disabled" else 1)
        assert '<meta name="kora-auth-mode" content="oidc" />' in page.text
    if mode == "disabled":
        for path in (PUBLIC, BOUND):
            assert (
                catalog.match({"type": "http", "method": "GET", "path": path}) is None
            )
            assert (
                catalog.match(
                    {"type": "http", "method": "POST", "path": path + "/respond"}
                )
                is None
            )
    assert listing.status_code == (404 if mode == "disabled" else 200)
    assert answer.status_code == (422 if mode == "enabled" else 404)
    for route in (
        RouteName.CONSOLE_BOUND_INBOX,
        RouteName.CONSOLE_BOUND_REVIEW,
        RouteName.CONSOLE_BOUND_ANSWER,
    ):
        assert route not in PROTECTED_ROUTES
        assert route.value not in schema["paths"]
        assert (route in names) == (
            mode == "enabled"
            if route is RouteName.CONSOLE_BOUND_ANSWER
            else mode != "disabled"
        )


@pytest.mark.asyncio
async def test_oidc_console_advertises_and_serves_artifacts_and_bound_inbox_together(
    bound_console: BoundConsole,
) -> None:
    case = bound_console
    app = create_application(
        case.team.authenticator,
        case.capture.diagnostics,
        case.clock,
        RequestIds(),
        team=case.team,
        bound_inbox=case.routes,
        run_artifacts=RunArtifactsRoute(case.database, case.clock),
        artifact_detail=ArtifactDetailRoute(case.database),
        artifact_lineage=ArtifactLineageRoute(case.database, case.clock),
    )
    run = f"run_{case.run.run_id}"

    async with case.signed_in(app) as browser:
        pages = [
            await browser.get(path)
            for path in ("/console/session", f"/console/runs/default/{run}")
        ]
        inbox = await browser.get(BOUND, headers=SAME_ORIGIN)
        artifacts = await browser.get(
            f"/console/api/v1/namespaces/default/runs/{run}/artifacts",
            headers=SAME_ORIGIN,
        )

    for page in pages:
        assert page.status_code == 200
        assert page.text.count('<meta name="kora-auth-mode" content="oidc" />') == 1
        assert page.text.count('<meta name="kora-artifacts" content="enabled" />') == 1
        assert page.text.count(MARKER) == 1
    assert inbox.status_code == 200, inbox.text
    assert artifacts.status_code == 200, artifacts.text
    (artifact,) = ArtifactPage.model_validate_json(artifacts.content).items
    assert artifact.id == f"art_{case.run.artifact_id}"


@pytest.mark.asyncio
async def test_bound_literal_precedes_both_v1_item_routes(
    bound_console: BoundConsole,
) -> None:
    app = bound_console.application(bound_console.routes)
    framework = app.application
    assert isinstance(framework, FastAPI)
    catalog = ActiveCatalog(framework)
    order = [route.name for route in catalog.routes]
    async with bound_console.signed_in(app) as browser:
        cli = await issue_cli(browser)
        review = await bound_console.open_review(browser)
        bearer = {"authorization": f"Bearer {cli.token}"}

        for prefix, headers, expected, wildcard in (
            ("", bearer, RouteName.BOUND_INBOX, RouteName.REVIEW),
            (
                "/console",
                SAME_ORIGIN,
                RouteName.CONSOLE_BOUND_INBOX,
                RouteName.CONSOLE_REVIEW,
            ),
        ):
            path = prefix + PUBLIC
            match = catalog.match({"type": "http", "method": "GET", "path": path})
            listing = await browser.get(path, headers=headers)
            v1 = await browser.get(path.removesuffix("/bound"), headers=headers)
            v1_item = await browser.get(
                path.removesuffix("bound") + review.item.id, headers=headers
            )

            assert order.index(expected) < order.index(wildcard)
            assert match is not None
            assert match.name is expected
            assert listing.status_code == 200, listing.text
            assert BoundInboxPage.model_validate_json(listing.content).items == (
                review.item,
            )
            assert v1.json()["items"] == []
            assert v1_item.status_code == 409


@pytest.mark.asyncio
async def test_bound_console_rejects_conflicting_credentials_and_cross_origin(
    bound_console: BoundConsole,
) -> None:
    app = bound_console.application(bound_console.routes)
    async with bound_console.signed_in(app) as browser:
        cli = await issue_cli(browser)
        review = await bound_console.open_review(browser)
        detail = f"{BOUND}/{review.item.id}"
        body = {"decision": "approve", "revision": review.revision}
        headers = mutation(browser)
        denied: list[Response] = []

        for extra in (
            {"host": "other.invalid"},
            {"sec-fetch-site": "same-site"},
            {"authorization": "Bearer " + cli.token},
            {"origin": "https://other.invalid"},
        ):
            denied.extend(
                (
                    await browser.get(BOUND, headers=headers | extra),
                    await browser.get(detail, headers=headers | extra),
                    await browser.post(
                        detail + "/respond", headers=headers | extra, json=body
                    ),
                )
            )
        for missing in ("origin", "x-csrf-token", "sec-fetch-site"):
            denied.append(
                await browser.post(
                    detail + "/respond",
                    headers={k: v for k, v in headers.items() if k != missing},
                    json=body,
                )
            )
        forged = "a" * 64
        denied.append(
            await browser.post(
                detail + "/respond",
                headers=headers | {"x-csrf-token": forged},
                json=body,
            )
        )
        key = browser.cookies[SESSION]
        browser.cookies.clear()
        denied.append(
            await browser.post(
                detail + "/respond",
                headers=headers | {"cookie": f"{SESSION}={key}"},
                json=body,
            )
        )
        anonymous = await browser.get(BOUND, headers=SAME_ORIGIN)
        denied.append(
            await browser.post(
                detail + "/respond",
                headers=headers
                | {
                    "x-csrf-token": forged,
                    "cookie": f"{SESSION}={key}; {CSRF}={forged}",
                },
                json=body,
            )
        )

        assert anonymous.status_code == 401
        assert all(response.status_code == 403 for response in denied)
        assert all(
            response.headers["cache-control"] == "no-store" for response in denied
        )


@pytest.mark.asyncio
async def test_bound_console_requires_bounded_json(bound_console: BoundConsole) -> None:
    app = bound_console.application(bound_console.routes)
    async with bound_console.signed_in(app) as browser:
        review = await bound_console.open_review(browser)
        path = f"{BOUND}/{review.item.id}/respond"
        headers = mutation(browser)
        body = ('{"decision":"approve","revision":"' + review.revision + '"}').ljust(
            16384
        )

        wrong_type = await browser.post(path, headers=headers, content=body)
        headers["content-type"] = "application/json"
        oversized = await browser.post(path, headers=headers, content=body + " ")
        accepted = await browser.post(path, headers=headers, content=body)

        assert wrong_type.status_code == oversized.status_code == 422
        assert accepted.status_code == 200, accepted.text
        assert accepted.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_reject_mismatched_session_clock(bound_console: BoundConsole) -> None:
    mismatch = replace(bound_console.routes, clock=AuthorityClock())

    with pytest.raises(ValueError, match="team database and clock"):
        bound_console.application(mismatch)
