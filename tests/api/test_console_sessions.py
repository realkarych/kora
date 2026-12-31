import asyncio
import socket
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from http.cookies import SimpleCookie
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI
from sqlalchemy import Connection, update
from sqlalchemy import event as sql_events
from sqlalchemy.util import await_
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import (
    CSRF,
    REDEMPTION,
    SESSION,
    ConsoleRoutes,
    auth_mode_document,
)
from kora.api.console_sessions import (
    CAPACITY,
    SESSION_LIFETIME,
    ConsoleSessions,
    Credential,
)
from kora.api.graph_deployment_limits import MAX_REQUEST_BYTES
from kora.api.run_event_route import RunEventRoute
from kora.conformance.capture import Capture
from kora.db.connection import Database, DatabaseSettings
from kora.db.tables import api_token, event
from kora.db.tokens import REVOKED
from kora.ir.json import parse_json_object
from kora.models.console import LOGIN_LINK_PATH, LoginSelection, SessionSelection
from kora.models.run_events import RunEventPage
from kora.observability import ProcessDiagnostics
from kora.plugins.authentication.static_token import (
    StaticTokenAuthenticator,
    credential_digest,
)
from kora.protocols.authentication import RequestInfo
from tests.api.support import RequestIds, api_capture
from tests.client.support import ReadyServer, write_tls_material
from tests.db.closing import ConnectionLedger, WriterCutoffLoop, until
from tests.db.seed import Seeder
from tests.db.test_run_event_reads import SYSTEM, USER, seed_event, seed_run
from tests.plugins.authentication.support import AuthorityClock
from tests.support.parity import (
    FRONTEND_AUTH_OPERATIONS,
    schema_operations,
    uncovered_operations,
)

__all__ = ["api_capture"]

ORIGIN = "https://127.0.0.1:8480"
HTTP_ORIGIN = "http://127.0.0.1:8480"
SAFARI_NAVIGATION = {
    "sec-fetch-site": "none",
    "sec-fetch-mode": "navigate",
    "sec-fetch-dest": "document",
}
LOGOUT = "/api/v1/auth/session"
CURRENT_SESSION = "/api/v1/auth/current-session"
VIEWER_CREDENTIAL = "private-console-personal-credential"
AUTHORIZATION = {"authorization": "Bearer " + VIEWER_CREDENTIAL}
SAME_ORIGIN = {"sec-fetch-site": "same-origin"}
SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"


@dataclass
class ConsoleExercise:
    client: httpx.AsyncClient
    app: ASGIApp
    catalog: dict[str, object]
    selection: LoginSelection
    alternate_run: str
    clock: AuthorityClock
    token_id: str
    first: str

    @property
    def canonical_path(self) -> str:
        return f"/api/v1/namespaces/default/runs/{self.selection.run_id}/events"

    async def issue(self) -> str:
        response = await self.client.post(
            LOGIN_LINK_PATH, json=self.selection.model_dump(), headers=AUTHORIZATION
        )
        assert response.status_code == 201
        assert response.headers["cache-control"] == "no-store"
        value: object = response.json()["url"]
        assert isinstance(value, str)
        assert value.startswith(str(self.client.base_url).rstrip("/") + LOGOUT + "/")
        return value

    async def redeem(self, url: str) -> httpx.Response:
        return await self.client.get(url, headers=REDEMPTION)


@asynccontextmanager
async def console_exercise(
    database: Database, diagnostics: ProcessDiagnostics, origin: str = ORIGIN
) -> AsyncGenerator[ConsoleExercise]:
    async with database.transaction() as connection:
        scope = await seed_run(connection)
        await seed_event(connection, scope, SYSTEM, 16)
        last = await seed_event(connection, scope, USER, 16, event_id="7" + "Z" * 25)
        alternate = await seed_run(connection, "foreign")
        seed = Seeder(connection)
        graph = await seed.graph(scope.namespace_id, "alternate")
        version = await seed.graph_version(graph)
        other_run = await seed.run(scope.namespace_id, graph, version)
        token_id = await seed.token(sha256(VIEWER_CREDENTIAL.encode()).hexdigest())
        await connection.execute(
            update(api_token)
            .where(api_token.c.id == token_id)
            .values(
                namespaces=[{"namespace_id": scope.namespace_id, "transcripts": False}]
            )
        )
    assert alternate.namespace_id != scope.namespace_id
    clock = AuthorityClock()
    authenticator = StaticTokenAuthenticator({}, database)
    events = RunEventRoute(database, clock)
    routes = ConsoleRoutes(
        origin,
        ConsoleAssets(b"document", {"assets/local.js": ("text/javascript", b"asset")}),
        ConsoleSessions(clock),
        credential_digest,
        authenticator.authenticate_digest,
        database,
    )
    app = create_application(
        authenticator,
        diagnostics,
        clock,
        RequestIds(),
        run_events=events,
        console=routes,
    )
    framework = app.application
    assert isinstance(framework, FastAPI)
    paths: dict[str, object] = framework.openapi()["paths"]
    async with (
        framework.router.lifespan_context(framework),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin, trust_env=False
        ) as client,
    ):
        yield ConsoleExercise(
            client,
            app,
            paths,
            LoginSelection(namespace="default", run_id="run_" + scope.run_id),
            "run_" + other_run,
            clock,
            token_id,
            "event_" + last,
        )
    assert routes.sessions.closed
    assert not routes.sessions.sessions
    assert not routes.sessions.reserved
    assert not routes.sessions.links


@pytest_asyncio.fixture
async def console(
    database: Database, api_capture: Capture
) -> AsyncGenerator[ConsoleExercise]:
    async with console_exercise(database, api_capture.diagnostics) as exercise:
        yield exercise


@pytest.mark.asyncio
async def test_session_login_allows_only_a_fixed_document(
    console: ConsoleExercise,
) -> None:
    target = {"destination": "session"}
    mixed = {**target, **console.selection.model_dump()}
    invalid = [
        {},
        {"destination": None},
        {"destination": "/"},
        {"namespace": "default"},
        {"run_id": console.selection.run_id},
        mixed,
        {**target, "next": "/"},
    ]

    for value in invalid:
        refused = await console.client.post(
            LOGIN_LINK_PATH, json=value, headers=AUTHORIZATION
        )
        assert refused.json()["error"]["code"] == "API003"
    issued = await console.client.post(
        LOGIN_LINK_PATH, json=target, headers=AUTHORIZATION
    )
    assert issued.status_code == 201
    url = issued.json()["url"]
    redeemed = await console.redeem(url)
    replay = await console.redeem(url)
    document = await console.client.get("/console/session")
    alias = await console.client.get("/console/%73ession")
    wrong_host = await console.client.get(
        "/console/session", headers={"host": "127.0.0.1:8481"}
    )

    assert redeemed.status_code == 303
    assert redeemed.headers["location"] == "/console/session"
    assert replay.status_code == 401
    assert document.content == b"document"
    assert document.headers["cache-control"] == "no-store"
    assert document.headers["content-security-policy"].endswith("form-action 'none'")
    assert alias.status_code == 404
    assert wrong_host.status_code == 403
    methods = parse_json_object(console.catalog[LOGIN_LINK_PATH])
    spec = parse_json_object(methods["post"])
    schema = parse_json_object(spec["requestBody"])
    content = parse_json_object(schema["content"])
    media = parse_json_object(content["application/json"])
    assert media["schema"] == {
        "oneOf": [
            LoginSelection.model_json_schema(),
            SessionSelection.model_json_schema(),
        ]
    }


@pytest.mark.asyncio
async def test_console_login_link_enforces_raw_body_bound(
    console: ConsoleExercise,
) -> None:
    exact = console.selection.model_dump_json().encode().ljust(1024, b" ")
    headers = {**AUTHORIZATION, "content-type": "application/json"}

    accepted = await console.client.post(
        LOGIN_LINK_PATH, content=exact, headers=headers
    )
    refused = await console.client.post(
        LOGIN_LINK_PATH, content=exact + b" ", headers=headers
    )

    assert accepted.status_code == 201
    assert refused.json()["error"]["code"] == "API003"


@pytest.mark.asyncio
async def test_console_link_redeems_once_and_expires_at_sixty_seconds(
    console: ConsoleExercise,
) -> None:
    expired = await console.issue()
    console.clock.moment += timedelta(seconds=60)
    fresh = await console.issue()
    denied_metadata = {**REDEMPTION, "sec-fetch-site": "same-site"}
    rejected = await console.client.get(fresh, headers=denied_metadata)

    late = await console.redeem(expired)
    duplicate = await asyncio.gather(console.redeem(fresh), console.redeem(fresh))

    assert rejected.status_code == 403
    assert late.status_code == 401
    assert sorted(response.status_code for response in duplicate) == [303, 401]
    [redirect] = [response for response in duplicate if response.is_redirect]
    cookies = redirect.headers.get_list("set-cookie")
    assert (
        redirect.headers["location"]
        == "/console/runs/default/" + console.selection.run_id
    )
    assert redirect.headers["referrer-policy"] == "no-referrer"
    assert len(cookies) == 2
    assert all(
        "Secure" in cookie and "Path=/" in cookie and "SameSite=strict" in cookie
        for cookie in cookies
    )
    assert [
        cookie.startswith(SESSION + "=") for cookie in cookies if "HttpOnly" in cookie
    ] == [True]


@pytest.fixture
def personal_routes(database: Database) -> ConsoleRoutes:
    auth = StaticTokenAuthenticator({}, database)
    return ConsoleRoutes(
        HTTP_ORIGIN,
        ConsoleAssets(b"doc", {}),
        ConsoleSessions(AuthorityClock()),
        credential_digest,
        auth.authenticate_digest,
        database,
    )


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:8480",
        "http://127.0.0.2:8480",
        "http://[::1]:8480",
        "http://127.0.0.1",
        "http://127.0.0.1:0",
        "http://127.0.0.1:08480",
        "http://127.0.0.1:65536",
        HTTP_ORIGIN + "/",
        HTTP_ORIGIN + "\n",
        HTTP_ORIGIN + "@example.org",
    ],
)
def test_personal_console_rejects_noncanonical_http_origins(
    personal_routes: ConsoleRoutes, origin: str
) -> None:
    rejection = pytest.raises(ValueError, match="loopback")

    with rejection as error:
        replace(personal_routes, origin=origin)

    assert origin not in str(error.value)


@pytest.mark.parametrize(
    ("origin", "valid"),
    [
        ("https://127.0.0.1", True),
        ("https://127.0.0.1:65535", True),
        ("https://127.0.0.1:65536", False),
    ],
)
def test_loopback_https_port_range(
    personal_routes: ConsoleRoutes, origin: str, valid: bool
) -> None:
    routes = replace(personal_routes, origin=origin)

    loopback = routes.loopback_https

    assert loopback is valid


def test_same_origin_requires_a_matching_listener_without_an_origin_header(
    personal_routes: ConsoleRoutes,
) -> None:
    request = Request(
        {
            "type": "http",
            "server": ("127.0.0.1", 8481),
            "headers": [(b"sec-fetch-site", b"same-origin")],
        }
    )

    accepted = personal_routes.same_origin(request)

    assert not accepted


@pytest.mark.asyncio
async def test_personal_https_requires_user_activation(
    console: ConsoleExercise,
) -> None:
    link = await console.issue()

    refused = await console.client.get(link, headers=SAFARI_NAVIGATION)
    login = await console.redeem(link)

    assert refused.status_code == 403
    assert "set-cookie" not in refused.headers
    assert login.status_code == 303


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "navigation"), [(HTTP_ORIGIN, SAFARI_NAVIGATION), (ORIGIN, REDEMPTION)]
)
async def test_personal_loopback_redeems_direct_navigation_only_once(
    database: Database, api_capture: Capture, origin: str, navigation: dict[str, str]
) -> None:
    async with console_exercise(database, api_capture.diagnostics, origin) as console:
        link = await console.issue()
        invalid = [
            {key: value for key, value in navigation.items() if key != missing}
            for missing in SAFARI_NAVIGATION
        ]
        invalid.extend(
            navigation | extra
            for extra in (
                {"sec-fetch-site": "same-origin"},
                {"sec-fetch-site": "cross-site"},
                {"sec-fetch-mode": "no-cors"},
                {"sec-fetch-dest": "iframe"},
                {"sec-fetch-user": "?0"},
                {"sec-fetch-user": ""},
                {"sec-fetch-user": "1"},
            )
        )
        invalid.extend(
            headers | {name: purpose}
            for headers in (SAFARI_NAVIGATION, REDEMPTION)
            for name in ("purpose", "sec-purpose")
            for purpose in ("prefetch", "prerender", "")
        )

        refused = [await console.client.get(link, headers=item) for item in invalid]
        duplicate = await console.client.get(
            link, headers=[*REDEMPTION.items(), ("sec-fetch-user", "?1")]
        )
        login = await console.client.get(link, headers=navigation)
        replay = await console.client.get(link, headers=navigation)
        page = await console.client.get(CURRENT_SESSION, headers=SAME_ORIGIN)

        assert all(r.status_code == 403 for r in [*refused, duplicate])
        assert all("set-cookie" not in r.headers for r in [*refused, duplicate, replay])
        assert login.status_code == 303
        assert replay.status_code == 401
        assert page.status_code == 200
        assert all(
            ("Secure" in value) == (origin == ORIGIN)
            for value in login.headers.get_list("set-cookie")
        )


@pytest.mark.asyncio
async def test_personal_http_login_checks_navigation_and_sets_local_cookies(
    database: Database, api_capture: Capture
) -> None:
    async with console_exercise(
        database, api_capture.diagnostics, HTTP_ORIGIN
    ) as console:
        link = await console.issue()
        invalid = [
            REDEMPTION | extra
            for extra in (
                {"sec-fetch-site": "same-site"},
                {"host": "127.0.0.1:8481"},
                {"host": "localhost:8480"},
            )
        ]

        refused = [await console.client.get(link, headers=item) for item in invalid]
        wrong_scheme = await console.redeem(link.replace("http:", "https:"))
        login = await console.redeem(link)
        replay = await console.redeem(link)
        document = await console.client.get(login.headers["location"])
        page = await console.client.get(CURRENT_SESSION, headers=SAME_ORIGIN)

        assert all(r.status_code == 403 for r in [*refused, wrong_scheme])
        assert all(
            "set-cookie" not in r.headers for r in [*refused, wrong_scheme, replay]
        )
        assert login.status_code == 303
        assert replay.status_code == 401
        assert document.status_code == page.status_code == 200
        assert "frame-ancestors 'none'" in document.headers["content-security-policy"]
        assert all(
            r.headers["cache-control"] == "no-store"
            for r in [*refused, wrong_scheme, login, replay, document, page]
        )
        cookies = SimpleCookie()
        for header in login.headers.get_list("set-cookie"):
            cookies.load(header)
        assert set(cookies) == {"kora_session", "kora_csrf"}
        assert cookies["kora_session"]["httponly"]
        assert not cookies["kora_csrf"]["httponly"]
        for cookie in cookies.values():
            assert cookie["path"] == "/"
            assert not cookie["secure"]
            assert not cookie["domain"]
            assert cookie["samesite"].lower() == "lax"
            assert cookie["max-age"] == str(int(SESSION_LIFETIME.total_seconds()))


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [HTTP_ORIGIN, ORIGIN])
async def test_console_events_reject_authorization_with_a_live_session(
    database: Database, api_capture: Capture, origin: str
) -> None:
    async with console_exercise(database, api_capture.diagnostics, origin) as console:
        await console.redeem(await console.issue())
        path = "/console" + console.canonical_path

        accepted = await console.client.get(path, headers=SAME_ORIGIN)
        mixed = await console.client.get(path, headers=SAME_ORIGIN | AUTHORIZATION)
        empty = await console.client.get(
            path, headers=SAME_ORIGIN | {"authorization": ""}
        )

        assert accepted.status_code == 200
        assert mixed.status_code == empty.status_code == 403
        for response in (accepted, mixed, empty):
            assert response.headers.get_list("cache-control") == ["no-store"]


@pytest.mark.asyncio
async def test_console_redemption_rechecks_and_consumes_original_credential(
    console: ConsoleExercise, database: Database
) -> None:
    login = await console.issue()
    async with database.transaction() as connection:
        await connection.execute(
            update(api_token)
            .where(api_token.c.id == console.token_id)
            .values(expires_at=REVOKED)
        )

    refused = await console.redeem(login)
    async with database.transaction() as connection:
        await connection.execute(
            update(api_token)
            .where(api_token.c.id == console.token_id)
            .values(expires_at=None)
        )
    replay = await console.redeem(login)
    fresh = await console.redeem(await console.issue())

    assert refused.json()["error"]["code"] == "API009"
    assert replay.json()["error"]["code"] == "API009"
    assert not refused.headers.get_list("set-cookie")
    assert not replay.headers.get_list("set-cookie")
    assert fresh.status_code == 303


@pytest.mark.asyncio
async def test_console_redemption_refuses_incomplete_body_without_reservation(
    console: ConsoleExercise,
) -> None:
    link = await console.issue()

    async def incomplete_body() -> AsyncGenerator[bytes]:
        await asyncio.Future[None]()
        yield b"body"

    async with asyncio.timeout(10):
        refused = await console.client.request(
            "GET",
            link,
            headers={**REDEMPTION, "content-length": "4"},
            content=incomplete_body(),
        )
        redeemed = await console.redeem(link)

    assert refused.json()["error"]["code"] == "API003"
    assert redeemed.status_code == 303


@pytest.mark.asyncio
async def test_console_redemption_cancels_during_current_token_read(
    console: ConsoleExercise, database: Database
) -> None:
    login = await console.issue()
    entered, release = asyncio.Event(), asyncio.Event()
    engine = database.reader_engine.sync_engine
    ledger = ConnectionLedger(database)

    def hold_read(
        _connection: Connection, _cursor: object, statement: str, *_unused: object
    ) -> None:
        if "FROM api_token" in statement and "api_token.digest" in statement:
            entered.set()
            await_(release.wait())

    sql_events.listen(engine, "before_cursor_execute", hold_read)
    pending = asyncio.create_task(console.redeem(login))
    try:
        async with asyncio.timeout(10):
            await entered.wait()
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        sql_events.remove(engine, "before_cursor_execute", hold_read)
    replay = await console.redeem(login)

    assert replay.json()["error"]["code"] == "API009"
    assert not console.client.cookies
    assert ledger.outstanding == 0


@asynccontextmanager
async def native_console_listener(
    app: ASGIApp, directory: Path
) -> AsyncGenerator[tuple[int, ssl.SSLContext]]:
    tls = write_tls_material(directory)
    trust = ssl.create_default_context(cafile=str(tls.authority))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        server = ReadyServer(
            uvicorn.Config(
                app,
                log_config=None,
                access_log=False,
                interface="asgi3",
                http="h11",
                lifespan="off",
                ssl_certfile=str(tls.certificate),
                ssl_keyfile=str(tls.key),
            )
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            await asyncio.wait_for(server.ready.wait(), 10)
            yield listener.getsockname()[1], trust
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "surface", ["link", "events", "oversized-events", "session", "names"]
)
async def test_console_h11_disconnect_releases_pending_current_authority(
    console: ConsoleExercise, database: Database, tmp_path: Path, surface: str
) -> None:
    login = await console.issue()
    headers = {"host": "127.0.0.1:8480", **REDEMPTION}
    path = httpx.URL(login).raw_path.decode("ascii")
    oversized = surface == "oversized-events"
    if surface != "link":
        assert (await console.redeem(login)).status_code == 303
        path = (
            CURRENT_SESSION
            if surface in ("session", "names")
            else "/console" + console.canonical_path
        )
        headers = {
            "host": "127.0.0.1:8480",
            "cookie": f"{SESSION}={console.client.cookies[SESSION]}",
            **SAME_ORIGIN,
        }
        if oversized:
            headers["content-length"] = str(MAX_REQUEST_BYTES + 2)
    entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    overflow_received = asyncio.Event()
    engine = database.reader_engine.sync_engine
    ledger = ConnectionLedger(database)

    async def observe_ingress(scope: Scope, receive: Receive, send: Send) -> None:
        received = 0

        async def record_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_REQUEST_BYTES:
                    overflow_received.set()
            return message

        await console.app(scope, record_receive, send)

    def hold_read(
        _connection: Connection, _cursor: object, statement: str, *_unused: object
    ) -> None:
        if (
            "FROM namespace" in statement
            if surface == "names"
            else "FROM api_token" in statement and "api_token.digest" in statement
        ):
            entered.set()
            try:
                await_(release.wait())
            except asyncio.CancelledError:
                cancelled.set()
                raise

    lines = [
        f"GET {path} HTTP/1.1",
        *(f"{key}: {value}" for key, value in headers.items()),
    ]
    request = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
    async with native_console_listener(observe_ingress, tmp_path) as (port, trust):
        _, writer = await asyncio.open_connection("127.0.0.1", port, ssl=trust)
        sql_events.listen(engine, "before_cursor_execute", hold_read)
        try:
            async with asyncio.timeout(10):
                writer.write(request)
                await writer.drain()
                await entered.wait()
                if oversized:
                    chunk = b"x" * 65_536
                    for _ in range(MAX_REQUEST_BYTES // len(chunk)):
                        writer.write(chunk)
                        await writer.drain()
                    writer.write(b"x")
                    await writer.drain()
                    await overflow_received.wait()
                writer.transport.abort()
                await cancelled.wait()
                await until(lambda: ledger.outstanding == 0)
        finally:
            writer.close()
            await writer.wait_closed()
            release.set()
            try:
                await asyncio.wait_for(until(lambda: ledger.outstanding == 0), 10)
            finally:
                sql_events.remove(engine, "before_cursor_execute", hold_read)
        response = (
            await console.redeem(login)
            if surface == "link"
            else await console.client.get(path, headers=SAME_ORIGIN)
        )

    assert cancelled.is_set()
    assert ledger.outstanding == 0
    assert response.status_code == (401 if surface == "link" else 200)


@pytest.mark.asyncio
@pytest.mark.parametrize("in_scope", [False, True])
async def test_console_event_size_refusal_follows_scope(
    console: ConsoleExercise, in_scope: bool
) -> None:
    assert (await console.redeem(await console.issue())).status_code == 303
    path = "/console" + console.canonical_path
    if not in_scope:
        missing = "run_7" + "Z" * 25
        path = path.replace(console.selection.run_id, missing)
    body = b"x" * (MAX_REQUEST_BYTES + 1)

    response = await console.client.request(
        "GET", path, headers=SAME_ORIGIN, content=body
    )

    assert response.status_code == (422 if in_scope else 404)
    assert response.json()["error"]["code"] == ("API003" if in_scope else "API001")


def test_console_event_page_budget_starts_after_current_authority(
    database_settings: DatabaseSettings, api_capture: Capture
) -> None:
    loop = WriterCutoffLoop()

    async def exercise() -> None:
        database = Database(database_settings)
        try:
            async with console_exercise(database, api_capture.diagnostics) as active:
                assert (await active.redeem(await active.issue())).status_code == 303
                admitted, release = asyncio.Event(), asyncio.Event()
                engine = database.reader_engine.sync_engine

                def hold_read(
                    _connection: Connection,
                    _cursor: object,
                    statement: str,
                    *_unused: object,
                ) -> None:
                    if (
                        "FROM api_token" in statement
                        and "api_token.digest" in statement
                    ):
                        admitted.set()
                        await_(release.wait())

                sql_events.listen(engine, "before_cursor_execute", hold_read)
                request = asyncio.create_task(
                    active.client.get(
                        "/console" + active.canonical_path, headers=SAME_ORIGIN
                    )
                )
                try:
                    async with asyncio.timeout(10):
                        await admitted.wait()
                        loop.advance_to(loop.time() + 5)
                        release.set()
                        response = await request
                finally:
                    release.set()
                    await asyncio.gather(request, return_exceptions=True)
                    sql_events.remove(engine, "before_cursor_execute", hold_read)

                assert response.status_code == 200
                page = RunEventPage.model_validate_json(response.content)
                assert page.items[0].id == active.first
        finally:
            await database.close()

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(exercise())


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["concurrency_limit", "execution_recovery"])
async def test_console_and_bearer_event_pages_preserve_only_the_wait_code(
    console: ConsoleExercise, database: Database, reason: str
) -> None:
    async with database.transaction() as writer:
        await writer.execute(
            update(event)
            .where(event.c.run_id == console.selection.run_id.removeprefix("run_"))
            .values(
                kind="node.waiting",
                attempt_id=None,
                payload={
                    "reason": reason,
                    "blockers": {"ids": [console.alternate_run]},
                    "limit": 839271,
                },
            )
        )
    await console.redeem(await console.issue())

    bearer = await console.client.get(console.canonical_path, headers=AUTHORIZATION)
    browser = await console.client.get(
        "/console" + console.canonical_path, headers=SAME_ORIGIN
    )

    assert bearer.status_code == browser.status_code == 200
    assert browser.json() == bearer.json()
    assert [row["reason"] for row in browser.json()["items"]] == [None, reason]
    assert console.alternate_run not in browser.text
    assert "839271" not in browser.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["expired", "revoked", "owner", "ungranted", "invalid_authority", "unavailable"],
)
async def test_console_session_reads_current_authority_on_each_page(
    console: ConsoleExercise, database: Database, change: str
) -> None:
    assert (await console.redeem(await console.issue())).is_redirect
    canonical = await console.client.get(
        console.canonical_path, headers=AUTHORIZATION, params={"limit": 1}
    )
    ingress = "/console" + console.canonical_path
    first = await console.client.get(ingress, headers=SAME_ORIGIN, params={"limit": 1})
    page = RunEventPage.model_validate_json(first.content)
    assert page.next_cursor is not None
    params = {"limit": "1", "cursor": page.next_cursor}
    wrong_run = await console.client.get(
        ingress.replace(console.selection.run_id, console.alternate_run),
        headers=SAME_ORIGIN,
        params=params,
    )
    wrong_namespace = await console.client.get(
        ingress.replace("/default/", "/foreign/"), headers=SAME_ORIGIN, params=params
    )
    values: dict[str, dict[str, object]] = {
        "expired": {"expires_at": console.clock.now()},
        "revoked": {"expires_at": REVOKED},
        "owner": {"owner": "different-owner"},
        "ungranted": {"namespaces": []},
        "invalid_authority": {"namespaces": [{}]},
    }
    if change == "unavailable":
        await database.close()
    else:
        field_values = values[change]
        async with database.transaction() as connection:
            await connection.execute(
                update(api_token)
                .where(api_token.c.id == console.token_id)
                .values(field_values)
            )

    refused = await console.client.get(ingress, headers=SAME_ORIGIN, params=params)
    cookie_only = await console.client.get(console.canonical_path)

    expected = {
        "ungranted": "API005",
        "invalid_authority": "API010",
        "unavailable": "API011",
    }.get(change, "API009")
    assert refused.json()["error"]["code"] == expected
    if change != "unavailable":
        assert cookie_only.json()["error"]["code"] == "API009"
    assert first.headers["cache-control"] == "no-store"
    assert [event.id for event in page.items] == [console.first]
    assert page == RunEventPage.model_validate_json(canonical.content)
    assert wrong_run.json()["error"]["code"] == "API003"
    assert wrong_namespace.json()["error"]["code"] == "API005"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "session_name", "csrf_name"),
    [(ORIGIN, SESSION, CSRF), (HTTP_ORIGIN, "kora_session", "kora_csrf")],
)
async def test_console_session_signout_requires_origin_and_csrf(
    database: Database,
    api_capture: Capture,
    origin: str,
    session_name: str,
    csrf_name: str,
) -> None:
    async with console_exercise(database, api_capture.diagnostics, origin) as console:
        assert (await console.redeem(await console.issue())).is_redirect
        csrf = console.client.cookies[csrf_name]
        session = f"{session_name}={console.client.cookies[session_name]}"
        token = f"{csrf_name}={csrf}"
        verified = [("origin", origin), ("x-csrf-token", csrf)]
        forged = "0" * 64
        forgeries = [
            [*verified, *AUTHORIZATION.items()],
            [*verified, ("authorization", "")],
            [("x-csrf-token", csrf)],
            [("origin", origin)],
            [("origin", origin), ("x-csrf-token", forged)],
            [
                ("origin", origin),
                ("x-csrf-token", forged),
                ("cookie", f"{session}; {csrf_name}={forged}"),
            ],
            [*verified, ("x-csrf-token", csrf)],
            [*verified, ("origin", origin)],
            [("origin", "null"), ("x-csrf-token", csrf)],
            [("origin", origin + "0"), ("x-csrf-token", csrf)],
            [*verified, ("cookie", session)],
            [*verified, ("cookie", f"{session}; {token}; {token}")],
        ]

        refusals = [
            await console.client.delete(LOGOUT, headers=headers)
            for headers in forgeries
        ]
        duplicate = await console.client.delete(
            LOGOUT, headers=[*verified, ("cookie", f"{session}; {session}; {token}")]
        )
        success = await console.client.delete(LOGOUT, headers=verified)
        stale = await console.client.get(
            "/console" + console.canonical_path, headers=SAME_ORIGIN
        )
        old_session = await console.client.get(
            CURRENT_SESSION, headers={**SAME_ORIGIN, "cookie": session}
        )

        assert all(response.status_code == 403 for response in refusals)
        assert all("set-cookie" not in response.headers for response in refusals)
        assert duplicate.status_code == 401
        assert success.status_code == 204
        assert not console.client.cookies
        cleared = success.headers.get_list("set-cookie")
        assert {value.partition("=")[0] for value in cleared} == {
            session_name,
            csrf_name,
        }
        assert all("Max-Age=0" in value for value in cleared)
        assert all(("Secure" in value) == (origin == ORIGIN) for value in cleared)
        assert stale.json()["error"]["code"] == "API009"
        assert old_session.json()["error"]["code"] == "API009"


@pytest.mark.asyncio
async def test_console_ingress_is_exact_and_canonical_api_requires_bearer(
    console: ConsoleExercise,
    api_capture: Capture,
) -> None:
    known_page = f"/console/runs/default/{console.selection.run_id}"
    login = await console.issue()
    assert (await console.redeem(login)).is_redirect
    digest = credential_digest(RequestInfo("Bearer " + VIEWER_CREDENTIAL))
    assert digest is not None
    markers = (
        login,
        login.rsplit("/", 1)[1],
        digest,
        VIEWER_CREDENTIAL,
        console.client.cookies[SESSION],
        console.client.cookies[CSRF],
    )

    page = await console.client.get(known_page)
    known_asset = await console.client.get("/assets/local.js")
    denied = await console.client.get(known_page, headers={"host": "127.0.0.1:8481"})
    missing = await console.client.get("/assets/missing.js")
    alias = await console.client.get("/assets/%6cocal.js")
    deferred = await console.client.post(LOGOUT)
    foreign = await console.client.get(
        "/console" + console.canonical_path, headers={"sec-fetch-site": "same-site"}
    )
    canonical = await console.client.get(console.canonical_path)

    assert page.headers["content-security-policy"].endswith("form-action 'none'")
    assert (page.content, known_asset.content) == (b"document", b"asset")
    assert [
        response.status_code
        for response in [denied, missing, alias, deferred, foreign, canonical]
    ] == [403, 404, 404, 405, 403, 401]
    assert deferred.headers["allow"] == "DELETE"
    assert canonical.json()["error"]["code"] == "API009"
    assert {
        (method, path)
        for method, path in schema_operations(console.catalog)
        if "/auth/" in path
    } == FRONTEND_AUTH_OPERATIONS | {("GET", CURRENT_SESSION)}
    assert all(
        not path.startswith("/console/") and not path.startswith("/assets/")
        for path in console.catalog
    )
    assert uncovered_operations(console.catalog, SOURCE_ROOT) == []
    methods = parse_json_object(console.catalog[LOGIN_LINK_PATH])
    operation = parse_json_object(methods["post"])
    responses = parse_json_object(operation["responses"])
    receipt = parse_json_object(responses["201"])
    assert receipt["content"] == {
        "application/json": {
            "schema": {"$ref": "#/components/schemas/LoginLinkReceipt"}
        }
    }
    records = api_capture.finish()
    assert all(marker.encode() not in api_capture.reader.data for marker in markers)
    for response, route in (
        (page, "/console/runs/{ns}/{run}"),
        (known_asset, "/assets/{asset}"),
        (foreign, "/console/api/v1/namespaces/{ns}/runs/{run}/events"),
    ):
        [record] = [
            record
            for record in records
            if record.get("event") == "api.request.completed"
            and record.get("request_id") == response.headers["x-request-id"]
        ]
        assert record["route"] == route


@pytest.mark.asyncio
async def test_console_session_capacity_and_shutdown_release() -> None:
    clock = AuthorityClock()
    sessions = ConsoleSessions(clock)
    selection = LoginSelection(namespace="default", run_id="run_" + "0" * 26)
    credential = Credential("digest", "identity", "owner")
    keys = [sessions.issue(selection, credential) for _ in range(CAPACITY)]
    first = keys[0]
    assert first is not None
    reserved = asyncio.Event()

    async def redeem() -> None:
        with sessions.reserve(first) as link:
            assert link is not None
            reserved.set()
            await asyncio.Future[None]()

    pending = asyncio.create_task(redeem())
    async with asyncio.timeout(10):
        await reserved.wait()
        assert sessions.issue(selection, credential) is None
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    with sessions.reserve(first) as consumed:
        next_code = sessions.issue(selection, credential)
    clock.moment += timedelta(seconds=60)
    reclaimed = sessions.issue(selection, credential)
    assert reclaimed is not None
    with sessions.reserve(reclaimed) as admitted:
        assert admitted is not None
        started = sessions.start(admitted, clock.now())
    assert started is not None
    for _ in range(CAPACITY - 1):
        code = sessions.issue(selection, credential)
        assert code is not None
        with sessions.reserve(code) as ready:
            assert ready is not None
            assert sessions.start(ready, clock.now()) is not None
    denied = sessions.issue(selection, credential)
    assert denied is not None
    with sessions.reserve(denied) as ready:
        assert ready is not None
        blocked = sessions.start(ready, clock.now())
    clock.moment += SESSION_LIFETIME
    expired = sessions.current(started[0])
    replacement = sessions.issue(selection, credential)
    assert replacement is not None
    with sessions.reserve(replacement) as ready:
        assert ready is not None
        recovered = sessions.start(ready, clock.now())
    sessions.close()

    assert blocked is None
    assert expired is None
    assert recovered is not None
    assert len(set(keys)) == CAPACITY
    assert consumed is None
    assert next_code is not None
    assert started is not None
    assert sessions.current(started[0]) is None
    assert not sessions.sessions
    assert not sessions.reserved
    assert not sessions.links


@pytest.mark.asyncio
async def test_console_root_redirects_and_preserves_security_headers(
    console: ConsoleExercise,
) -> None:
    root = await console.client.get("/")
    with_query = await console.client.get("/?next=https://example.invalid")
    wrong_host = await console.client.get("/", headers={"host": "127.0.0.1:8481"})
    wrong_method = await console.client.post("/")

    assert root.status_code == 303
    assert root.headers["location"] == "/console/session"
    assert root.headers["cache-control"] == "no-store"
    assert root.headers["referrer-policy"] == "no-referrer"
    assert root.headers["x-content-type-options"] == "nosniff"
    assert root.headers["content-security-policy"].endswith("form-action 'none'")
    assert with_query.status_code == 303
    assert with_query.headers["location"] == "/console/session"
    assert wrong_host.status_code == 403
    assert wrong_method.status_code == 405
    assert wrong_method.headers["allow"] == "GET"


@pytest.mark.asyncio
async def test_console_html_signals_local_auth_mode(
    database: Database, api_capture: Capture
) -> None:
    html = b"<!doctype html><html><head><title>kora</title></head><body></body></html>"
    clock = AuthorityClock()
    authenticator = StaticTokenAuthenticator({}, database)
    routes = ConsoleRoutes(
        ORIGIN,
        ConsoleAssets(html, {}),
        ConsoleSessions(clock),
        credential_digest,
        authenticator.authenticate_digest,
        database,
    )
    app = create_application(
        authenticator, api_capture.diagnostics, clock, RequestIds(), console=routes
    )
    framework = app.application
    assert isinstance(framework, FastAPI)

    async with (
        framework.router.lifespan_context(framework),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as client,
    ):
        response = await client.get("/console/session")
        run_page = await client.get("/console/runs/default/run_" + "0" * 26)

    expected = (
        b"<!doctype html><html><head><title>kora</title>"
        b'<meta name="kora-auth-mode" content="local" />\n  </head><body></body></html>'
    )
    assert response.status_code == 200
    assert response.content == expected
    assert run_page.status_code == 200
    assert run_page.content == expected
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-security-policy"].endswith("form-action 'none'")
    assert auth_mode_document(b"document", oidc=True) == b"document"
    expected_upper = (
        b'<HTML><HEAD><meta name="kora-auth-mode" content="oidc" />\n  </HEAD></HTML>'
    )
    assert (
        auth_mode_document(b"<HTML><HEAD></HEAD></HTML>", oidc=True) == expected_upper
    )


@pytest.mark.asyncio
async def test_root_returns_404_without_console(
    database: Database, api_capture: Capture
) -> None:
    clock = AuthorityClock()
    authenticator = StaticTokenAuthenticator({}, database)
    app = create_application(
        authenticator, api_capture.diagnostics, clock, RequestIds()
    )
    framework = app.application
    assert isinstance(framework, FastAPI)

    async with (
        framework.router.lifespan_context(framework),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as client,
    ):
        response = await client.get("/")

    assert response.status_code == 404
