import asyncio
from dataclasses import dataclass

from fastapi import FastAPI
from sqlalchemy import literal, select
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
from kora.db.graph_defaults import default_number, save_graph_default
from kora.db.graph_value_json import GraphValueRejected
from kora.db.tables import api_token, graph, graph_version, graph_version_read_admission
from kora.db.team_authentication import TeamDirectory
from kora.db.tokens import REVOKED
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.locks import Scope, ScopeDeadlineExpired, ScopeKind, TransitionLocks
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.graphs import GRAPH_VERSION_PREFIX
from kora.models.launchable_graphs import LaunchableGraph, SetDefaultRequest
from kora.protocols.authentication import Authenticator, Principal
from kora.protocols.time import Clock


@dataclass(frozen=True)
class GraphDefaultRoute:
    catalog: LaunchableGraphsRoute
    clock: Clock
    team: bool
    authenticator: Authenticator

    async def authorized(
        self, writer: AsyncConnection, principal: Principal, namespace_id: str
    ) -> bool:
        if self.team:
            return await TeamDirectory().permits_mutation(
                writer,
                principal.owner,
                principal.token_id,
                namespace_id,
                "editor",
                self.clock.now,
                lock=True,
            )
        token = api_token.c
        with await writer.execute(
            select(token.namespaces, token.expires_at)
            .where(
                token.id == principal.token_id,
                token.owner == principal.owner,
                token.kind == "user",
            )
            .with_for_update(read=True)
        ) as result:
            row = result.one_or_none()
        if row is None:
            return False
        grants, expires = row
        if expires is not None and (expires == REVOKED or self.clock.now() >= expires):
            return False
        current = Principal.model_validate(
            principal.model_dump() | {"namespaces": grants}
        )
        return permits(current, namespace_id, NamespaceOperation.PUBLISH)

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
            checked = await self.catalog.checked_details(
                reader, ns, GraphResourceScope(namespace_id, graph_id, target), selected
            )
            if isinstance(checked, ApiErrorCode):
                if checked is ApiErrorCode.UNAVAILABLE:
                    return dependency_unavailable(
                        DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
                    )
                if checked is ApiErrorCode.INTERNAL:
                    return internal_error(request_id=request_id)
                return definitive_error(checked, request_id=request_id)
            digests = checked.digests
            del checked

        async def unit(writer: AsyncConnection) -> LaunchableGraph | ApiErrorEnvelope:
            await TransitionLocks(writer).acquire_scopes(
                (
                    Scope(ScopeKind.NAMESPACE, (namespace_id,)),
                    Scope(ScopeKind.GRAPH, (graph_id,)),
                ),
                deadline=deadline,
            )
            version = graph_version.c
            eligible = await writer.scalar(
                select(version.id)
                .join(graph, graph.c.id == version.graph_id)
                .join(
                    graph_version_read_admission,
                    graph_version_read_admission.c.graph_version_id == version.id,
                )
                .where(
                    graph.c.namespace_id == namespace_id,
                    graph.c.id == graph_id,
                    graph.c.name == name,
                    version.id == target,
                    version.number == selected.number,
                    version.status == "active",
                    version.value_encoding_version == 1,
                    graph_version_read_admission.c.format_version == 1,
                    version.ir_digest == digests.ir_digest,
                    version.execution_contract_digest
                    == digests.execution_contract_digest,
                    version.deployment_digest == digests.deployment_digest,
                )
                .with_for_update(read=True)
            )
            if not await self.authorized(writer, authority, namespace_id):
                return forbidden
            if eligible is None:
                return missing
            matches = await writer.scalar(
                select(version.id).where(
                    version.graph_id == graph_id,
                    version.id == expected,
                    version.number == default_number(literal(graph_id)),
                )
            )
            if matches is None:
                return definitive_error(ApiErrorCode.CONFLICT, request_id=request_id)
            if target != expected:
                await save_graph_default(
                    writer, graph_id, selected.number, self.clock.now()
                )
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
