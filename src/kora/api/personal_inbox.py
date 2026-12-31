import asyncio
import base64
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qsl

from fastapi import FastAPI
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response

from kora.api.console_routes import ConsoleRoutes
from kora.api.exchange import current_exchange
from kora.api.routes import RouteName
from kora.api.run_event_query import RAW_QUERY_BYTES
from kora.api.run_event_route import refusal
from kora.db.connection import (
    Database,
    DatabaseSnapshotRejected,
    DatabaseWriterRejected,
)
from kora.db.identifiers import is_identifier
from kora.db.namespace_reads import granted_namespace_id
from kora.db.personal_inbox import acknowledge, inbox_entries
from kora.engine.authorization import NamespaceOperation, authorized_namespace_ids
from kora.models.errors import ApiErrorCode as Code
from kora.models.errors import WireRecord
from kora.models.personal_inbox import (
    InboxFilter,
    PersonalInboxItem,
    PersonalInboxPage,
    PersonalInboxQuery,
)
from kora.models.run_events import EventLimit
from kora.protocols.identity import Identifier
from kora.protocols.time import Clock


class Position(WireRecord):
    operation: Literal["personal_inbox"] = "personal_inbox"
    namespace: Identifier
    status: InboxFilter
    limit: EventLimit
    before: Identifier

    def encode(self) -> str:
        return (
            base64.urlsafe_b64encode(self.model_dump_json().encode())
            .rstrip(b"=")
            .decode("ascii")
        )


def selector(raw: bytes, namespace: str) -> tuple[PersonalInboxQuery, str | None]:
    pairs = parse_qsl(
        raw.decode("ascii"),
        keep_blank_values=True,
        strict_parsing=True,
        encoding="ascii",
        errors="strict",
        max_num_fields=3,
    )
    values = dict(pairs)
    limit = values.pop("limit", "50")
    if len(dict(pairs)) != len(pairs) or not re.fullmatch(r"[1-9][0-9]?|100", limit):
        raise ValueError
    query = PersonalInboxQuery.model_validate({**values, "limit": int(limit)})
    cursor = query.cursor
    if cursor is None:
        return query, None
    data = base64.b64decode(
        cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
    )
    position = Position.model_validate_json(data)
    if (position.namespace, position.status, position.limit, position.encode()) != (
        namespace,
        query.status,
        query.limit,
        cursor,
    ):
        raise ValueError
    return query, position.before


def item_from_row(row: dict[str, object]) -> PersonalInboxItem:
    row["item_id"] = "pinb_" + str(row.pop("id"))
    row["run_id"] = "run_" + str(row["run_id"])
    row["node_instance_id"] = "node_" + str(row["node_instance_id"])
    del row["namespace_id"], row["updated_at"]
    return PersonalInboxItem.model_validate(row)


@dataclass(frozen=True, slots=True)
class PersonalInboxRoutes:
    database: Database
    clock: Clock

    def register(self, app: FastAPI, console: ConsoleRoutes | None) -> None:
        async def page(ns: str, request: Request) -> Response:
            return await self.dispatch(ns, request, None, console)

        async def ack(ns: str, item: str, request: Request) -> Response:
            return await self.dispatch(ns, request, item, console)

        for public, browser, handler, method, name, model in (
            (
                RouteName.PERSONAL_INBOX,
                RouteName.CONSOLE_PERSONAL_INBOX,
                page,
                "GET",
                "list_personal_inbox",
                PersonalInboxPage,
            ),
            (
                RouteName.PERSONAL_INBOX_ACK,
                RouteName.CONSOLE_PERSONAL_INBOX_ACK,
                ack,
                "POST",
                "ack_personal_inbox",
                PersonalInboxItem,
            ),
        ):
            extra = (
                {
                    "parameters": [
                        {"name": key, "in": "query", "schema": schema}
                        for key, schema in PersonalInboxQuery.model_json_schema()[
                            "properties"
                        ].items()
                    ]
                }
                if method == "GET"
                else None
            )
            app.add_api_route(
                public.value,
                handler,
                methods=[method],
                operation_id=name,
                response_model=model,
                openapi_extra=extra,
            )
            if console is not None:
                app.add_api_route(
                    browser.value, handler, methods=[method], include_in_schema=False
                )

    async def dispatch(
        self, ns: str, request: Request, item: str | None, console: ConsoleRoutes | None
    ) -> Response:
        try:
            async with asyncio.timeout(10):
                return await self.handle(ns, request, item, console)
        except (
            DatabaseSnapshotRejected,
            DatabaseWriterRejected,
            SQLAlchemyError,
            TimeoutError,
            ClientDisconnect,
        ):
            return refusal(Code.UNAVAILABLE)
        except ValueError:
            return refusal(Code.INTERNAL)

    async def handle(
        self, ns: str, request: Request, item: str | None, console: ConsoleRoutes | None
    ) -> Response:
        exchange = current_exchange()
        session = None
        if exchange.route in (
            RouteName.CONSOLE_PERSONAL_INBOX,
            RouteName.CONSOLE_PERSONAL_INBOX_ACK,
        ):
            if console is None:
                return refusal(Code.FORBIDDEN)
            active = await console.operation_session(request)
            if isinstance(active, Response):
                return active
            session = active[0]
        principal = exchange.principal
        if principal is None or principal.team_grants:
            return refusal(Code.FORBIDDEN)
        grants = authorized_namespace_ids(principal, NamespaceOperation.RESULT)
        raw = request.scope.get("query_string", b"")
        if (
            len(raw) > RAW_QUERY_BYTES
            or item is not None
            and (raw or not item.startswith("pinb_") or not is_identifier(item[5:]))
        ):
            return refusal(Code.VALIDATION)
        body = b""
        async for chunk in request.stream():
            if len(body) + len(chunk) > (2 if item is not None else 0):
                return refusal(Code.VALIDATION)
            body += chunk
        if body and body != b"{}":
            return refusal(Code.VALIDATION)
        async with (
            self.database.read_snapshot()
            if item is None
            else self.database.transaction()
        ) as connection:
            namespace = await granted_namespace_id(connection, ns, grants)
            if namespace is None or session is not None and not session():
                return refusal(Code.FORBIDDEN)
            result: PersonalInboxPage | PersonalInboxItem
            if item is not None:
                row = await acknowledge(
                    connection, namespace, item[5:], self.clock.now()
                )
                if row is None:
                    return refusal(Code.NOT_FOUND)
                result = item_from_row(row)
            else:
                try:
                    query, before = selector(raw, namespace)
                except ValueError:
                    return refusal(Code.VALIDATION)
                rows = await inbox_entries(
                    connection, namespace, query.status, before, query.limit + 1
                )
                items = tuple(item_from_row(row) for row in rows[: query.limit])
                cursor = (
                    Position(
                        namespace=namespace,
                        status=query.status,
                        limit=query.limit,
                        before=items[-1].item_id[5:],
                    ).encode()
                    if len(rows) > query.limit
                    else None
                )
                result = PersonalInboxPage(items=items, next_cursor=cursor)
        return Response(
            result.model_dump_json(),
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )
