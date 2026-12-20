import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kora.api.authentication import authenticate_route
from kora.api.errors import (
    DependencyRetryContext,
    RequestRejection,
    definitive_error,
    dependency_unavailable,
    lock_timeout_error,
    request_rejection,
)
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_route import (
    BodyRejected,
    authorized_namespace,
    read_bytes,
)
from kora.api.graph_services import GraphServices
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.api.run_trigger_limits import START_READ_SECONDS
from kora.api.webhook_auth import InvalidDelivery, WebhookKey
from kora.api.webhook_bindings import WebhookChange, read_binding
from kora.api.webhook_delivery import receive
from kora.db.connection import DatabaseSnapshotRejected
from kora.db.graph_deployment_reads import graph_id_by_name
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.graph_accounts import GraphAccountRejected
from kora.engine.locks import ScopeDeadlineExpired
from kora.engine.start_acceptance import StartReads
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.runs import AcceptedRun, SkippedRun
from kora.models.webhooks import Action, WebhookCommand, WebhookResponse, WebhookTarget
from kora.observability import ProcessDiagnostics
from kora.protocols.authentication import Authenticator
from kora.protocols.time import Clock


@dataclass(frozen=True)
class WebhookRoutes:
    services: GraphServices
    clock: Clock
    team: bool
    authenticator: Authenticator
    keys: WebhookKey
    diagnostics: ProcessDiagnostics
    deliveries: StartReads = field(default_factory=StartReads)
    pending: WeakValueDictionary[str, asyncio.Lock] = field(
        default_factory=WeakValueDictionary[str, asyncio.Lock]
    )

    async def deliver(
        self, request: Request, target: WebhookTarget
    ) -> Response | ApiErrorEnvelope:
        capacity = min(4, self.services.database.snapshot_capacity)
        with self.deliveries.reserve(capacity) as admitted:
            if not admitted:
                return dependency_unavailable(
                    DependencyRetryContext.PROVEN_PRE_EFFECT,
                    request_id=current_exchange().request_id,
                )
            return await receive(
                request,
                target,
                self.services,
                self.clock,
                self.team,
                self.keys,
                self.diagnostics,
                self.pending,
            )

    async def manage(
        self, request: Request, command: WebhookCommand
    ) -> WebhookResponse | ApiErrorEnvelope:
        exchange = current_exchange()
        principal, request_id = exchange.principal, exchange.request_id
        show = command.action == "show"
        forbidden = definitive_error(ApiErrorCode.FORBIDDEN, request_id=request_id)
        missing = definitive_error(ApiErrorCode.NOT_FOUND, request_id=request_id)
        if principal is None or (not show and not self.team and not principal.platform):
            return forbidden
        database = self.services.database
        operation = NamespaceOperation.READ if show else NamespaceOperation.START
        namespace_id = await authorized_namespace(
            database, principal, command.namespace, operation
        )
        if namespace_id is None:
            return forbidden
        deadline = asyncio.get_running_loop().time() + START_READ_SECONDS
        async with asyncio.timeout_at(deadline):
            await read_bytes(request, 0)
            authority = await authenticate_route(
                request, self.authenticator, self.clock, "user", current_authority=True
            )
        if isinstance(authority, ApiErrorEnvelope):
            return authority
        if (
            authority.owner != principal.owner
            or authority.token_id != principal.token_id
            or not permits(authority, namespace_id, operation)
            or (not show and not self.team and not authority.platform)
        ):
            return forbidden
        async with database.read_snapshot(deadline=deadline) as reader:
            graph_id = await graph_id_by_name(reader, namespace_id, command.graph)
            if graph_id is None:
                return missing
            if show:
                current = await read_binding(reader, command, team=self.team)
                return (
                    WebhookResponse(items=()) if current is None else current.response()
                )
        change = WebhookChange(
            command,
            authority,
            namespace_id,
            graph_id,
            self.team,
            self.services.team_execution,
            self.clock.now,
            self.services.identifiers,
        )

        async def unit(writer: AsyncConnection) -> WebhookResponse | None:
            return await change.apply(writer, deadline)

        return await database.run(unit) or missing

    def handler(
        self, action: Action | None
    ) -> Callable[[Request, str, str, str], Awaitable[Response]]:
        async def endpoint(
            request: Request, ns: str, graph: str, trigger_name: str
        ) -> Response:
            request_id = current_exchange().request_id
            try:
                if request.scope["query_string"]:
                    raise BodyRejected(RequestRejection.SELECTORS)
                try:
                    target = WebhookTarget(
                        namespace=ns, graph=graph, trigger_name=trigger_name
                    )
                except ValidationError:
                    raise BodyRejected(RequestRejection.SELECTORS) from None
                if action is None:
                    result = await self.deliver(request, target)
                else:
                    result = await self.manage(
                        request, WebhookCommand(**target.model_dump(), action=action)
                    )
            except BodyRejected as rejected:
                result = request_rejection(rejected.reason, request_id=request_id)
            except InvalidDelivery:
                result = definitive_error(
                    ApiErrorCode.WEBHOOK_AUTHENTICATION, request_id=request_id
                )
            except GraphAccountRejected:
                result = definitive_error(ApiErrorCode.FORBIDDEN, request_id=request_id)
            except ScopeDeadlineExpired:
                result = lock_timeout_error(request_id=request_id)
            except (TimeoutError, DatabaseSnapshotRejected):
                result = dependency_unavailable(
                    DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
                )
            if isinstance(result, ApiErrorEnvelope):
                return error_response(result, method=request.method)
            if isinstance(result, WebhookResponse):
                return JSONResponse(result.model_dump(mode="json"))
            return result

        return endpoint

    def register(self, app: FastAPI) -> None:
        operations: tuple[tuple[Action, RouteName, str], ...] = (
            ("show", RouteName.WEBHOOK_STATUS, "GET"),
            ("set", RouteName.WEBHOOK, "PUT"),
            ("pause", RouteName.PAUSE_WEBHOOK, "POST"),
            ("resume", RouteName.RESUME_WEBHOOK, "POST"),
        )
        errors: dict[int | str, dict[str, object]] = {
            status: {"model": ApiErrorEnvelope}
            for status in (401, 403, 404, 409, 422, 500, 503)
        }
        for action, path, method in operations:
            app.add_api_route(
                path.value,
                self.handler(action),
                methods=[method],
                operation_id=f"{action}_webhook",
                response_model=WebhookResponse,
                responses=errors,
            )
        app.add_api_route(
            RouteName.DELIVER_WEBHOOK.value,
            self.handler(None),
            methods=["POST"],
            operation_id="deliver_webhook",
            status_code=201,
            response_model=AcceptedRun,
            responses={**errors, 200: {"model": AcceptedRun | SkippedRun}},
            openapi_extra={
                "parameters": [
                    {
                        "name": name,
                        "in": "header",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                    for name in ("webhook-id", "webhook-timestamp", "webhook-signature")
                ],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
            },
        )
