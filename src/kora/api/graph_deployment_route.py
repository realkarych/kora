import json
import re
from collections.abc import Awaitable, Callable
from typing import TypeVar, cast

from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response

from kora.api.errors import (
    DependencyRetryContext,
    RequestRejection,
    definitive_error,
    dependency_unavailable,
    deployment_validation_error,
    internal_error,
    parameter_error,
    request_rejection,
)
from kora.api.exchange import current_exchange
from kora.api.graph_deployment import (
    DeploymentFindings,
    DeploymentRefusal,
    PreparedDeployment,
)
from kora.api.graph_deployment_limits import MAX_REQUEST_BYTES
from kora.api.graph_deployment_writer import (
    GraphDeploymentTarget,
    NamespacePolicyChanged,
    PublicationRefused,
    publish_graph_deployment,
)
from kora.api.graph_services import GraphServices
from kora.api.responses import error_response
from kora.cel_eval.errors import EvaluatorUnavailable
from kora.db.connection import Database
from kora.db.namespace_reads import (
    granted_namespace_id,
    read_namespace_secret_policy,
)
from kora.db.protection import GraphProtected
from kora.engine.authorization import NamespaceOperation, authorized_namespace_ids
from kora.engine.graph_command_manifests import GraphDeploymentSelectors
from kora.ir.agent_secrets import NamespaceSecretPolicy
from kora.ir.parameter_issue import ParameterIssue
from kora.ir.vcs_ref_json import (
    NumericParameterError,
    finite_float,
    refuse_constant,
    unique_object,
)
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.graphs import GRAPH_VERSION_PREFIX, DeployRequest, DeployResponse
from kora.protocols.authentication import Principal
from kora.protocols.publisher import PublisherRefused
from kora.protocols.time import Clock

Body = TypeVar("Body", bound=BaseModel)


class BodyRejected(ValueError):
    def __init__(
        self, reason: RequestRejection, issue: ParameterIssue | None = None
    ) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.issue = issue

    def envelope(self, request_id: str) -> ApiErrorEnvelope:
        if self.issue is not None:
            return parameter_error(self.issue, request_id=request_id)
        return request_rejection(self.reason, request_id=request_id)


async def read_bytes(request: Request, max_bytes: int) -> bytes:
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(chunk) > max_bytes - len(body):
                raise BodyRejected(RequestRejection.BYTE_LIMIT)
            body.extend(chunk)
    except ClientDisconnect:
        raise BodyRejected(RequestRejection.INCOMPLETE_BODY) from None
    return bytes(body)


def _numeric_path(
    value: object, issue: ParameterIssue, path: str = "params"
) -> str | None:
    if value is issue:
        return path
    if isinstance(value, dict):
        for key, item in cast("dict[str, object]", value).items():
            if len(path) + len(key) >= 256 or not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]{0,63}", key
            ):
                if _numeric_path(item, issue, path) is not None:
                    return path
            elif (found := _numeric_path(item, issue, f"{path}.{key}")) is not None:
                return found
    elif isinstance(value, list):
        for index, item in enumerate(cast("list[object]", value)):
            child = f"{path}[{index}]"
            if (found := _numeric_path(item, issue, child)) is not None:
                return found if index <= 999999 and len(child) <= 256 else path
    return None


def decode_json_body(
    body: bytes,
    *,
    parse_float: Callable[[str], float] = finite_float,
    webhook: bool = False,
) -> object:
    issue: ParameterIssue | None = None

    def number(token: str) -> float | ParameterIssue | None:
        nonlocal issue
        if issue is not None:
            return None
        try:
            return parse_float(token)
        except NumericParameterError as error:
            issue = ParameterIssue("params", error.rule, error.expected)
            return issue

    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise BodyRejected(RequestRejection.INVALID_ENCODING) from None
    try:
        parsed: object = json.loads(
            text,
            object_pairs_hook=unique_object,
            parse_constant=refuse_constant,
            parse_float=number,
        )
    except (ValueError, RecursionError):
        raise BodyRejected(RequestRejection.MALFORMED_JSON) from None
    if issue is not None:
        params = parsed
        if not webhook:
            if not isinstance(parsed, dict):
                raise BodyRejected(RequestRejection.MALFORMED_JSON)
            params = cast("dict[str, object]", parsed).get("params")
        try:
            path = _numeric_path(params, issue)
        except RecursionError:
            path = None
        if path is None:
            raise BodyRejected(RequestRejection.MALFORMED_JSON)
        raise BodyRejected(
            RequestRejection.PARAMETERS,
            ParameterIssue(path, issue.rule, issue.expected),
        )
    return parsed


async def read_json_body(
    request: Request,
    model: type[Body],
    max_bytes: int,
    *,
    parse_float: Callable[[str], float] = finite_float,
) -> Body:
    parsed = decode_json_body(
        await read_bytes(request, max_bytes), parse_float=parse_float
    )
    try:
        return model.model_validate(parsed)
    except ValidationError:
        raise BodyRejected(RequestRejection.FRAMEWORK_SHAPE) from None


async def authorized_namespace(
    database: Database, principal: Principal, name: str, operation: NamespaceOperation
) -> str | None:
    granted = authorized_namespace_ids(principal, operation)

    async def unit(connection: AsyncConnection) -> str | None:
        return await granted_namespace_id(connection, name, granted)

    return await database.read(unit)


async def namespace_secret_policy(
    database: Database, namespace_id: str
) -> NamespaceSecretPolicy:
    async def unit(connection: AsyncConnection) -> NamespaceSecretPolicy:
        return await read_namespace_secret_policy(connection, namespace_id)

    return await database.read(unit)


DeploymentHandler = Callable[[Request, str, str], Awaitable[Response]]
REFUSALS: dict[DeploymentRefusal, RequestRejection] = {
    DeploymentRefusal.DOCUMENT: RequestRejection.DOCUMENT,
    DeploymentRefusal.TOO_LARGE: RequestRejection.BYTE_LIMIT,
    DeploymentRefusal.SELECTORS: RequestRejection.SELECTORS,
}


async def check_submission(
    services: GraphServices,
    namespace_id: str,
    namespace_name: str,
    graph: str,
    body: DeployRequest,
) -> PreparedDeployment | DeploymentFindings | ApiErrorEnvelope:
    request_id = current_exchange().request_id
    selectors = GraphDeploymentSelectors(
        authorized_namespace_name=namespace_name,
        route_graph=graph,
        request_graph=body.graph,
    )
    policy = await namespace_secret_policy(services.database, namespace_id)
    try:
        outcome = await services.preparer.prepare(
            dict(body.ir), selectors, services.selection, policy
        )
    except EvaluatorUnavailable:
        return dependency_unavailable(
            DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
        )
    if outcome is DeploymentRefusal.INCOMPLETE:
        return internal_error(request_id=request_id)
    if outcome is DeploymentRefusal.BUSY:
        return dependency_unavailable(
            DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
        )
    if isinstance(outcome, DeploymentRefusal):
        return request_rejection(REFUSALS[outcome], request_id=request_id)
    team = services.team_execution
    plan = team.publication if team is not None else None
    if (
        plan is not None
        and plan.grant.namespace_id == namespace_id
        and isinstance(outcome, PreparedDeployment)
        and plan.deployment_digest == outcome.inputs.logical.digests.deployment_digest
    ):
        try:
            async with services.database.read_snapshot() as reader:
                await plan.check(reader)
        except PublisherRefused:
            return definitive_error(ApiErrorCode.FORBIDDEN, request_id=request_id)
    return outcome


async def prepare_submission(
    services: GraphServices,
    namespace_id: str,
    namespace_name: str,
    graph: str,
    body: DeployRequest,
) -> PreparedDeployment | ApiErrorEnvelope:
    outcome = await check_submission(
        services, namespace_id, namespace_name, graph, body
    )
    if isinstance(outcome, DeploymentFindings):
        return deployment_validation_error(
            outcome.diagnostics, request_id=current_exchange().request_id
        )
    return outcome


async def read_submission(
    services: GraphServices,
    request: Request,
    principal: Principal,
    namespace_name: str,
) -> tuple[str, DeployRequest] | ApiErrorEnvelope:
    request_id = current_exchange().request_id
    namespace_id = await authorized_namespace(
        services.database, principal, namespace_name, NamespaceOperation.PUBLISH
    )
    if namespace_id is None:
        return definitive_error(ApiErrorCode.FORBIDDEN, request_id=request_id)
    if services.preparer.write_busy():
        return dependency_unavailable(
            DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
        )
    try:
        body = await read_json_body(request, DeployRequest, MAX_REQUEST_BYTES)
    except BodyRejected as rejected:
        return request_rejection(rejected.reason, request_id=request_id)
    return namespace_id, body


async def _deploy(
    services: GraphServices,
    clock: Clock,
    request: Request,
    principal: Principal,
    names: tuple[str, str],
    team: bool,
) -> ApiErrorEnvelope | Response:
    request_id = current_exchange().request_id
    namespace_name, graph = names
    submission = await read_submission(services, request, principal, namespace_name)
    if isinstance(submission, ApiErrorEnvelope):
        return submission
    namespace_id, body = submission
    outcome = await prepare_submission(
        services, namespace_id, namespace_name, graph, body
    )
    if isinstance(outcome, ApiErrorEnvelope):
        return outcome
    try:
        published = await publish_graph_deployment(
            services.database,
            outcome,
            GraphDeploymentTarget(namespace_id, principal, clock if team else None),
            identifiers=services.identifiers,
            at=clock.now(),
        )
    except (PublicationRefused, GraphProtected):
        return definitive_error(ApiErrorCode.FORBIDDEN, request_id=request_id)
    except NamespacePolicyChanged:
        return dependency_unavailable(
            DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
        )
    digests = published.digests
    response = DeployResponse(
        graph_version_id=GRAPH_VERSION_PREFIX + published.graph_version_id,
        number=published.number,
        ir_digest=digests.ir_digest,
        execution_contract_digest=digests.execution_contract_digest,
        deployment_digest=digests.deployment_digest,
        reused=published.reused,
        warnings=outcome.warnings.warnings,
    )
    return JSONResponse(
        response.model_dump(mode="json"), status_code=200 if published.reused else 201
    )


def deployment_handler(
    services: GraphServices, clock: Clock, *, team: bool = False
) -> DeploymentHandler:
    async def deploy(request: Request, ns: str, graph: str) -> Response:
        principal = current_exchange().principal
        if principal is None:
            raise RuntimeError("A deployment requires an authenticated principal.")
        result = await _deploy(services, clock, request, principal, (ns, graph), team)
        if isinstance(result, ApiErrorEnvelope):
            return error_response(result, method=request.method)
        return result

    return deploy
