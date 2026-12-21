import re
from asyncio import FIRST_COMPLETED, TaskGroup, sleep, wait
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from secrets import compare_digest

from fastapi import FastAPI
from pydantic import RootModel
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.types import Scope

from kora.api.action_status import RunActionsRoute
from kora.api.artifact_routes import (
    ArtifactDetailRoute,
    ArtifactLineageRoute,
    RunArtifactsRoute,
)
from kora.api.authentication import authenticate_personal_or_service, request_info
from kora.api.console_assets import ConsoleAssets
from kora.api.console_session_page import SessionAccess, read_session_page
from kora.api.console_sessions import (
    SESSION_LIFETIME,
    TEAM_SESSION_LIFETIME,
    BrowserIdentity,
    ConsoleSession,
    ConsoleSessions,
    Credential,
)
from kora.api.errors import (
    DependencyRetryContext,
    definitive_error,
    dependency_unavailable,
)
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_limits import MAX_REQUEST_BYTES
from kora.api.graph_deployment_route import BodyRejected, read_json_body
from kora.api.launchable_graphs import LaunchableGraphsRoute
from kora.api.responses import error_response
from kora.api.routes import CONSOLE_ROUTES, RouteName
from kora.api.run_cost_route import RunCostRoute
from kora.api.run_event_route import RunEventRoute
from kora.api.run_list_route import RunListRoute
from kora.api.run_result_route import RunResultRoute
from kora.api.run_trigger_route import TriggerHandler
from kora.db.connection import Database
from kora.engine.start_acceptance import BrowserStart
from kora.ir.vcs_ref_json import parameter_float
from kora.models.console import (
    CODE_PATTERN,
    CurrentSessionPage,
    LoginLinkReceipt,
    LoginSelection,
    LoginTarget,
    SessionSelection,
    is_loopback_http_origin,
)
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.run_events import CURSOR_BYTES, CURSOR_PATTERN, DEFAULT_LIMIT
from kora.models.runs import TriggerRequest
from kora.protocols.authentication import AuthenticationContext, Principal, RequestInfo

SESSION = "__Host-kora_session"
CSRF = "__Host-kora_csrf"
DOCUMENT_NAVIGATION = {
    "sec-fetch-site": "none",
    "sec-fetch-mode": "navigate",
    "sec-fetch-dest": "document",
}
REDEMPTION = {**DOCUMENT_NAVIGATION, "sec-fetch-user": "?1"}
BROWSER_HEADERS = (
    (b"cache-control", b"no-store"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-content-type-options", b"nosniff"),
    (
        b"content-security-policy",
        b"default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
        b"connect-src 'self'; img-src data:; base-uri 'none'; frame-ancestors 'none'; "
        b"form-action 'none'",
    ),
)


def auth_mode_document(
    html: bytes, *, oidc: bool, artifacts: bool = False, bound_inbox: bool = False
) -> bytes:
    mode = b"oidc" if oidc else b"local"
    marker = html.lower().find(b"</head>")
    if marker == -1:
        return html
    tag = b'<meta name="kora-auth-mode" content="' + mode + b'" />\n  '
    if artifacts:
        tag += b'<meta name="kora-artifacts" content="enabled" />\n  '
    if bound_inbox:
        tag += b'<meta name="kora-bound-inbox" content="enabled" />\n  '
    return html[:marker] + tag + html[marker:]


def console_error(request: Request, code: ApiErrorCode) -> Response:
    request_id = current_exchange().request_id
    envelope = (
        dependency_unavailable(
            DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
        )
        if code is ApiErrorCode.UNAVAILABLE
        else definitive_error(code, request_id=request_id)
    )
    return error_response(envelope, method=request.method)


def _secret(values: list[str]) -> str | None:
    if len(values) != 1:
        return None
    return values[0] if re.fullmatch(CODE_PATTERN, values[0]) else None


def unique_cookie(request: Request, key: str) -> str | None:
    pieces = (
        value.strip().partition("=")
        for header in request.headers.getlist("cookie")
        for value in header.split(";")
    )
    values = [value for name, equals, value in pieces if equals and name == key]
    return values[0] if len(values) == 1 else None


def _cookie(request: Request, key: str) -> str | None:
    value = unique_cookie(request, key)
    return _secret([value]) if value is not None else None


@dataclass(frozen=True, slots=True)
class _Cookies:
    session: str
    csrf: str
    secure: bool

    def write(self, response: Response, session: str, csrf: str, max_age: int) -> None:
        set_cookie = partial(
            response.set_cookie,
            max_age=max_age,
            secure=self.secure,
            samesite="strict" if self.secure else "lax",
        )
        set_cookie(self.session, session, httponly=True)
        set_cookie(self.csrf, csrf)


_HTTPS_COOKIES = _Cookies(SESSION, CSRF, secure=True)
_LOOPBACK_COOKIES = _Cookies("kora_session", "kora_csrf", secure=False)


async def watch_redemption_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        await sleep(0)


@dataclass(frozen=True)
class ConsoleRoutes:
    origin: str | None
    assets: ConsoleAssets
    sessions: ConsoleSessions
    digest: Callable[[RequestInfo], str | None]
    authenticate_digest: Callable[[str, AuthenticationContext], Awaitable[Principal]]
    database: Database
    authenticate_browser: (
        Callable[[str, str, AuthenticationContext], Awaitable[Principal]] | None
    ) = None

    def __post_init__(self) -> None:
        if self.origin is not None and self.origin.startswith("https://"):
            return
        if self.authenticate_browser is not None:
            raise ValueError("Team sign-in requires an HTTPS console.")
        if not self.loopback_http:
            raise ValueError("HTTP requires a personal loopback console.")

    @property
    def cookies(self) -> _Cookies:
        return _LOOPBACK_COOKIES if self.loopback_http else _HTTPS_COOKIES

    @property
    def loopback_http(self) -> bool:
        return self.origin is None or is_loopback_http_origin(self.origin)

    @property
    def loopback_https(self) -> bool:
        if self.origin is None:
            return False
        match = re.fullmatch(
            r"https://127\.0\.0\.1(?::([1-9][0-9]{0,4}))?", self.origin
        )
        return match is not None and (match[1] is None or int(match[1]) <= 65535)

    def request_origin(self, request: Request) -> str | None:
        if not self.loopback_http:
            return self.origin
        match request.scope.get("server"):
            case ("127.0.0.1", int(port)) if type(port) is int and 1 <= port <= 65535:
                bound = f"http://127.0.0.1:{port}"
                return bound if self.origin in (None, bound) else None
            case _:
                return None

    def register(
        self,
        framework: FastAPI,
        run_events: RunEventRoute | None,
        run_result: RunResultRoute | None,
        inbox: str | None = None,
        run_cost: RunCostRoute | None = None,
        run_actions: RunActionsRoute | None = None,
        run_artifacts: RunArtifactsRoute | None = None,
        artifact_detail: ArtifactDetailRoute | None = None,
        artifact_lineage: ArtifactLineageRoute | None = None,
        run_list: RunListRoute | None = None,
        bound_inbox: bool = False,
    ) -> None:
        readers = (run_artifacts, artifact_detail, artifact_lineage)
        if any(
            reader is not None and reader.database is not self.database
            for reader in readers
        ):
            raise ValueError("Console and artifacts must use the same database.")
        document = auth_mode_document(
            self.assets.html,
            oidc=self.authenticate_browser is not None,
            artifacts=all(reader is not None for reader in readers),
            bound_inbox=bound_inbox,
        )

        async def page() -> Response:
            return Response(document, media_type="text/html")

        async def current_session(request: Request) -> Response:
            if not self.same_origin(request):
                return console_error(request, ApiErrorCode.FORBIDDEN)
            return await read_session_page(
                request,
                self.authorize_session,
                self.database,
                self.sessions.clock,
                inbox,
            )

        framework.add_api_route(
            RouteName.CURRENT_SESSION.value,
            current_session,
            methods=list(CONSOLE_ROUTES[RouteName.CURRENT_SESSION]),
            operation_id="read_current_session",
            response_model=CurrentSessionPage,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 409, 422, 500, 503)
            },
            openapi_extra={
                "parameters": [
                    {
                        "name": "limit",
                        "in": "query",
                        "schema": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": DEFAULT_LIMIT,
                            "default": DEFAULT_LIMIT,
                        },
                    },
                    {
                        "name": "cursor",
                        "in": "query",
                        "schema": {
                            "type": "string",
                            "maxLength": CURSOR_BYTES,
                            "pattern": CURSOR_PATTERN,
                        },
                    },
                ]
            },
        )
        selection = {
            "schema": {
                "oneOf": [
                    LoginSelection.model_json_schema(),
                    SessionSelection.model_json_schema(),
                ]
            }
        }
        request_body = {"required": True, "content": {"application/json": selection}}
        for name, handler, status, schema in (
            (RouteName.LOGIN_LINKS, self.issue, 201, True),
            (RouteName.REDEEM_LOGIN, self.redeem, 303, True),
            (RouteName.CONSOLE_LOGOUT, self.logout, 204, True),
            (RouteName.CONSOLE_ROOT, self.root, 303, False),
            (RouteName.SESSION_PAGE, page, 200, False),
            (RouteName.CONSOLE_PAGE, page, 200, False),
            (RouteName.CONSOLE_ASSET, self.asset, 200, False),
        ):
            issuing = name is RouteName.LOGIN_LINKS
            framework.add_api_route(
                name.value,
                handler,
                methods=list(CONSOLE_ROUTES[name]),
                status_code=status,
                include_in_schema=schema,
                response_model=LoginLinkReceipt if issuing else None,
                openapi_extra={"requestBody": request_body} if issuing else None,
            )
        if run_list is not None:
            if run_list.database is not self.database:
                raise ValueError("Console and run list must use the same database.")

            async def runs(ns: str, request: Request) -> Response:
                if not self.prepare_read(request):
                    return console_error(request, ApiErrorCode.FORBIDDEN)
                return await run_list(ns, request)

            framework.add_api_route(
                RouteName.CONSOLE_RUN_LIST.value,
                runs,
                methods=list(CONSOLE_ROUTES[RouteName.CONSOLE_RUN_LIST]),
                include_in_schema=False,
            )
        if run_actions is not None and run_actions.database is not self.database:
            raise ValueError("Console and actions must use the same database.")
        if run_cost is not None and run_cost.database is not self.database:
            raise ValueError("Console and cost must use the same database.")
        for name, route in (
            (RouteName.CONSOLE_EVENTS, run_events),
            (RouteName.CONSOLE_COST, run_cost),
            (RouteName.CONSOLE_ACTIONS, run_actions),
            (RouteName.CONSOLE_RESULT, run_result),
            (RouteName.CONSOLE_RUN_ARTIFACTS, run_artifacts),
            (RouteName.CONSOLE_ARTIFACT_DETAIL, artifact_detail),
            (RouteName.CONSOLE_ARTIFACT_LINEAGE, artifact_lineage),
        ):
            if route is not None:
                framework.add_api_route(
                    name.value,
                    self.artifact_read(route)
                    if isinstance(route, (ArtifactDetailRoute, ArtifactLineageRoute))
                    else self.run_read(route),
                    methods=list(CONSOLE_ROUTES[name]),
                    include_in_schema=False,
                )

    def register_graphs(
        self, framework: FastAPI, graphs: LaunchableGraphsRoute, trigger: TriggerHandler
    ) -> None:
        if graphs.services.database is not self.database:
            raise ValueError("Console and graphs must use the same database.")

        async def page(ns: str, request: Request) -> Response:
            if not self.prepare_read(request):
                return console_error(request, ApiErrorCode.FORBIDDEN)
            return await graphs.page(ns, request)

        async def details(ns: str, graph: str, request: Request) -> Response:
            if not self.prepare_read(request):
                return console_error(request, ApiErrorCode.FORBIDDEN)
            response = await graphs.details(ns, graph, request)
            if response.status_code == 200:
                active = self.session(request)
                if active is None:
                    return console_error(request, ApiErrorCode.UNAUTHENTICATED)
                if (
                    self.authenticate_browser is not None
                    and response.headers.get("X-Kora-Start") == "request"
                ):
                    profile = graphs.services.team_execution
                    if profile is None or profile.confirmed() is not True:
                        response.headers["X-Kora-Start"] = "unavailable"
            return response

        async def start(ns: str, graph: str, request: Request) -> Response:
            if not self.same_origin(request) or "authorization" in request.headers:
                return console_error(request, ApiErrorCode.FORBIDDEN)
            active = self.mutation_session(request)
            if isinstance(active, Response):
                return active
            if (
                request.scope.get("query_string")
                or request.headers.getlist("content-type") != ["application/json"]
                or "idempotency-key" not in request.headers
            ):
                return console_error(request, ApiErrorCode.VALIDATION)
            try:
                body = await read_json_body(
                    request,
                    TriggerRequest,
                    MAX_REQUEST_BYTES,
                    parse_float=parameter_float,
                )
            except BodyRejected:
                return console_error(request, ApiErrorCode.VALIDATION)
            if body.graph_version is None or body.allow_unenforced_secrets:
                return console_error(request, ApiErrorCode.VALIDATION)
            access = await self.authorize_session(request)
            if isinstance(access, Response):
                return access
            key, session = active
            if access[0] is not session:
                return console_error(request, ApiErrorCode.UNAUTHENTICATED)
            credential = session.credential
            browser = None
            if isinstance(credential, BrowserIdentity):
                browser = BrowserStart(
                    credential.owner,
                    credential.token_id,
                    lambda: self.sessions.current(key) is session,
                )
            response = await trigger(request, ns, graph, body, browser)
            if self.sessions.current(key) is not session:
                return console_error(request, ApiErrorCode.UNAUTHENTICATED)
            return response

        for name, handler in (
            (RouteName.CONSOLE_GRAPHS, page),
            (RouteName.CONSOLE_GRAPH, details),
            (RouteName.CONSOLE_START, start),
        ):
            framework.add_api_route(
                name.value,
                handler,
                methods=list(CONSOLE_ROUTES[name]),
                include_in_schema=False,
            )

    def prepare_read(self, request: Request) -> bool:
        if not self.same_origin(request) or "authorization" in request.headers:
            return False
        current_exchange().authorize_run_read = partial(self.authorize_read, request)
        return True

    def admit(self, scope: Scope, name: RouteName) -> bool:
        path = scope["path"]
        raw = path.encode()
        served = name is not RouteName.CONSOLE_ASSET or path[1:] in self.assets.files
        return scope.get("raw_path", raw) == raw and served

    def correct_host(self, request: Request) -> bool:
        origin = self.request_origin(request)
        if origin is None:
            return False
        scheme, _, host = origin.partition("://")
        return request.scope.get("scheme") == scheme and request.headers.getlist(
            "host"
        ) == [host]

    async def issue(self, request: Request) -> Response:
        origin = self.request_origin(request)
        if origin is None:
            return console_error(request, ApiErrorCode.FORBIDDEN)
        digest = self.digest(request_info(request, True))
        principal = current_exchange().principal
        if digest is None or principal is None:
            return console_error(request, ApiErrorCode.UNAUTHENTICATED)
        try:
            selection = (
                await read_json_body(request, RootModel[LoginTarget], 1024)
            ).root
        except BodyRejected:
            return console_error(request, ApiErrorCode.VALIDATION)
        credential = Credential(digest, principal.token_id, principal.owner)
        code = self.sessions.issue(selection, credential)
        if code is None:
            return console_error(request, ApiErrorCode.UNAVAILABLE)
        url = origin + RouteName.REDEEM_LOGIN.value.format(code=code)
        return JSONResponse({"url": url}, status_code=201)

    def start_team_session(self, owner: str) -> RedirectResponse | None:
        if self.authenticate_browser is None:
            return None
        started = self.sessions.start_team(owner)
        if started is None:
            return None
        key, session = started
        response = RedirectResponse(RouteName.SESSION_PAGE.value, status_code=303)
        self.cookies.write(
            response, key, session.csrf, int(TEAM_SESSION_LIFETIME.total_seconds())
        )
        return response

    async def authority(
        self, credential: Credential | BrowserIdentity
    ) -> Principal | ApiErrorEnvelope | None:
        check: Callable[[AuthenticationContext], Awaitable[Principal]]
        if isinstance(credential, BrowserIdentity):
            if self.authenticate_browser is None:
                return None
            check = partial(
                self.authenticate_browser, credential.owner, credential.token_id
            )
        else:
            check = partial(self.authenticate_digest, credential.digest)
        principal = await authenticate_personal_or_service(
            check,
            self.sessions.clock,
            "user",
        )
        if (
            isinstance(credential, BrowserIdentity)
            and isinstance(principal, Principal)
            and (principal.namespaces or principal.platform or principal.approve)
        ):
            return None
        if isinstance(principal, Principal) and (
            principal.token_id,
            principal.owner,
        ) != (credential.token_id, credential.owner):
            return None
        return principal

    async def redeem(self, code: str, request: Request) -> Response:
        team = self.authenticate_browser is not None
        expected = REDEMPTION
        if not team and self.loopback_http and "sec-fetch-user" not in request.headers:
            expected = DOCUMENT_NAVIGATION
        if (
            any(
                request.headers.getlist(key) != [value]
                for key, value in expected.items()
            )
            or "sec-purpose" in request.headers
            or "purpose" in request.headers
        ):
            return console_error(request, ApiErrorCode.FORBIDDEN)
        if re.fullmatch(CODE_PATTERN, code) is None:
            return console_error(request, ApiErrorCode.UNAUTHENTICATED)
        lengths = request.headers.getlist("content-length")
        if lengths not in ([], ["0"]) or "transfer-encoding" in request.headers:
            return console_error(request, ApiErrorCode.VALIDATION)
        with self.sessions.reserve(code) as link:
            if link is None:
                return console_error(request, ApiErrorCode.UNAUTHENTICATED)
            async with TaskGroup() as checks:
                authority = checks.create_task(self.authority(link.credential))
                closed = checks.create_task(watch_redemption_disconnect(request))
                await wait((authority, closed), return_when=FIRST_COMPLETED)
                if closed.done():
                    authority.cancel()
                    return console_error(request, ApiErrorCode.UNAUTHENTICATED)
                closed.cancel()
            principal = authority.result()
            if isinstance(principal, ApiErrorEnvelope):
                return error_response(principal, method=request.method)
            now = self.sessions.clock.now()
            if principal is None or link.expires <= now:
                return console_error(request, ApiErrorCode.UNAUTHENTICATED)
            started = self.sessions.start(link, now, team=team)
            if started is None:
                return console_error(request, ApiErrorCode.UNAVAILABLE)
            key, session = started
            selection = link.selection
            target = (
                RouteName.SESSION_PAGE.value
                if isinstance(selection, SessionSelection)
                else f"/console/runs/{selection.namespace}/{selection.run_id}"
            )
            response = RedirectResponse(target, status_code=303)
            lifetime = TEAM_SESSION_LIFETIME if team else SESSION_LIFETIME
            max_age = int(lifetime.total_seconds())
            self.cookies.write(response, key, session.csrf, max_age)
            return response

    async def root(self) -> RedirectResponse:
        return RedirectResponse(RouteName.SESSION_PAGE.value, status_code=303)

    async def asset(self, asset: str) -> Response:
        media_type, body = self.assets.files[f"assets/{asset}"]
        return Response(body, media_type=media_type)

    def session(self, request: Request) -> tuple[str, ConsoleSession] | None:
        key = _cookie(request, self.cookies.session)
        session = self.sessions.current(key)
        return None if key is None or session is None else (key, session)

    def mutation_session(
        self, request: Request
    ) -> tuple[str, ConsoleSession] | Response:
        origin = self.request_origin(request)
        if (
            origin is None
            or "authorization" in request.headers
            or request.headers.getlist("origin") != [origin]
        ):
            return console_error(request, ApiErrorCode.FORBIDDEN)
        active = self.session(request)
        if active is None:
            return console_error(request, ApiErrorCode.UNAUTHENTICATED)
        key, session = active
        csrf = _cookie(request, self.cookies.csrf)
        header = _secret(request.headers.getlist("x-csrf-token"))
        if (
            csrf is None
            or header is None
            or not compare_digest(header, csrf)
            or not compare_digest(csrf, session.csrf)
        ):
            return console_error(request, ApiErrorCode.FORBIDDEN)
        return key, session

    async def logout(self, request: Request) -> Response:
        active = self.mutation_session(request)
        if isinstance(active, Response):
            return active
        key, _ = active
        del self.sessions.sessions[key]
        response = Response(status_code=204)
        self.cookies.write(response, "", "", 0)
        return response

    def same_origin(self, request: Request) -> bool:
        return (
            (origin := self.request_origin(request)) is not None
            and request.headers.getlist("sec-fetch-site") == ["same-origin"]
            and request.headers.getlist("origin") in ([], [origin])
        )

    def run_read(
        self,
        route: RunEventRoute
        | RunResultRoute
        | RunCostRoute
        | RunActionsRoute
        | RunArtifactsRoute,
    ) -> Callable[[str, str, Request], Awaitable[Response]]:
        async def read(ns: str, run: str, request: Request) -> Response:
            if not self.prepare_read(request):
                return console_error(request, ApiErrorCode.FORBIDDEN)
            return await route(ns, run, request)

        return read

    def artifact_read(
        self, route: ArtifactDetailRoute | ArtifactLineageRoute
    ) -> Callable[[str, str, Request], Awaitable[Response]]:
        async def read(ns: str, art: str, request: Request) -> Response:
            if not self.prepare_read(request):
                return console_error(request, ApiErrorCode.FORBIDDEN)
            return await route(ns, art, request)

        return read

    async def cancellation_session(
        self, request: Request
    ) -> tuple[Callable[[], bool], bool] | Response:
        if not self.same_origin(request) or "authorization" in request.headers:
            return console_error(request, ApiErrorCode.FORBIDDEN)
        active = (
            self.mutation_session(request)
            if request.method == "POST"
            else self.session(request)
        )
        if isinstance(active, Response):
            return active
        access = await self.authorize_session(request)
        if isinstance(access, Response):
            return access
        if active is None or active[1] is not access[0]:
            return console_error(request, ApiErrorCode.UNAUTHENTICATED)
        key, session = active
        return lambda: self.sessions.current(key) is session, isinstance(
            session.credential, BrowserIdentity
        )

    async def authorize_read(self, request: Request) -> Response | None:
        access = await self.authorize_session(request)
        return access if isinstance(access, Response) else None

    async def authorize_session(self, request: Request) -> SessionAccess | Response:
        active = self.session(request)
        if active is None:
            return console_error(request, ApiErrorCode.UNAUTHENTICATED)
        key, session = active
        authority = await self.authority(session.credential)
        if isinstance(authority, ApiErrorEnvelope):
            if authority.error.code in (
                ApiErrorCode.UNAUTHENTICATED,
                ApiErrorCode.FORBIDDEN,
            ):
                self.sessions.sessions.pop(key, None)
            return error_response(authority, method=request.method)
        if authority is None:
            self.sessions.sessions.pop(key, None)
        if authority is None or self.sessions.current(key) is not session:
            return console_error(request, ApiErrorCode.UNAUTHENTICATED)
        current_exchange().principal = authority
        return session, authority
