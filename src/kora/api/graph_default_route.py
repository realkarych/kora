import asyncio
from dataclasses import dataclass

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kora.api.authentication import authenticate_route
from kora.api.errors import (
    DependencyRetryContext,
    RequestRejection,
    definitive_error,
    dependency_unavailable,
    internal_error,
    lock_timeout_error,
    request_rejection,
)
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_route import (
    BodyRejected,
    authorized_namespace,
    read_json_body,
)
from kora.api.launchable_graphs import LaunchableGraphsRoute
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.api.run_trigger_limits import START_READ_SECONDS
from kora.db.connection import DatabaseSnapshotRejected
from kora.db.graph_catalog import GRAPH_NAME, read_graph_entries
from kora.db.graph_value_json import GraphValueRejected
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.graph_default import DefaultChangeRefusal, GraphDefaultChange
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.locks import ScopeDeadlineExpired
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.graphs import GRAPH_VERSION_PREFIX
from kora.models.launchable_graphs import LaunchableGraph, SetDefaultRequest
from kora.protocols.authentication import Authenticator
from kora.protocols.time import Clock


@dataclass(frozen=True)
class GraphDefaultRoute:
    catalog: LaunchableGraphsRoute
    clock: Clock
    team: bool
    authenticator: Authenticator

    async def change(
        self, request: Request, ns: str, name: str
    ) -> LaunchableGraph | ApiErrorEnvelope:
        exchange = current_exchange()
        principal, request_id = exchange.principal, exchange.request_id
        forbidden = definitive_error(ApiErrorCode.FORBIDDEN, request_id=request_id)
        missing = definitive_error(ApiErrorCode.NOT_FOUND, request_id=request_id)
        if principal is None:
            return forbidden
        database = self.catalog.services.database
        namespace_id = await authorized_namespace(
            database, principal, ns, NamespaceOperation.PUBLISH
        )
        if namespace_id is None:
            return forbidden
        if request.scope["query_string"]:
            raise BodyRejected(RequestRejection.SELECTORS)
        try:
            GRAPH_NAME.validate_python(name)
        except ValueError:
            raise BodyRejected(RequestRejection.SELECTORS) from None
        body = await read_json_body(request, SetDefaultRequest, 1024)
        authority = await authenticate_route(
            request, self.authenticator, self.clock, "user", current_authority=True
        )
        if isinstance(authority, ApiErrorEnvelope):
            return authority
        if (
            authority.owner != principal.owner
            or authority.token_id != principal.token_id
            or not permits(authority, namespace_id, NamespaceOperation.PUBLISH)
        ):
            return forbidden
        deadline = asyncio.get_running_loop().time() + START_READ_SECONDS
        target = body.graph_version.removeprefix(GRAPH_VERSION_PREFIX)
        expected = body.expected_graph_version.removeprefix(GRAPH_VERSION_PREFIX)
        async with database.read_snapshot(deadline=deadline) as reader:
            entries = await read_graph_entries(
                reader, namespace_id, name=name, version_id=target, limit=1
            )
            if not entries or entries[0].version is None:
                return missing
            graph_id = entries[0].graph_id
            selected = LaunchableGraph(
                graph=name,
                graph_version_id=body.graph_version,
                number=entries[0].version.number,
            )
            scope = GraphResourceScope(namespace_id, graph_id, target)
            async with self.catalog.services.preparer.reserve() as reservation:
                if reservation is None:
                    return dependency_unavailable(
                        DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
                    )
                checked = await self.catalog.checked_details(
                    reservation, reader, ns, scope, selected
                )
            if isinstance(checked, ApiErrorCode):
                if checked is ApiErrorCode.INTERNAL:
                    return internal_error(request_id=request_id)
                return definitive_error(checked, request_id=request_id)
            change = GraphDefaultChange(
                scope, name, selected.number, checked.digests, expected
            )
            del checked

        async def unit(writer: AsyncConnection) -> LaunchableGraph | ApiErrorEnvelope:
            refusal = await change.apply(
                writer, authority, self.clock, team=self.team, deadline=deadline
            )
            if refusal is DefaultChangeRefusal.FORBIDDEN:
                return forbidden
            if refusal is DefaultChangeRefusal.MISSING:
                return missing
            if refusal is DefaultChangeRefusal.CONFLICT:
                return definitive_error(ApiErrorCode.CONFLICT, request_id=request_id)
            return selected

        return await database.run(unit)

    async def endpoint(self, request: Request, ns: str, graph: str) -> Response:
        request_id = current_exchange().request_id
        try:
            result = await self.change(request, ns, graph)
        except BodyRejected as rejected:
            result = request_rejection(rejected.reason, request_id=request_id)
        except ScopeDeadlineExpired:
            result = lock_timeout_error(request_id=request_id)
        except DatabaseSnapshotRejected:
            result = dependency_unavailable(
                DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
            )
        except GraphValueRejected:
            result = internal_error(request_id=request_id)
        if isinstance(result, ApiErrorEnvelope):
            return error_response(result, method=request.method)
        return JSONResponse(result.model_dump(mode="json"))

    def register(self, app: FastAPI) -> None:
        app.add_api_route(
            RouteName.GRAPH_DEFAULT.value,
            self.endpoint,
            methods=["PUT"],
            operation_id="set_graph_default",
            response_model=LaunchableGraph,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
            openapi_extra={
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": SetDefaultRequest.model_json_schema()
                        }
                    },
                }
            },
        )
