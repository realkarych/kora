import json
from dataclasses import replace
from datetime import timedelta
from http.cookies import SimpleCookie
from unittest.mock import create_autospec
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from httpx import AsyncClient
from sqlalchemy import insert, select, update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import CSRF, REDEMPTION, SESSION
from kora.api.run_event_route import RunEventRoute
from kora.api.run_result_route import RunResultRoute
from kora.api.team_routes import BINDING, TokenReceipt
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.team_authentication import TeamDirectory
from kora.models.console import LOGIN_LINK_PATH
from kora.models.run_result import RunResult
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_authentication import team_routes
from tests.api.support import RequestIds, api_capture, lifespan
from tests.api.test_console_sessions import (
    CURRENT_SESSION,
    LOGOUT,
    ORIGIN,
    SAFARI_NAVIGATION,
    SAME_ORIGIN,
)
from tests.api.test_run_result import CANARY, saved_result
from tests.db.closing import ConnectionLedger
from tests.db.seed import Seeder
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import (
    ISSUER,
    SUBJECT,
    client,
    issued,
    signer,
)
from tests.support.parity import FRONTEND_AUTH_OPERATIONS, schema_operations

__all__ = ["api_capture", "client", "signer"]

LOGIN = "/api/v1/auth/oidc/login"
CALLBACK = "/api/v1/auth/oidc/callback"
TOKENS = "/api/v1/auth/tokens"
SCHEMA = "/api/v1/openapi.json"
CODE = "local-code-canary"


def mutation(browser: AsyncClient) -> dict[str, str]:
    return {
        **SAME_ORIGIN,
        "origin": str(browser.base_url).rstrip("/"),
        "x-csrf-token": browser.cookies[CSRF],
    }


async def person(
    database: Database, directory: TeamDirectory, subject: str = SUBJECT
) -> str:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        owner = seed.new_id()
        await writer.execute(
            insert(directory.identity).values(
                id=owner, issuer=ISSUER, subject=subject, enabled=True, **seed.stamps()
            )
        )
    return owner


def sign_in_query(redirect: httpx.Response) -> dict[str, str]:
    assert redirect.status_code == 303
    return dict(parse_qsl(urlsplit(redirect.headers["location"]).query))


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["disabled", "expired", "logout"])
async def test_verified_sign_in_browser_uses_live_memberships_without_a_bearer_token(
    database: Database,
    directory: TeamDirectory,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    stop: str,
) -> None:
    ledger = ConnectionLedger(database)
    scope, saved = await saved_result(database)
    owner = await person(database, directory)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await writer.execute(
            insert(directory.membership).values(
                owner_id=owner,
                namespace_id=scope.namespace_id,
                viewer=True,
                operator=False,
                editor=False,
                admin=False,
                transcripts=False,
                approve=True,
                **seed.stamps(),
            )
        )
    clock = AuthorityClock()
    transport = create_autospec(AsyncClient, instance=True)
    team = team_routes(
        ORIGIN,
        ConsoleAssets(b"doc", {}),
        database,
        clock,
        replace(client, redirect_uri=ORIGIN + CALLBACK),
        transport,
    )
    sessions = team.console.sessions
    calls: list[tuple[str, str]] = []

    async def read(namespace_id: str, run_id: str) -> RunResult:
        calls.append((namespace_id, run_id))
        return saved

    app = create_application(
        team.authenticator,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
        run_result=RunResultRoute(database, read),
        team=team,
    )
    path = f"/console/api/v1/namespaces/default/runs/{saved.run_id}/result"

    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):
        redirect = await browser.get(LOGIN)
        query = sign_in_query(redirect)
        binding = browser.cookies[BINDING]
        tokens = issued(signer, query["nonce"])
        transport.send.return_value = httpx.Response(200, json=tokens)
        response = await browser.get(
            CALLBACK, params={"state": query["state"], "code": CODE}
        )
        cookies = SimpleCookie()
        for header in response.headers.get_list("set-cookie"):
            cookies.load(header)
        key, csrf = browser.cookies[SESSION], browser.cookies[CSRF]
        assert BINDING not in browser.cookies
        page = await browser.get(CURRENT_SESSION, headers=SAME_ORIGIN)
        initially = await browser.get(path, headers=SAME_ORIGIN)
        async with database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == owner)
                .values(transcripts=True)
            )
        granted = await browser.get(path, headers=SAME_ORIGIN)
        async with database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == owner)
                .values(viewer=False)
            )
        reduced = await browser.get(path, headers=SAME_ORIGIN)
        if stop == "disabled":
            async with database.transaction() as writer:
                await writer.execute(
                    update(directory.identity)
                    .where(directory.identity.c.id == owner)
                    .values(enabled=False)
                )
        elif stop == "expired":
            clock.moment += timedelta(minutes=15)
        else:
            refused = await browser.delete(LOGOUT, headers={"origin": ORIGIN})
            assert refused.status_code == 403
            logged_out = await browser.delete(
                LOGOUT, headers={"origin": ORIGIN, "x-csrf-token": csrf}
            )
            assert logged_out.status_code == 204
        ended = await browser.get(path, headers=SAME_ORIGIN)
        assert sessions.current(key) is None
    async with database.read_transaction() as reader:
        issued_tokens = (
            (await reader.execute(select(directory.token.c.id))).scalars().all()
        )
    diagnostics = json.dumps(api_capture.finish())

    assert query["redirect_uri"] == ORIGIN + CALLBACK
    assert query["code_challenge_method"] == "S256"
    assert (
        redirect.headers["cache-control"]
        == response.headers["cache-control"]
        == "no-store"
    )
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["location"] == "/console/session"
    assert response.status_code == 303
    assert cookies[SESSION]["max-age"] == "900"
    assert cookies[SESSION]["secure"]
    assert cookies[SESSION]["httponly"]
    assert cookies[SESSION]["samesite"].lower() == "strict"
    assert page.status_code == 200
    assert page.json()["owner"] == owner
    assert page.json()["approve"] is False
    assert page.json()["items"] == [{"name": "default", "transcripts": False}]
    assert initially.status_code == 403
    assert initially.json()["error"]["code"] == "API005"
    assert initially.json()["error"]["details"] == {}
    assert RunResult.model_validate_json(granted.content) == saved
    assert reduced.status_code == 404
    assert reduced.json()["error"]["code"] == "API001"
    assert reduced.json()["error"]["details"] == {}
    assert ended.status_code == 401
    assert calls == [(scope.namespace_id, scope.run_id)]
    assert CANARY not in initially.text + reduced.text + ended.text
    assert issued_tokens == []
    assert sessions.closed
    assert ledger.outstanding == 0
    for value in (
        binding,
        query["nonce"],
        query["state"],
        CODE,
        tokens["access_token"],
        tokens["id_token"],
        SUBJECT,
        ISSUER,
        key,
        csrf,
    ):
        assert value not in diagnostics


@pytest.mark.asyncio
async def test_only_a_direct_session_can_create_or_revoke_its_own_tokens(
    database: Database,
    directory: TeamDirectory,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
) -> None:
    owner = await person(database, directory)
    other = await person(database, directory, "second")
    clock = AuthorityClock()
    transport = create_autospec(AsyncClient, instance=True)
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

    async def sign_in(browser: AsyncClient, subject: str) -> None:
        query = sign_in_query(await browser.get(LOGIN))
        transport.send.return_value = httpx.Response(
            200, json=issued(signer, query["nonce"], {"sub": subject})
        )
        response = await browser.get(
            CALLBACK, params={"state": query["state"], "code": CODE}
        )
        assert response.status_code == 303

    async with (
        lifespan(app),
        AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
        AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as second,
    ):
        await sign_in(browser, SUBJECT)
        await sign_in(second, "second")
        direct = mutation(browser)
        first = await browser.post(TOKENS, headers=direct, json={"purpose": "cli"})
        independent = await browser.post(
            TOKENS, headers=direct, json={"purpose": "mcp"}
        )
        cli = TokenReceipt.model_validate_json(first.content)
        mcp = TokenReceipt.model_validate_json(independent.content)
        headers = {"authorization": "Bearer " + cli.token}
        path = TOKENS + "/" + cli.token_id
        foreign = await second.delete(path, headers=mutation(second))
        schema = await browser.get(SCHEMA, headers=headers)
        invalid = [
            await browser.post(TOKENS, headers=direct, json=body)
            for body in (
                {"purpose": "cli", "owner": other},
                {"purpose": "mcp", "expires_at": "never"},
                {"purpose": "worker"},
                {},
            )
        ]
        refused = [
            await browser.post(TOKENS, headers=h, json={"purpose": "mcp"})
            for h in (
                SAME_ORIGIN,
                direct | headers,
                direct | {"origin": "https://other.test"},
                direct | {"sec-fetch-site": "same-site"},
                direct | {"x-csrf-token": "0" * 64},
            )
        ]
        refused.append(await browser.delete(path, headers=SAME_ORIGIN))
        link = await browser.post(
            LOGIN_LINK_PATH, headers=headers, json={"destination": "session"}
        )
        rejected_logins = [
            await second.get(link.json()["url"], headers=navigation)
            for navigation in (
                SAFARI_NAVIGATION,
                REDEMPTION | {"sec-fetch-user": "?0"},
                REDEMPTION | {"purpose": "prefetch"},
                REDEMPTION | {"sec-purpose": "prerender"},
            )
        ]
        redeemed = await second.get(link.json()["url"], headers=REDEMPTION)
        refused.append(await second.delete(path, headers=mutation(second)))
        refused.append(await second.get(TOKENS, headers=SAME_ORIGIN))
        refused.append(
            await second.post(TOKENS, headers=mutation(second), json={"purpose": "cli"})
        )
        before = await second.get(CURRENT_SESSION, headers=SAME_ORIGIN)
        revoked = await browser.delete(path, headers=direct)
        repeated = await browser.delete(path, headers=direct)
        stale = await second.get(CURRENT_SESSION, headers=SAME_ORIGIN)
        cancelled = await browser.get(SCHEMA, headers=headers)
        active = await browser.get(
            SCHEMA, headers={"authorization": "Bearer " + mcp.token}
        )
        clock.moment += timedelta(minutes=15)
        expired = await browser.post(TOKENS, headers=direct, json={"purpose": "cli"})
        clock.moment += timedelta(hours=7, minutes=45)
        end = await browser.get(
            SCHEMA, headers={"authorization": "Bearer " + mcp.token}
        )
    async with database.read_transaction() as reader:
        owners = (
            (await reader.execute(select(directory.token.c.owner_id))).scalars().all()
        )
    diagnostics = json.dumps(api_capture.finish())

    assert first.status_code == independent.status_code == 201
    assert (
        first.headers["cache-control"]
        == independent.headers["cache-control"]
        == "no-store"
    )
    assert cli.token != mcp.token
    assert cli.token_id != mcp.token_id
    assert cli.purpose == "cli"
    assert mcp.purpose == "mcp"
    assert cli.expires_at == mcp.expires_at == clock.now()
    assert cli.token not in repr(cli)
    assert foreign.status_code == revoked.status_code == repeated.status_code == 204
    assert schema.status_code == active.status_code == 200
    assert schema_operations(schema.json()["paths"]) == FRONTEND_AUTH_OPERATIONS | {
        ("GET", "/healthz"),
        ("GET", CURRENT_SESSION),
        ("GET", LOGIN),
        ("GET", CALLBACK),
        ("GET", TOKENS),
        ("POST", TOKENS),
        ("DELETE", TOKENS + "/{}"),
    }
    assert all(response.status_code == 422 for response in invalid)
    assert all(response.status_code == 403 for response in refused)
    assert all(response.status_code == 403 for response in rejected_logins)
    assert all("set-cookie" not in response.headers for response in rejected_logins)
    assert redeemed.status_code == 303
    assert before.json()["owner"] == owner
    assert (
        stale.status_code
        == cancelled.status_code
        == expired.status_code
        == end.status_code
        == 401
    )
    assert owners == [owner, owner]
    for value in (cli.token, mcp.token, CODE, SUBJECT):
        assert (
            value
            not in diagnostics + schema.text + before.text + stale.text + cancelled.text
        )


@pytest.mark.asyncio
async def test_team_login_requires_exact_origin_a_bound_callback_and_enabled_owner(
    database: Database,
    directory: TeamDirectory,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
) -> None:
    owner = await person(database, directory)
    clock = AuthorityClock()
    transport = create_autospec(AsyncClient, instance=True)
    assets = ConsoleAssets(b"doc", {})
    team = team_routes(
        ORIGIN,
        assets,
        database,
        clock,
        replace(client, redirect_uri=ORIGIN + CALLBACK),
        transport,
    )
    app = create_application(
        team.authenticator, api_capture.diagnostics, clock, RequestIds(), team=team
    )
    async with (
        lifespan(app),
        AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
        AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as second,
    ):
        with pytest.raises(ValueError, match="callback"):
            team_routes(ORIGIN, assets, database, clock, client, transport)
        with pytest.raises(ValueError, match="explicit"):
            create_application(
                team.authenticator, api_capture.diagnostics, clock, RequestIds()
            )
        insecure = await browser.get(ORIGIN.replace("https:", "http:") + LOGIN)
        wrong = await browser.get(LOGIN, headers={"host": "external.test"})
        redirect = await browser.get(LOGIN)
        query = sign_in_query(redirect)
        transport.send.return_value = httpx.Response(
            200, json=issued(signer, query["nonce"])
        )
        callback = {"code": CODE, "state": query["state"]}
        unbound = await second.get(CALLBACK, params=callback)
        duplicate = await browser.get(
            CALLBACK, params={**callback, "code": [CODE, CODE]}
        )
        oversized = await browser.get(CALLBACK, params={**callback, "code": "x" * 8193})
        async with database.transaction() as writer:
            await writer.execute(
                update(directory.identity)
                .where(directory.identity.c.id == owner)
                .values(enabled=False)
            )
        disabled = await browser.get(CALLBACK, params=callback)
        async with database.transaction() as writer:
            await writer.execute(
                update(directory.identity)
                .where(directory.identity.c.id == owner)
                .values(enabled=True)
            )
        replay = await browser.get(CALLBACK, params=callback)
        unknown = sign_in_query(await browser.get(LOGIN))
        transport.send.return_value = httpx.Response(
            200,
            json=issued(signer, unknown["nonce"], {"sub": "unknown", "email": SUBJECT}),
        )
        unrelated = await browser.get(
            CALLBACK, params={"code": CODE, "state": unknown["state"]}
        )
        unavailable = sign_in_query(await browser.get(LOGIN))
        transport.send.return_value = httpx.Response(503)
        down = await browser.get(
            CALLBACK, params={"code": CODE, "state": unavailable["state"]}
        )
    diagnostics = json.dumps(api_capture.finish())

    assert insecure.status_code == wrong.status_code == 403
    assert all(
        result.status_code == 401
        for result in (unbound, duplicate, oversized, disabled, replay, unrelated)
    )
    assert down.status_code == 503
    assert transport.send.await_count == 3
    assert SESSION not in browser.cookies
    assert "set-cookie" not in insecure.headers
    assert "set-cookie" not in wrong.headers
    assert "HttpOnly" in redirect.headers["set-cookie"]
    assert "Secure" in redirect.headers["set-cookie"]
    assert "SameSite=lax" in redirect.headers["set-cookie"]
    assert "Max-Age=300" in redirect.headers["set-cookie"]
    assert CODE not in diagnostics
    assert SUBJECT not in diagnostics


@pytest.mark.asyncio
async def test_team_console_redirects_root_and_signals_oidc_auth_mode(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
) -> None:
    html = b"<!doctype html><html><head><title>kora</title></head><body></body></html>"
    clock = AuthorityClock()
    transport = create_autospec(AsyncClient, instance=True)
    team = team_routes(
        ORIGIN,
        ConsoleAssets(html, {}),
        database,
        clock,
        replace(client, redirect_uri=ORIGIN + CALLBACK),
        transport,
    )
    app = create_application(
        team.authenticator, api_capture.diagnostics, clock, RequestIds(), team=team
    )

    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):
        root = await browser.get("/")
        session_page = await browser.get("/console/session")
        wrong_host = await browser.get("/", headers={"host": "127.0.0.1:8481"})

    expected = (
        b"<!doctype html><html><head><title>kora</title>"
        b'<meta name="kora-auth-mode" content="oidc" />\n  </head><body></body></html>'
    )
    assert root.status_code == 303
    assert root.headers["location"] == "/console/session"
    assert root.headers["cache-control"] == "no-store"
    assert root.headers["content-security-policy"].endswith("form-action 'none'")
    assert session_page.status_code == 200
    assert session_page.content == expected
    assert session_page.headers["cache-control"] == "no-store"
    assert session_page.headers["content-security-policy"].endswith(
        "form-action 'none'"
    )
    assert wrong_host.status_code == 403
