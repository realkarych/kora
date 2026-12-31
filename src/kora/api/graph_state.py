from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kora.api.exchange import current_exchange
from kora.api.graph_deployment_route import DeploymentHandler, authorized_namespace
from kora.api.run_event_route import refusal
from kora.db.connection import Database
from kora.db.graph_deployment_reads import graph_id_by_name
from kora.db.graph_state import read_rotation, read_state
from kora.engine.authorization import NamespaceOperation
from kora.models.errors import ApiErrorCode


def graph_state_handler(database: Database, *, rotation: bool) -> DeploymentHandler:
    async def inspect(request: Request, ns: str, graph: str) -> Response:
        principal = current_exchange().principal
        if (
            principal is None
            or principal.team_grants
            or any(
                key in request.headers for key in ("cookie", "origin", "sec-fetch-site")
            )
        ):
            return refusal(ApiErrorCode.FORBIDDEN)
        if request.scope.get("query_string"):
            return refusal(ApiErrorCode.VALIDATION)
        namespace = await authorized_namespace(
            database, principal, ns, NamespaceOperation.RESULT
        )
        if namespace is None:
            return refusal(ApiErrorCode.FORBIDDEN)
        async with database.read_snapshot() as connection:
            identity = await graph_id_by_name(connection, namespace, graph)
            if identity is None:
                return refusal(ApiErrorCode.NOT_FOUND)
            read = read_rotation if rotation else read_state
            data = await read(connection, namespace, identity, graph)
        return refusal(ApiErrorCode.NOT_FOUND) if data is None else JSONResponse(data)

    return inspect
