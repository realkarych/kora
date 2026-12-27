from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from fastapi import FastAPI
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from kora.api.console_routes import ConsoleRoutes, console_error, unique_cookie
from kora.api.console_sessions import BrowserIdentity
from kora.api.errors import (
    DependencyRetryContext,
    dependency_unavailable,
    internal_error,
)
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_route import BodyRejected, read_bytes, read_json_body
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.db.identifiers import IDENTIFIER_LENGTH, is_identifier
from kora.db.team_authentication import TOKEN_PAGE_SIZE, ActiveToken, TokenPurpose
from kora.models.errors import ApiErrorCode, WireRecord
from kora.protocols.authentication import AuthenticationContext, Authenticator
from kora.protocols.errors import KoraProtocolError
from kora.protocols.identity import Identifier, Instant

BINDING = "__Host-kora_oidc"


class TokenSelection(WireRecord):
    purpose: TokenPurpose


class TokenMetadata(WireRecord):
    token_id: Identifier
    purpose: TokenPurpose
    created_at: Instant
    expires_at: Instant


class TokenPage(WireRecord):
    items: tuple[TokenMetadata, ...] = Field(max_length=TOKEN_PAGE_SIZE)
    next_cursor: Identifier | None


class TokenReceipt(WireRecord):
    token_id: Identifier
    purpose: TokenPurpose
    token: str = Field(repr=False)
    expires_at: Instant


@dataclass(frozen=True, slots=True)
class LoginRedirect:
    location: str = field(repr=False)
    binding: str = field(repr=False)
    max_age: int


def _refusal(request: Request, error: KoraProtocolError) -> Response:
    if error.code == "authentication_rejected":
        return console_error(request, ApiErrorCode.UNAUTHENTICATED)
    exchange = current_exchange()
    if error.code == "authentication_unavailable":
        envelope = dependency_unavailable(
            DependencyRetryContext.UNKNOWN_OUTCOME, request_id=exchange.request_id
        )
    else:
        exchange.failure(error)
        envelope = internal_error(request_id=exchange.request_id)
    return error_response(envelope, method=request.method)


@dataclass(frozen=True, slots=True)
class TeamRoutes:
    authenticator: Authenticator
    console: ConsoleRoutes
    begin: Callable[[], LoginRedirect]
    finish: Callable[[str, str, str, AuthenticationContext], Awaitable[str]]
    list_own: Callable[
        [str, str | None, AuthenticationContext], Awaitable[tuple[ActiveToken, ...]]
    ]
    issue: Callable[[str, TokenPurpose, AuthenticationContext], Awaitable[TokenReceipt]]
    revoke: Callable[[str, str, AuthenticationContext], Awaitable[None]]
    close: Callable[[], None]

    def __post_init__(self) -> None:
        if self.console.origin is None:
            raise ValueError("Team sign-in requires an HTTPS console.")
        origin = urlsplit(self.console.origin)
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username is not None
            or self.console.origin != "https://" + origin.netloc
            or self.console.authenticate_browser is None
            or self.authenticator.name != "team"
        ):
            raise ValueError("Team sign-in requires an HTTPS console.")

    def context(self) -> AuthenticationContext:
        return AuthenticationContext(
            current_exchange().logger, self.console.sessions.clock
        )

    def register(self, framework: FastAPI) -> None:
        for name, method, handler, status, operation in (
            (RouteName.OIDC_LOGIN, "GET", self.login, 303, "begin_team_sign_in"),
            (RouteName.OIDC_CALLBACK, "GET", self.callback, 303, "finish_team_sign_in"),
            (RouteName.TEAM_TOKENS, "GET", self.list_tokens, 200, "list_team_tokens"),
            (RouteName.TEAM_TOKENS, "POST", self.create_token, 201, "issue_team_token"),
            (
                RouteName.REVOKE_TEAM_CREDENTIAL,
                "DELETE",
                self.delete_token,
                204,
                "revoke_team_token",
            ),
        ):
            model = None
            extra = None
            if name is RouteName.TEAM_TOKENS and method == "GET":
                model = TokenPage
                extra = {
                    "parameters": [
                        {
                            "name": "cursor",
                            "in": "query",
                            "schema": {
                                "type": "string",
                                "maxLength": IDENTIFIER_LENGTH,
                            },
                        }
                    ]
                }
            elif name is RouteName.TEAM_TOKENS:
                model = TokenReceipt
                extra = {
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": TokenSelection.model_json_schema()
                            }
                        },
                    }
                }
            elif name is RouteName.OIDC_CALLBACK:
                extra = {
                    "parameters": [
                        {
                            "name": parameter,
                            "in": "query",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                        for parameter in ("state", "code")
                    ]
                }
            framework.add_api_route(
                name.value,
                handler,
                methods=[method],
                status_code=status,
                operation_id=operation,
                response_model=model,
                openapi_extra=extra,
            )

    async def login(self, request: Request) -> Response:
        if request.scope.get("query_string") or "authorization" in request.headers:
            return console_error(request, ApiErrorCode.VALIDATION)
        try:
            redirect = self.begin()
        except KoraProtocolError as error:
            return _refusal(request, error)
        response = RedirectResponse(redirect.location, status_code=303)
        response.set_cookie(
            BINDING,
            redirect.binding,
            secure=True,
            httponly=True,
            samesite="lax",
            max_age=redirect.max_age,
        )
        return response

    async def callback(self, request: Request) -> Response:
        binding = unique_cookie(request, BINDING)
        if (
            binding is None
            or "authorization" in request.headers
            or len(request.scope.get("query_string", b"")) > 8192
            or sorted(key for key, _ in request.query_params.multi_items())
            != ["code", "state"]
        ):
            return console_error(request, ApiErrorCode.UNAUTHENTICATED)
        try:
            owner = await self.finish(
                request.query_params["state"],
                binding,
                request.query_params["code"],
                self.context(),
            )
        except KoraProtocolError as error:
            return _refusal(request, error)
        response = self.console.start_team_session(owner)
        if response is None:
            return console_error(request, ApiErrorCode.UNAVAILABLE)
        response.delete_cookie(BINDING, secure=True, httponly=True, samesite="lax")
        return response

    async def direct_owner(self, request: Request) -> str | Response:
        if not self.console.same_origin(request) or "authorization" in request.headers:
            return console_error(request, ApiErrorCode.FORBIDDEN)
        active = (
            self.console.session(request)
            if request.method == "GET"
            else self.console.mutation_session(request)
        )
        if active is None:
            return console_error(request, ApiErrorCode.UNAUTHENTICATED)
        if isinstance(active, Response):
            return active
        if not isinstance(active[1].credential, BrowserIdentity):
            return console_error(request, ApiErrorCode.FORBIDDEN)
        access = await self.console.authorize_session(request)
        return access if isinstance(access, Response) else access[1].owner

    async def list_tokens(self, request: Request) -> Response:
        owner = await self.direct_owner(request)
        if isinstance(owner, Response):
            return owner
        cursor = None
        raw = request.scope.get("query_string", b"")
        if raw:
            prefix = b"cursor="
            if len(raw) != len(prefix) + IDENTIFIER_LENGTH or not raw.isascii():
                return console_error(request, ApiErrorCode.VALIDATION)
            cursor = raw.removeprefix(prefix).decode("ascii")
            if not is_identifier(cursor):
                return console_error(request, ApiErrorCode.VALIDATION)
        try:
            await read_bytes(request, 0)
            tokens = await self.list_own(owner, cursor, self.context())
        except BodyRejected:
            return console_error(request, ApiErrorCode.VALIDATION)
        except KoraProtocolError as error:
            return _refusal(request, error)
        if self.console.session(request) is None:
            return console_error(request, ApiErrorCode.UNAUTHENTICATED)
        items = tuple(
            TokenMetadata(
                token_id=item.token_id,
                purpose=item.purpose,
                created_at=item.created_at,
                expires_at=item.expires_at,
            )
            for item in tokens[:TOKEN_PAGE_SIZE]
        )
        page = TokenPage(
            items=items,
            next_cursor=items[-1].token_id if len(tokens) > TOKEN_PAGE_SIZE else None,
        )
        return JSONResponse(page.model_dump(mode="json"))

    async def create_token(self, request: Request) -> Response:
        if request.scope.get("query_string") or request.headers.getlist(
            "content-type"
        ) != ["application/json"]:
            return console_error(request, ApiErrorCode.VALIDATION)
        try:
            selection = await read_json_body(request, TokenSelection, 1024)
        except BodyRejected:
            return console_error(request, ApiErrorCode.VALIDATION)
        owner = await self.direct_owner(request)
        if isinstance(owner, Response):
            return owner
        try:
            receipt = await self.issue(owner, selection.purpose, self.context())
        except KoraProtocolError as error:
            return _refusal(request, error)
        return JSONResponse(receipt.model_dump(mode="json"), status_code=201)

    async def delete_token(self, token_id: str, request: Request) -> Response:
        owner = await self.direct_owner(request)
        if isinstance(owner, Response):
            return owner
        if not is_identifier(token_id) or request.scope.get("query_string"):
            return console_error(request, ApiErrorCode.VALIDATION)
        try:
            await self.revoke(owner, token_id, self.context())
        except KoraProtocolError as error:
            return _refusal(request, error)
        return Response(status_code=204)
