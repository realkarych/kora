from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import cast
from weakref import ReferenceType, ref

import structlog.contextvars
from opentelemetry.context import Context, attach, detach
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from kora.api.live_response import (
    LiveResponse,
    LiveResponseInterrupted,
    LiveResponseRefusal,
    original_live_response,
)
from kora.models.request_uploads import RequestUploadRequest
from kora.models.worker_claims import WorkerClaimRequest
from kora.observability import (
    CATALOG,
    ComponentLogger,
    EventSpec,
    FieldKind,
    Level,
    ProcessDiagnostics,
    bound_scope,
)
from kora.protocols.authentication import Principal

COMPONENT: str = CATALOG.register_component("api")
COMPLETED: EventSpec = CATALOG.register(
    EventSpec(
        "api.request.completed",
        COMPONENT,
        Level.DEBUG,
        "an API request finished",
        {
            "route": FieldKind.STRING,
            "status": FieldKind.INTEGER,
            "code": FieldKind.STRING,
        },
    )
)
FAILED: EventSpec = CATALOG.register(
    EventSpec(
        "api.request.failed",
        COMPONENT,
        Level.ERROR,
        "an API request failed unexpectedly",
        {"route": FieldKind.STRING, "error": FieldKind.EXCEPTION},
    )
)
HTTP_SCOPE_FIELDS: tuple[str, ...] = (
    "type",
    "asgi",
    "http_version",
    "server",
    "client",
    "scheme",
    "method",
    "root_path",
    "path",
    "raw_path",
    "query_string",
    "headers",
    "state",
    "extensions",
)


@dataclass(slots=True, repr=False)
class EmbeddedClaim:
    matches: Callable[[Principal, str, WorkerClaimRequest | RequestUploadRequest], bool]
    active: Callable[[], bool]
    _origin: ReferenceType["Exchange"] | None = field(init=False, default=None)
    _used: bool = field(init=False, default=False)
    _matched: bool = field(init=False, default=False)

    def authenticated(self) -> bool:
        return self._matched and self.live()

    def bind(self, exchange: "Exchange") -> None:
        if self._origin is None:
            self._origin = ref(exchange)

    def live(self) -> bool:
        exchange = CURRENT.get()
        return (
            exchange is not None
            and self._origin is not None
            and self._origin() is exchange
            and self.active()
        )

    def authorize(
        self,
        principal: Principal,
        target: str,
        body: WorkerClaimRequest | RequestUploadRequest,
    ) -> bool:
        if self._used or not self.live():
            return False
        self._used = True
        self._matched = self.matches(principal, target, body)
        return self._matched


@dataclass
class Exchange:
    request_id: str
    logger: ComponentLogger
    route: str = "unmatched"
    method: str = "GET"
    status: int = 0
    code: str = "none"
    failed: bool = False
    principal: Principal | None = None
    embedded_claim: EmbeddedClaim | None = None
    admit_claim: Callable[[], None] | None = None
    authorize_run_read: Callable[[], Awaitable[Response | None]] | None = None
    session_query: bytes | None = field(default=None, repr=False)
    response_policy: tuple[tuple[bytes, bytes], ...] = ()
    acquire_live_response: Callable[[], LiveResponse] | None = None

    def open_live_response(self) -> LiveResponse:
        if self.acquire_live_response is None:
            raise LiveResponseInterrupted(LiveResponseRefusal.UNAVAILABLE)
        return self.acquire_live_response()

    def failure(self, error: Exception) -> None:
        if not self.failed:
            self.failed = True
            self.logger.emit(FAILED, route=self.route, error=error)


CURRENT: ContextVar[Exchange | None] = ContextVar("kora_api_exchange", default=None)


def current_exchange() -> Exchange:
    exchange = CURRENT.get()
    if exchange is None:
        raise RuntimeError("An API exchange is required.")
    return exchange


def method_of(scope: Scope) -> str:
    value: object = scope.get("method")
    if not isinstance(value, str):
        raise ValueError("An HTTP method is required.")
    return value


def response_headers(
    message: Message,
    request_id: str,
    head: bool,
    policy: tuple[tuple[bytes, bytes], ...],
) -> list[tuple[bytes, bytes]]:
    value: object = message.get("headers", [])
    if not isinstance(value, list | tuple):
        raise ValueError("Response headers must be pairs of bytes.")
    headers: list[tuple[bytes, bytes]] = []
    excluded = {b"x-request-id", *(name for name, _ in policy)}
    if head:
        excluded.update({b"content-length", b"transfer-encoding"})
    for item in cast("Sequence[object]", value):
        if not isinstance(item, list | tuple):
            raise ValueError("Response headers must be pairs of bytes.")
        pair = cast("Sequence[object]", item)
        if len(pair) != 2:
            raise ValueError("Response headers must be pairs of bytes.")
        name, content = pair
        if not isinstance(name, bytes) or not isinstance(content, bytes):
            raise ValueError("Response headers must be pairs of bytes.")
        if name.lower() not in excluded:
            headers.append((name, content))
    headers.extend(policy)
    headers.append((b"x-request-id", request_id.encode("ascii")))
    return headers


class ApiExchange:
    def __init__(
        self,
        application: ASGIApp,
        diagnostics: ProcessDiagnostics,
        request_id: Callable[[], str],
        *,
        redact_queries: bool = False,
    ) -> None:
        self.application = application
        self.diagnostics = diagnostics
        self.request_id = request_id
        self.redact_queries = redact_queries

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.application(scope, receive, send)
            return
        await self.http_exchange(scope, receive, send, None)

    async def http_exchange(
        self, scope: Scope, receive: Receive, send: Send, embedded: EmbeddedClaim | None
    ) -> None:
        projected: Scope = {
            key: scope[key] for key in HTTP_SCOPE_FIELDS if key in scope
        }
        if self.redact_queries:
            scope["query_string"] = b""
        saved_context: dict[str, object] = structlog.contextvars.get_contextvars()
        telemetry = attach(Context())
        previous = CURRENT.set(None)
        structlog.contextvars.clear_contextvars()
        try:
            identity = self.request_id()
            with bound_scope(request_id=identity):
                method = method_of(scope)
                exchange = Exchange(
                    identity,
                    self.diagnostics.logger(COMPONENT).bind(request_id=identity),
                    method=method,
                    embedded_claim=embedded,
                )
                if embedded is not None:
                    embedded.bind(exchange)
                CURRENT.set(exchange)
                head = method == "HEAD"
                owner = None if head else original_live_response(scope, send)

                async def canonical_send(
                    message: Message, *, deadline: float | None = None
                ) -> None:
                    status: int | None = None
                    if message["type"] == "http.response.start":
                        value: object = message.get("status")
                        if type(value) is not int:
                            raise ValueError("An HTTP response status is required.")
                        status = value
                        message = {
                            **message,
                            "headers": response_headers(
                                message, identity, head, exchange.response_policy
                            ),
                        }
                    elif message["type"] == "http.response.body":
                        if owner is not None:
                            if deadline is not None:
                                await owner.write_record(message, deadline)
                                return
                            await owner.send_ordinary_body(message)
                            return
                        if head:
                            message = {**message, "body": b""}
                    await send(message)
                    if status is not None:
                        exchange.status = status

                if owner is not None:

                    async def send_record(record: bytes, *, deadline: float) -> None:
                        await canonical_send(
                            {
                                "type": "http.response.body",
                                "body": record,
                                "more_body": True,
                            },
                            deadline=deadline,
                        )

                    def open_live_response() -> LiveResponse:
                        owner.open()
                        return LiveResponse(send_record, owner.wait_interrupted)

                    exchange.acquire_live_response = open_live_response

                try:
                    await self.application(projected, receive, canonical_send)
                finally:
                    exchange.acquire_live_response = None
                    exchange.logger.emit(
                        COMPLETED,
                        route=exchange.route,
                        status=exchange.status,
                        code=exchange.code,
                    )
        finally:
            CURRENT.reset(previous)
            structlog.contextvars.clear_contextvars()
            structlog.contextvars.bind_contextvars(**saved_context)
            detach(telemetry)
