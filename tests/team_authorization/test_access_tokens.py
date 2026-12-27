import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import CSRF, SESSION
from kora.api.team_routes import TokenReceipt
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.team_authentication import TeamDirectory
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.protocols.identity import instant_wire
from kora.standalone.team_authentication import team_routes
from tests.api.support import RequestIds, api_capture, lifespan
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.db.closing import ConnectionLedger
from tests.db.seed import Seeder
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    TOKENS,
    mutation,
    person,
)

__all__ = ["api_capture", "client", "signer"]


@asynccontextmanager
async def direct_browser(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    clock: AuthorityClock,
    owner: str,
) -> AsyncGenerator[AsyncClient]:
    async with AsyncClient(trust_env=False) as transport:
        team = team_routes(
            ORIGIN,
            ConsoleAssets(b"doc", {}),
            database,
            clock,
            replace(client, redirect_uri=ORIGIN + CALLBACK),
            transport,
        )
        app = create_application(
            team.authenticator, api_capture.diagnostics, clock, RequestIds(), team=team
        )
        session = team.console.sessions.start_team(owner)
        assert session is not None
        key, identity = session
        async with (
            lifespan(app),
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url=ORIGIN,
                trust_env=False,
                cookies={SESSION: key, CSRF: identity.csrf},
            ) as browser,
        ):
            yield browser


@pytest.mark.asyncio
async def test_list_only_active_metadata_for_the_direct_owner(
    database: Database,
    directory: TeamDirectory,
    api_capture: Capture,
    client: OidcClient,
) -> None:
    ledger = ConnectionLedger(database)
    clock = AuthorityClock()
    owner = await person(database, directory)
    other = await person(database, directory, "other")
    async with direct_browser(database, api_capture, client, clock, owner) as browser:
        headers = mutation(browser)
        receipts: list[TokenReceipt] = []
        for purpose in ("cli", "mcp", "cli"):
            response = await browser.post(
                TOKENS, headers=headers, json={"purpose": purpose}
            )
            receipts.append(TokenReceipt.model_validate_json(response.content))
        active, revoked, expired = receipts
        await browser.delete(f"{TOKENS}/{revoked.token_id}", headers=headers)
        async with database.transaction() as writer:
            await writer.execute(
                update(directory.token)
                .where(directory.token.c.id == expired.token_id)
                .values(
                    created_at=clock.now() - timedelta(hours=8),
                    expires_at=clock.now(),
                )
            )
            seed = Seeder(writer)
            await writer.execute(
                insert(directory.token).values(
                    id=seed.new_id(),
                    owner_id=other,
                    purpose="mcp",
                    digest="a" * 64,
                    expires_at=active.expires_at,
                    **seed.stamps(),
                )
            )

        listing = await browser.get(TOKENS, headers=SAME_ORIGIN)
        refused = [
            await browser.get(TOKENS, headers=h)
            for h in (
                {},
                {"sec-fetch-site": "same-site"},
                SAME_ORIGIN | {"origin": "https://elsewhere.test"},
                SAME_ORIGIN | {"authorization": "Bearer " + active.token},
            )
        ]
        invalid = [
            await browser.get(TOKENS + query, headers=SAME_ORIGIN)
            for query in (
                "?owner=" + other,
                "?cursor=invalid",
                "?cursor=" + "Z" * 26,
                "?cursor=" + active.token_id + "&cursor=" + active.token_id,
            )
        ]
        body = await browser.request("GET", TOKENS, headers=SAME_ORIGIN, content=b"x")
        async with database.transaction() as writer:
            await writer.execute(
                update(directory.identity)
                .where(directory.identity.c.id == owner)
                .values(enabled=False)
            )
        disabled = await browser.get(TOKENS, headers=SAME_ORIGIN)
        browser.cookies.clear()
        anonymous = await browser.get(TOKENS, headers=SAME_ORIGIN)
    diagnostics = json.dumps(api_capture.finish())

    assert listing.status_code == 200
    assert listing.headers["cache-control"] == "no-store"
    assert listing.json() == {
        "items": [
            {
                "token_id": active.token_id,
                "purpose": "cli",
                "created_at": instant_wire(clock.now()),
                "expires_at": instant_wire(active.expires_at),
            }
        ],
        "next_cursor": None,
    }
    assert anonymous.status_code == disabled.status_code == 401
    assert all(response.status_code == 403 for response in refused)
    assert all(response.status_code == 422 for response in [*invalid, body])
    for receipt in receipts:
        assert receipt.token not in diagnostics + listing.text
        assert (
            sha256(receipt.token.encode()).hexdigest() not in diagnostics + listing.text
        )
    assert ledger.outstanding == 0


@pytest.mark.asyncio
async def test_page_survives_revocation_of_the_cursor_and_checks_session_expiry(
    database: Database,
    directory: TeamDirectory,
    api_capture: Capture,
    client: OidcClient,
) -> None:
    owner = await person(database, directory)
    clock = AuthorityClock()
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ids = sorted((seed.new_id() for _ in range(101)), reverse=True)
        await writer.execute(
            insert(directory.token),
            [
                dict(
                    id=token_id,
                    owner_id=owner,
                    purpose="mcp",
                    digest=sha256(token_id.encode()).hexdigest(),
                    expires_at=clock.now() + timedelta(hours=8),
                    **seed.stamps(),
                )
                for token_id in ids
            ],
        )

    async with direct_browser(database, api_capture, client, clock, owner) as browser:
        first = await browser.get(TOKENS, headers=SAME_ORIGIN)
        cursor = first.json()["next_cursor"]
        revoked = await browser.delete(f"{TOKENS}/{cursor}", headers=mutation(browser))
        second = await browser.get(
            TOKENS, params={"cursor": cursor}, headers=SAME_ORIGIN
        )
        clock.moment += timedelta(minutes=15)
        expired = await browser.get(TOKENS, headers=SAME_ORIGIN)

    assert [item["token_id"] for item in first.json()["items"]] == ids[:100]
    assert cursor == ids[99]
    assert revoked.status_code == 204
    assert [item["token_id"] for item in second.json()["items"]] == ids[100:]
    assert second.json()["next_cursor"] is None
    assert expired.status_code == 401
