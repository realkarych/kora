import asyncio
import base64
import re
from collections.abc import Awaitable, Callable
from hashlib import sha256
from typing import Annotated, Literal
from urllib.parse import parse_qsl

from anyio import CancelScope
from fastapi import FastAPI
from pydantic import Field, StrictStr, ValidationError
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Scope

from kora.api.exchange import COMPONENT, current_exchange
from kora.api.routes import RouteName
from kora.api.run_event_route import READ_BUDGET, refusal
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
    complete,
)
from kora.db.namespace_reads import InvalidNamespaceName, granted_namespace_names
from kora.engine.authorization import NamespaceOperation, authorized_namespace_ids
from kora.models.console import CurrentSessionPage, SessionNamespace
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope, WireRecord
from kora.models.run_events import (
    CURSOR_BYTES,
    CURSOR_PATTERN,
    DEFAULT_LIMIT,
    EventLimit,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level
from kora.protocols.authentication import NamespaceGrant, Principal
from kora.protocols.identity import Identifier
from kora.protocols.time import Clock

WORK_LIMIT = 100_000
RAW_QUERY_BYTES = 3 * (CURSOR_BYTES + len("limit=100&cursor="))
FINISHED = CATALOG.register(
    EventSpec(
        "api.current_session.finished",
        COMPONENT,
        Level.DEBUG,
        "current session read finished",
        {
            "code": FieldKind.STRING,
            "rows": FieldKind.INTEGER,
            "bytes": FieldKind.INTEGER,
            "duration_ms": FieldKind.INTEGER,
        },
    )
)
SessionAccess = tuple[str, Principal]
AuthorizeSession = Callable[[Request], Awaitable[SessionAccess | Response]]


class SessionWorkExhausted(RuntimeError):
    pass


class InvalidSessionSelector(ValueError):
    pass


class SessionPosition(WireRecord):
    version: Literal[1] = 1
    operation: Literal["current_session"] = "current_session"
    order: Literal["grant_order"] = "grant_order"
    tag: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{32}$")]
    limit: EventLimit
    after: Identifier
    ceiling: Identifier

    def encode(self) -> str:
        return (
            base64.urlsafe_b64encode(self.model_dump_json().encode())
            .rstrip(b"=")
            .decode("ascii")
        )


def take_session_query(scope: Scope) -> bytes | None:
    raw: bytes = scope.get("query_string", b"")
    scope["query_string"] = b""
    return raw if len(raw) <= RAW_QUERY_BYTES else None


def session_query(raw: bytes, tag: str) -> tuple[int, SessionPosition | None]:
    pairs = parse_qsl(
        raw.decode("ascii"),
        keep_blank_values=True,
        strict_parsing=True,
        encoding="ascii",
        errors="strict",
        max_num_fields=2,
    )
    values = dict(pairs)
    limit = values.get("limit", "100")
    if (
        len(values) != len(pairs)
        or values.keys() - {"limit", "cursor"}
        or re.fullmatch(r"[1-9][0-9]?|100", limit) is None
    ):
        raise ValueError
    cursor = values.get("cursor")
    if cursor is None:
        return int(limit), None
    if len(cursor) > CURSOR_BYTES or re.fullmatch(CURSOR_PATTERN, cursor) is None:
        raise ValueError
    position = SessionPosition.model_validate_json(
        base64.b64decode(
            cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
        )
    )
    if (
        position.limit != int(limit)
        or position.tag != tag
        or position.encode() != cursor
    ):
        raise ValueError
    return position.limit, position


def grant_window(
    grants: tuple[NamespaceGrant, ...], position: SessionPosition | None
) -> tuple[int, int, int]:
    if position is None:
        return 0, len(grants), WORK_LIMIT
    start = None
    for index in range(min(WORK_LIMIT, len(grants))):
        grant = grants[index]
        if grant.namespace_id == position.ceiling:
            if start is None:
                raise ValueError
            return start, index + 1, WORK_LIMIT - index - 1
        if grant.namespace_id == position.after:
            start = index + 1
    if len(grants) > WORK_LIMIT:
        raise SessionWorkExhausted()
    raise ValueError


async def project_session(
    database: Database,
    clock: Clock,
    access: SessionAccess,
    raw: bytes,
    deadline: float,
    inbox: str | None,
) -> tuple[CurrentSessionPage, str | None]:
    tag, principal = access
    visible_inbox = None
    grants = principal.namespaces
    if principal.team_grants:
        if len(principal.team_grants) > WORK_LIMIT:
            raise SessionWorkExhausted()
        visible = frozenset(
            authorized_namespace_ids(principal, NamespaceOperation.READ)
        )
        grants = tuple(
            NamespaceGrant(
                namespace_id=grant.namespace_id, transcripts=grant.transcripts
            )
            for grant in principal.team_grants
            if grant.namespace_id in visible
        )
    try:
        limit, position = session_query(raw, tag)
        start, stop, remaining = grant_window(grants, position)
    except ValueError:
        raise InvalidSessionSelector() from None
    items: list[SessionNamespace] = []
    cursor = None
    last = ""
    async with database.read_snapshot(deadline=deadline) as connection:
        observed_at = clock.now()
        while start < stop and cursor is None:
            size = min(DEFAULT_LIMIT, stop - start, remaining // 2)
            if not size:
                raise SessionWorkExhausted()
            batch = grants[start : start + size]
            keys = tuple(grant.namespace_id for grant in batch)
            names = await granted_namespace_names(
                connection, keys, min(size, limit + 1 - len(items))
            )
            remaining -= size + len(names)
            start += size
            for grant in batch:
                if (name := names.get(grant.namespace_id)) is None:
                    continue
                item = SessionNamespace(name=name, transcripts=grant.transcripts)
                if len(items) == limit:
                    cursor = SessionPosition(
                        tag=tag,
                        limit=limit,
                        after=last,
                        ceiling=grants[stop - 1].namespace_id,
                    ).encode()
                    break
                items.append(item)
                if (
                    grant.namespace_id == inbox
                    and grant.transcripts
                    and any(
                        entry.namespace_id == inbox and entry.approve
                        for entry in principal.team_grants
                    )
                ):
                    visible_inbox = name
                last = grant.namespace_id
    return CurrentSessionPage(
        owner=principal.owner,
        approve=principal.approve,
        platform=principal.platform,
        items=tuple(items),
        next_cursor=cursor,
        observed_at=observed_at,
    ), visible_inbox


async def watch_body(request: Request, empty: asyncio.Future[bool]) -> None:
    while (message := await request.receive())["type"] != "http.disconnect":
        if not empty.done():
            if message.get("body"):
                empty.set_result(False)
            elif not message.get("more_body", False):
                empty.set_result(True)
        del message
        await asyncio.sleep(0)


async def read_session_page(
    request: Request,
    authorize: AuthorizeSession,
    database: Database,
    clock: Clock,
    inbox: str | None = None,
    *,
    personal_inbox: bool = False,
) -> Response:
    loop = asyncio.get_running_loop()
    started = loop.time()
    exchange = current_exchange()
    empty: asyncio.Future[bool] = loop.create_future()
    rows = size = 0
    outcome = "interrupted"

    async def read() -> tuple[Response, int]:
        access = await authorize(request)
        if isinstance(access, Response):
            return access, 0
        deadline = loop.time() + 5
        await asyncio.wait((empty,), timeout=deadline - loop.time())
        if not empty.done():
            return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        if not empty.result() or exchange.session_query is None:
            return refusal(ApiErrorCode.VALIDATION), 0
        try:
            page, visible_inbox = await project_session(
                database,
                clock,
                access,
                exchange.session_query,
                deadline,
                inbox,
            )
        except (InvalidNamespaceName, ValidationError):
            return refusal(ApiErrorCode.INTERNAL), 0
        except InvalidSessionSelector:
            return refusal(ApiErrorCode.VALIDATION), 0
        except SessionWorkExhausted:
            return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
            return refusal(ApiErrorCode.UNAVAILABLE), 0
        content = page.model_dump_json().encode()
        if loop.time() >= deadline:
            return refusal(ApiErrorCode.CONFLICT, READ_BUDGET), 0
        response = Response(content, media_type="application/json")
        if personal_inbox:
            visible = next((item.name for item in page.items if item.transcripts), None)
            if visible is not None:
                response.headers["X-Kora-Personal-Inbox"] = visible
        if visible_inbox is not None:
            response.headers["X-Kora-Inbox"] = visible_inbox
        return response, len(page.items)

    page_task = asyncio.create_task(read())
    ingress = asyncio.create_task(watch_body(request, empty))
    try:
        try:
            await asyncio.wait(
                (page_task, ingress), return_when=asyncio.FIRST_COMPLETED
            )
            if ingress.done():
                ingress.result()
                outcome = "disconnected"
                return refusal(ApiErrorCode.UNAVAILABLE)
            response, rows = page_task.result()
            outcome = exchange.code
            if response.status_code == 200:
                outcome = "ok"
                size = len(response.body)
            return response
        finally:
            page_task.cancel()
            ingress.cancel()
            with CancelScope(shield=True):
                await complete(
                    asyncio.gather(page_task, ingress, return_exceptions=True)
                )
    finally:
        exchange.logger.emit(
            FINISHED,
            code=outcome,
            rows=rows,
            bytes=size,
            duration_ms=int((loop.time() - started) * 1000),
        )


def register_session_page(
    framework: FastAPI,
    database: Database,
    clock: Clock,
    browser: AuthorizeSession | None,
    inbox: str | None,
    *,
    personal_inbox: bool = False,
) -> None:
    async def authorize(request: Request) -> SessionAccess | Response:
        principal = current_exchange().principal
        if principal is None:
            if browser is None:
                return refusal(ApiErrorCode.UNAUTHENTICATED)
            return await browser(request)
        identity = f"{principal.owner}\0{principal.token_id}".encode()
        return sha256(identity).hexdigest()[:32], principal

    async def current_session(request: Request) -> Response:
        return await read_session_page(
            request, authorize, database, clock, inbox, personal_inbox=personal_inbox
        )

    framework.add_api_route(
        RouteName.CURRENT_SESSION.value,
        current_session,
        methods=["GET"],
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
