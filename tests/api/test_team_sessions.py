from dataclasses import replace
from datetime import timedelta

import httpx
import pytest

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION
from kora.api.console_sessions import CAPACITY, BrowserIdentity, ConsoleSessions
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.team_authentication import TeamDirectory
from kora.models.console import LOGIN_LINK_PATH
from kora.plugins.authentication.team_credentials import TeamCredentials
from kora.standalone.console import InstalledConsole
from tests.api.support import RequestIds, api_capture, lifespan
from tests.api.test_console_sessions import (
    CURRENT_SESSION,
    HTTP_ORIGIN,
    ORIGIN,
    SAME_ORIGIN,
)
from tests.db.seed import START, Seeder
from tests.plugins.authentication.support import AuthorityClock, seed_case
from tests.plugins.authentication.team import LocalTeamAuthenticator, membership

__all__ = ["api_capture"]


def test_browser_session_has_a_distinct_identity_and_a_fixed_expiry() -> None:
    clock = AuthorityClock()
    sessions = ConsoleSessions(clock)
    owner = "1" * 26

    first, second = sessions.start_team(owner), sessions.start_team(owner)
    assert first is not None
    assert second is not None
    key, original = first
    clock.moment = START + timedelta(minutes=15, microseconds=-1)
    active = sessions.current(key)
    clock.moment += timedelta(microseconds=1)
    expired = sessions.current(key)

    assert active is original
    assert expired is None
    assert key not in sessions.sessions
    assert isinstance(original.credential, BrowserIdentity)
    assert original.credential.owner == owner
    assert original.credential.token_id != second[1].credential.token_id
    assert key != second[0]
    assert original.csrf != second[1].csrf
    assert original.page_tag != second[1].page_tag
    assert original.csrf not in repr(original)
    assert key not in repr(original)


def test_team_sessions_respect_capacity_and_shutdown() -> None:
    clock = AuthorityClock()
    sessions = ConsoleSessions(clock)
    owner = "1" * 26
    for _ in range(CAPACITY):
        assert sessions.start_team(owner) is not None

    full = sessions.start_team(owner)
    clock.moment += timedelta(minutes=15)
    fresh = sessions.start_team(owner)
    sessions.close()
    closed = sessions.start_team(owner)

    assert full is None
    assert fresh is not None
    assert sessions.current(fresh[0]) is None
    assert closed is None
    assert sessions.sessions == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [HTTP_ORIGIN, None])
async def test_team_console_refuses_loopback_http(
    database: Database, origin: str | None
) -> None:
    auth = LocalTeamAuthenticator(database)
    browser = TeamCredentials(database, TeamDirectory()).authenticate_browser
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
    routes = console.routes(database, AuthorityClock(), auth)

    with pytest.raises(ValueError, match="HTTPS"):
        replace(routes, origin=origin, authenticate_browser=browser)

    assert not routes.sessions.sessions


@pytest.mark.asyncio
async def test_session_page_shows_only_readable_team_namespaces_and_current_flags(
    database: Database, api_capture: Capture
) -> None:
    case = await seed_case(database, "visible")
    visible = case.principal.namespaces[0].namespace_id
    async with database.transaction() as writer:
        hidden = await Seeder(writer).namespace("hidden")
    auth = LocalTeamAuthenticator(database)
    owner = case.principal.owner
    auth.memberships[owner] = (
        membership(hidden, operator=True, admin=True, transcripts=True),
        membership(visible, viewer=True, approve=True),
    )
    clock = AuthorityClock()
    routes = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {})).routes(
        database, clock, auth
    )
    app = create_application(
        auth, api_capture.diagnostics, clock, RequestIds(), console=routes
    )
    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as client,
    ):
        link = await client.post(
            LOGIN_LINK_PATH,
            json={"destination": "session"},
            headers={"authorization": str(case.request.authorization)},
        )
        login = await client.get(link.json()["url"], headers=REDEMPTION)

        first = await client.get(CURRENT_SESSION, headers=SAME_ORIGIN)
        auth.memberships[owner] = (membership(visible, viewer=True, transcripts=True),)
        changed = await client.get(CURRENT_SESSION, headers=SAME_ORIGIN)
        auth.memberships[owner] = ()
        removed = await client.get(CURRENT_SESSION, headers=SAME_ORIGIN)

    assert login.status_code == 303
    assert first.status_code == changed.status_code == removed.status_code == 200
    assert first.json()["items"] == [{"name": "visible", "transcripts": False}]
    assert first.json()["approve"] is False
    assert first.json()["platform"] is False
    assert changed.json()["items"] == [{"name": "visible", "transcripts": True}]
    assert removed.json()["items"] == []
    assert routes.start_team_session(owner) is None
