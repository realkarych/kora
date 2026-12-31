import asyncio
from dataclasses import dataclass
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kora.api.errors import (
    DependencyRetryContext,
    RequestRejection,
    definitive_error,
    dependency_unavailable,
    deployment_validation_error,
    internal_error,
    request_rejection,
)
from kora.api.exchange import current_exchange
from kora.api.graph_deployment import DeploymentFindings, UnsupportedDeployment
from kora.api.graph_deployment_route import (
    DeploymentHandler,
    check_submission,
    read_submission,
)
from kora.api.graph_services import GraphServices
from kora.api.responses import error_response
from kora.api.run_trigger_limits import START_READ_SECONDS
from kora.db.connection import DatabaseSnapshotFailure, DatabaseSnapshotRejected
from kora.db.graph_deployment_reads import graph_id_by_name
from kora.db.namespace_reads import (
    InvalidNamespacePolicy,
    granted_namespace_id,
    read_namespace_secret_policy,
)
from kora.db.reads import namespace_by_id, token_by_id, worker_by_id
from kora.db.team_authentication import TeamAuthorityInvalid, TeamDirectory
from kora.db.tokens import REVOKED
from kora.db.worker_registration import current_registration
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.engine.namespace_policy import NamespacePolicyRefused, checked_policy
from kora.engine.team_execution import supported_attempt_policy
from kora.ir.deployment_checks import merge_diagnostics
from kora.ir.document import GraphDocument
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope, ValidationResult
from kora.models.preflight import AccountStatus, ExecutorEvidence, PreflightResponse
from kora.protocols.authentication import Principal
from kora.protocols.time import Clock


@dataclass(frozen=True, slots=True)
class _Editor:
    operator: bool
    expires: datetime | None

    def active(self, clock: Clock) -> bool:
        return self.expires is None or (
            self.expires != REVOKED and clock.now() < self.expires
        )


async def _editor(
    connection: AsyncConnection, principal: Principal, namespace_id: str, *, team: bool
) -> _Editor | None:
    if team:
        access = await TeamDirectory().candidate_access(
            connection, principal.owner, namespace_id, principal.token_id, lock=False
        )
        if access is None or not access.editor:
            return None
        return _Editor(access.operator, access.expires_at)
    token = await token_by_id(connection, principal.token_id)
    if token is None or token.owner != principal.owner or token.kind != "user":
        return None
    current = Principal.model_validate(
        principal.model_dump() | {"namespaces": token.namespaces}
    )
    if not permits(current, namespace_id, NamespaceOperation.PUBLISH):
        return None
    return _Editor(
        permits(current, namespace_id, NamespaceOperation.START), token.expires_at
    )


async def _account(
    connection: AsyncConnection, namespace_id: str, graph: str
) -> AccountStatus:
    graph_id = await graph_id_by_name(connection, namespace_id, graph)
    if graph_id is None:
        return AccountStatus.REQUIRES_PUBLICATION
    try:
        await GraphAccounts().require_for_skip(
            connection, namespace_id, graph_id, lock=False
        )
    except GraphAccountRejected:
        return AccountStatus.UNAVAILABLE
    return AccountStatus.ENABLED


async def _executor(
    connection: AsyncConnection, namespace_id: str, services: GraphServices
) -> ExecutorEvidence:
    selection, team = services.selection, services.team_execution
    if selection.personal:
        return ExecutorEvidence.PERSONAL_UNVERIFIED
    if team is None or team.namespace_id is None:
        return ExecutorEvidence.UNBOUND
    if (
        team.namespace_id != namespace_id
        or team.runtime != selection.runtime_name
        or team.harness != selection.harness
        or team.local_team != selection.local_team
        or team.repository_grants != selection.repository_grants
    ):
        return ExecutorEvidence.MISMATCH
    if team.confirmed() is not True:
        return ExecutorEvidence.INACTIVE
    namespace = await namespace_by_id(connection, namespace_id)
    if namespace is None or not supported_attempt_policy(
        checked_policy(namespace.policy), installed_team=True
    ):
        return ExecutorEvidence.UNSUPPORTED_POLICY
    if not await team.available_for(connection, namespace_id, lock=False):
        return ExecutorEvidence.AUTHORITY_UNAVAILABLE
    worker = await worker_by_id(connection, team.worker_id)
    if (
        worker is None
        or await current_registration(
            connection,
            team.worker_id,
            worker.token_id,
            team.runtime,
            team.execution_domain_id,
            team.incarnation_id,
        )
        is None
    ):
        return ExecutorEvidence.NOT_REGISTERED
    if team.confirmed() is not True:
        return ExecutorEvidence.INACTIVE
    if (
        team.recorded_profile is not None
        or team.recorded_supervisor is not None
        or selection.recorded_codex
    ):
        return ExecutorEvidence.RECORDED_ONLY
    return ExecutorEvidence.REGISTRATION_ONLY


async def _preflight(
    services: GraphServices,
    clock: Clock,
    request: Request,
    ns: str,
    graph: str,
    *,
    team: bool,
) -> PreflightResponse | ApiErrorEnvelope:
    exchange = current_exchange()
    principal, request_id = exchange.principal, exchange.request_id
    forbidden = definitive_error(ApiErrorCode.FORBIDDEN, request_id=request_id)
    if (
        principal is None
        or team != bool(principal.team_grants)
        or any(
            header in request.headers
            for header in ("cookie", "origin", "sec-fetch-site")
        )
    ):
        return forbidden
    submission = await read_submission(services, request, principal, ns)
    if isinstance(submission, ApiErrorEnvelope):
        return submission
    if request.scope.get("query_string"):
        return request_rejection(RequestRejection.SELECTORS, request_id=request_id)
    namespace_id, body = submission
    outcome = await check_submission(services, namespace_id, ns, graph, body)
    if isinstance(outcome, ApiErrorEnvelope):
        return outcome
    deadline = asyncio.get_running_loop().time() + START_READ_SECONDS
    async with services.database.read_snapshot(deadline=deadline) as connection:
        if await granted_namespace_id(connection, ns, (namespace_id,)) is None:
            return forbidden
        editor = await _editor(connection, principal, namespace_id, team=team)
        if editor is None or not editor.active(clock):
            return forbidden
        if isinstance(outcome, UnsupportedDeployment):
            diagnostics, digest = outcome.diagnostics, outcome.ir_digest
        elif isinstance(outcome, DeploymentFindings):
            return deployment_validation_error(
                outcome.diagnostics, request_id=request_id
            )
        else:
            diagnostics, digest = (
                outcome.warnings,
                outcome.inputs.logical.digests.ir_digest,
            )
        if (
            await read_namespace_secret_policy(connection, namespace_id)
            != outcome.secret_policy
        ):
            return dependency_unavailable(
                DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
            )
        executor = await _executor(connection, namespace_id, services)
    account = AccountStatus.NOT_REQUIRED
    if team:
        async with services.database.read_snapshot(deadline=deadline) as connection:
            editor = await _editor(connection, principal, namespace_id, team=True)
            if editor is None or not editor.active(clock):
                return forbidden
            account = await _account(connection, namespace_id, graph)
    if not editor.active(clock):
        return forbidden
    if services.capability_check is not None and not team and not diagnostics.errors:
        local = await asyncio.to_thread(
            services.capability_check, GraphDocument.model_validate(dict(body.ir))
        )
        diagnostics = merge_diagnostics((diagnostics, local))
    return PreflightResponse(
        installation=ValidationResult.from_collection(diagnostics),
        ir_digest=digest,
        operator=editor.operator,
        account=account,
        executor=executor,
    )


def preflight_handler(
    services: GraphServices, clock: Clock, *, team: bool = False
) -> DeploymentHandler:
    async def preflight(request: Request, ns: str, graph: str) -> Response:
        request_id = current_exchange().request_id
        try:
            result = await _preflight(services, clock, request, ns, graph, team=team)
        except DatabaseSnapshotRejected as error:
            if error.reason is DatabaseSnapshotFailure.DEADLINE:
                result = definitive_error(ApiErrorCode.CONFLICT, request_id=request_id)
            else:
                result = dependency_unavailable(
                    DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
                )
        except (
            InvalidNamespacePolicy,
            NamespacePolicyRefused,
            TeamAuthorityInvalid,
            ValidationError,
        ):
            result = internal_error(request_id=request_id)
        if isinstance(result, ApiErrorEnvelope):
            return error_response(result, method=request.method)
        return JSONResponse(result.model_dump(mode="json"))

    return preflight
