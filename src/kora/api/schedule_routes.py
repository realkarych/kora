import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response

from kora.api.authentication import authenticate_route
from kora.api.errors import (
    DependencyRetryContext,
    RequestRejection,
    definitive_error,
    dependency_unavailable,
    internal_error,
    parameter_error,
)
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_limits import MAX_REQUEST_BYTES
from kora.api.graph_deployment_route import (
    BodyRejected,
    authorized_namespace,
    decode_json_body,
    read_bytes,
)
from kora.api.graph_services import GraphServices
from kora.api.responses import error_response
from kora.api.routes import RouteName
from kora.api.run_trigger_limits import START_READ_SECONDS
from kora.api.run_trigger_route import start_response
from kora.api.weekly import ScheduleChange, ScheduleSpec, read_binding, validate_start
from kora.db.graph_deployment_reads import graph_id_by_name
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.cron_expr import InvalidCron
from kora.engine.graph_accounts import GraphAccountRejected
from kora.engine.start_facts import ManualStartFacts
from kora.engine.start_records import prepare_manual_start_request
from kora.engine.weekly import InvalidTimezone
from kora.ir.parameter_issue import ParameterIssue, ParameterRule
from kora.ir.vcs_ref_json import parameter_float
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.graphs import GRAPH_VERSION_PREFIX
from kora.models.schedules import Action, Schedule, ScheduleRequest, ScheduleResponse
from kora.protocols.authentication import Authenticator
from kora.protocols.time import Clock

INVALID_CRON = ParameterIssue(
    "cron", ParameterRule.INVALID_CRON, "valid five-field cron expression or macro"
)
INVALID_TIMEZONE = ParameterIssue(
    "timezone", ParameterRule.INVALID_TIMEZONE, "valid IANA timezone"
)
_SETTING_ISSUES: dict[tuple[str | int, ...], ParameterIssue] = {
    ("cron",): INVALID_CRON,
    ("timezone",): INVALID_TIMEZONE,
    ("misfire",): ParameterIssue("misfire", ParameterRule.ENUM, "skip or fire_once"),
    ("misfire_grace_seconds",): ParameterIssue(
        "misfire_grace_seconds", ParameterRule.INVALID_INTERVAL, "60 to 86400 seconds"
    ),
}


async def _cron_request(request: Request) -> ScheduleRequest:
    parsed = decode_json_body(
        await read_bytes(request, MAX_REQUEST_BYTES), parse_float=parameter_float
    )
    try:
        return ScheduleRequest.model_validate(parsed)
    except ValidationError as error:
        for issue in error.errors(include_input=False, include_context=False):
            problem = _SETTING_ISSUES.get(issue["loc"])
            if problem is not None:
                raise BodyRejected(RequestRejection.PARAMETERS, problem) from None
        raise BodyRejected(RequestRejection.FRAMEWORK_SHAPE) from None


@dataclass(frozen=True)
class ScheduleRoutes:
    services: GraphServices
    clock: Clock
    team: bool
    authenticator: Authenticator

    async def run(
        self, request: Request, ns: str, graph: str, action: Action
    ) -> ApiErrorEnvelope | ScheduleResponse:
        exchange = current_exchange()
        principal, request_id = exchange.principal, exchange.request_id
        forbidden = definitive_error(ApiErrorCode.FORBIDDEN, request_id=request_id)
        missing = definitive_error(ApiErrorCode.NOT_FOUND, request_id=request_id)
        if principal is None or (
            action != "show" and not self.team and not principal.platform
        ):
            return forbidden
        database = self.services.database
        operation = (
            NamespaceOperation.READ if action == "show" else NamespaceOperation.START
        )
        namespace_id = await authorized_namespace(database, principal, ns, operation)
        if namespace_id is None:
            return forbidden
        if request.scope["query_string"]:
            raise BodyRejected(RequestRejection.SELECTORS)
        body = None
        if action == "set":
            if self.team and self.services.team_execution is None:
                return forbidden
            body = await _cron_request(request)
        deadline = asyncio.get_running_loop().time() + START_READ_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                if body is None:
                    async for chunk in request.stream():
                        if chunk:
                            raise BodyRejected(RequestRejection.FRAMEWORK_SHAPE)
                authority = await authenticate_route(
                    request,
                    self.authenticator,
                    self.clock,
                    "user",
                    current_authority=True,
                )
        except ClientDisconnect:
            raise BodyRejected(RequestRejection.INCOMPLETE_BODY) from None
        except TimeoutError:
            return dependency_unavailable(
                DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
            )
        if isinstance(authority, ApiErrorEnvelope):
            return authority
        if (
            authority.owner != principal.owner
            or authority.token_id != principal.token_id
            or not permits(authority, namespace_id, operation)
            or (action != "show" and not self.team and not authority.platform)
        ):
            return forbidden
        principal = authority
        async with database.read_snapshot(deadline=deadline) as reader:
            graph_id = await graph_id_by_name(reader, namespace_id, graph)
            if graph_id is None:
                return missing
            if action == "show":
                current = await read_binding(reader, namespace_id, graph_id, self.team)
                return ScheduleResponse(items=()) if current is None else current.view()

        change = ScheduleChange(
            self.services, self.clock, principal, namespace_id, graph_id, self.team
        )
        spec = None
        facts = None
        if body is not None:
            try:
                start = await asyncio.to_thread(
                    prepare_manual_start_request,
                    namespace_id,
                    graph_id,
                    dict(body.params),
                    graph_version_id=body.graph_version.removeprefix(
                        GRAPH_VERSION_PREFIX
                    ),
                )
                spec = ScheduleSpec(
                    version=1,
                    namespace_id=namespace_id,
                    graph_id=graph_id,
                    owner=principal.owner,
                    token_id=principal.token_id,
                    team=self.team,
                    schedule=Schedule.model_validate(
                        body.model_dump(exclude={"params"})
                    ),
                    params_json=start.parameter_bytes().decode(),
                    request_digest=start.identity.request_digest,
                )
                spec.next_after(self.clock.now())
            except InvalidCron:
                return parameter_error(INVALID_CRON, request_id=request_id)
            except InvalidTimezone:
                return parameter_error(INVALID_TIMEZONE, request_id=request_id)
            except ValueError:
                raise BodyRejected(RequestRejection.PARAMETERS) from None
            result = await validate_start(
                self.services,
                self.clock,
                principal,
                start,
                self.services.identifiers.new(),
                asyncio.get_running_loop().time() + START_READ_SECONDS,
            )
            if not isinstance(result, ManualStartFacts):
                error = start_response(
                    result,
                    ns,
                    request_id,
                    show_parameters=permits(
                        principal, namespace_id, NamespaceOperation.READ
                    ),
                )
                return (
                    error
                    if isinstance(error, ApiErrorEnvelope)
                    else internal_error(request_id=request_id)
                )
            facts = result

        async def unit(writer: AsyncConnection) -> ScheduleResponse | None:
            return await change.apply(writer, action, spec, facts)

        try:
            return await database.run(unit) or missing
        except GraphAccountRejected:
            return forbidden

    def handler(
        self, action: Action
    ) -> Callable[[Request, str, str], Awaitable[Response]]:
        async def endpoint(request: Request, ns: str, graph: str) -> Response:
            try:
                result = await self.run(request, ns, graph, action)
            except BodyRejected as rejected:
                result = rejected.envelope(current_exchange().request_id)
            if isinstance(result, ApiErrorEnvelope):
                return error_response(result, method=request.method)
            return JSONResponse(result.model_dump(mode="json"))

        return endpoint

    def register(self, app: FastAPI) -> None:
        operations: tuple[tuple[Action, RouteName, str], ...] = (
            ("show", RouteName.TRIGGERS, "GET"),
            ("set", RouteName.CRON, "PUT"),
            ("pause", RouteName.PAUSE_CRON, "POST"),
            ("resume", RouteName.RESUME_CRON, "POST"),
        )
        for action, path, method in operations:
            app.add_api_route(
                path.value,
                self.handler(action),
                methods=[method],
                operation_id=f"{action}_cron_schedule",
                response_model=ScheduleResponse,
                responses={
                    status: {"model": ApiErrorEnvelope}
                    for status in (401, 403, 404, 422, 500, 503)
                },
                openapi_extra={
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": ScheduleRequest.model_json_schema()
                            }
                        },
                    }
                }
                if action == "set"
                else None,
            )
