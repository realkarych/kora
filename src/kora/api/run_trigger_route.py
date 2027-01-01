import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from weakref import WeakValueDictionary

from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kora.api.errors import (
    DependencyRetryContext,
    RequestRejection,
    backlog_full_error,
    definitive_error,
    dependency_unavailable,
    deployment_validation_error,
    internal_error,
    parameter_error,
    request_rejection,
)
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_limits import MAX_REQUEST_BYTES
from kora.api.graph_deployment_route import (
    BodyRejected,
    authorized_namespace,
    read_json_body,
)
from kora.api.graph_services import GraphServices
from kora.api.responses import error_response
from kora.api.run_trigger_limits import START_PREPARATION, START_READ_SECONDS
from kora.cel_eval.thread import Evaluator
from kora.db.graph_deployment_reads import graph_id_by_name
from kora.db.types import NAME_LENGTH
from kora.engine.authorization import NamespaceOperation, permits
from kora.engine.start_acceptance import (
    AcceptanceOutcome,
    BrowserStart,
    ManualStartSelection,
    StartAcceptance,
    StartCandidate,
    StartPreparation,
    StartResult,
    accept_manual_start,
    acquire_manual_start,
)
from kora.engine.start_facts import (
    InstallationRefusal,
    SelectedStartVersion,
    StartFactsResult,
    StartRefusal,
    read_manual_start_facts,
)
from kora.engine.start_records import (
    AcceptedStart,
    PreparedManualStartRequest,
    StartOutcome,
    StartRecordRejected,
    prepare_manual_start_request,
)
from kora.engine.team_execution import TeamExecution
from kora.ir.deployment_checks import DeploymentSelection
from kora.ir.parameter_issue import ParameterIssue
from kora.ir.vcs_ref_json import parameter_float
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope
from kora.models.graphs import GRAPH_VERSION_PREFIX
from kora.models.runs import RUN_PREFIX, AcceptedRun, SkippedRun, TriggerRequest
from kora.protocols.authentication import Principal
from kora.protocols.time import Clock

TriggerHandler = Callable[
    [Request, str, str, TriggerRequest | None, BrowserStart | None], Awaitable[Response]
]
DEFINITIVE: dict[AcceptanceOutcome, ApiErrorCode] = {
    AcceptanceOutcome.MISMATCHED: ApiErrorCode.IDEMPOTENCY_MISMATCH,
    AcceptanceOutcome.REFUSED: ApiErrorCode.FORBIDDEN,
    AcceptanceOutcome.MISSING: ApiErrorCode.NOT_FOUND,
}
UNAVAILABLE_INTERPRETATIONS: frozenset[AcceptanceOutcome] = frozenset(
    {AcceptanceOutcome.UNAVAILABLE, AcceptanceOutcome.RETENTION_UNAVAILABLE}
)
REJECTIONS: dict[StartRefusal, RequestRejection] = {
    StartRefusal.PARAMETERS: RequestRejection.PARAMETERS,
    StartRefusal.SECRETS: RequestRejection.SECRETS,
}


def idempotency_key(request: Request) -> str | None | RequestRejection:
    values = request.headers.getlist("idempotency-key")
    if not values:
        return None
    [value, *duplicates] = values
    if (
        duplicates
        or not 1 <= len(value) <= NAME_LENGTH
        or not all("!" <= character <= "~" for character in value)
    ):
        return RequestRejection.IDEMPOTENCY_KEY
    return value


def public_outcome(outcome: StartOutcome) -> AcceptedRun | SkippedRun:
    if isinstance(outcome, AcceptedStart):
        return AcceptedRun(
            outcome="accepted",
            run_id=RUN_PREFIX + outcome.run_id,
            graph_version_id=GRAPH_VERSION_PREFIX + outcome.graph_version_id,
            status="pending",
        )
    return SkippedRun(outcome="skipped", reason="overlap", run_id=None)


async def prepare_facts(
    selected: SelectedStartVersion,
    request: PreparedManualStartRequest,
    selection: DeploymentSelection,
    key: str,
    team: TeamExecution | None,
    _: Evaluator,
) -> StartFactsResult:
    return read_manual_start_facts(
        selected, request, selection, key=key, limits=START_PREPARATION, team=team
    )


def manual_start_preparation(
    services: GraphServices, request: PreparedManualStartRequest, key: str
) -> StartPreparation:
    async def prepare(
        candidate: StartCandidate, deadline: float
    ) -> StartAcceptance | StartFactsResult | None:
        async with services.preparer.reserve() as reservation:
            if reservation is None:
                return None
            selected = await acquire_manual_start(
                services.database,
                request,
                candidate,
                limits=START_PREPARATION,
                deadline=deadline,
            )
            if isinstance(selected, StartAcceptance):
                return selected

            operation = reservation.run(
                partial(
                    prepare_facts,
                    selected,
                    request,
                    services.selection,
                    key,
                    services.team_execution,
                )
            )
            del selected
            return await operation

    return prepare


def start_response(
    result: StartResult,
    namespace: str,
    request_id: str,
    *,
    show_parameters: bool = False,
) -> ApiErrorEnvelope | Response:
    if result is None:
        return dependency_unavailable(
            DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
        )
    if isinstance(result, ParameterIssue):
        if show_parameters:
            return parameter_error(result, request_id=request_id)
        return request_rejection(RequestRejection.PARAMETERS, request_id=request_id)
    if isinstance(result, InstallationRefusal):
        return deployment_validation_error(result.diagnostics, request_id=request_id)
    if result is StartRefusal.PARAMETERS_UNAVAILABLE:
        return internal_error(request_id=request_id)
    if result is StartRefusal.TEAM_EXECUTION:
        return definitive_error(ApiErrorCode.FORBIDDEN, request_id=request_id)
    if isinstance(result, StartRefusal):
        return request_rejection(REJECTIONS[result], request_id=request_id)
    return _acceptance_response(result, namespace, request_id)


def _acceptance_response(
    result: StartAcceptance, namespace: str, request_id: str
) -> ApiErrorEnvelope | Response:
    outcome = result.outcome
    if outcome in (
        AcceptanceOutcome.STALE,
        AcceptanceOutcome.READ_EXPIRED,
        AcceptanceOutcome.SELECTION_BUSY,
    ):
        return dependency_unavailable(
            DependencyRetryContext.PROVEN_PRE_EFFECT, request_id=request_id
        )
    if outcome in UNAVAILABLE_INTERPRETATIONS:
        return internal_error(request_id=request_id)
    if outcome in DEFINITIVE:
        return definitive_error(DEFINITIVE[outcome], request_id=request_id)
    if outcome is AcceptanceOutcome.FULL and result.limit and result.used is not None:
        return backlog_full_error(
            namespace, result.limit, result.used, request_id=request_id
        )
    if result.response is None:
        raise RuntimeError("A completed start carries its outcome.")
    created = outcome is AcceptanceOutcome.ACCEPTED
    return JSONResponse(
        public_outcome(result.response).model_dump(mode="json"),
        status_code=201 if created else 200,
    )


async def _prepare_trigger(
    services: GraphServices,
    request: Request,
    principal: Principal,
    namespace_name: str,
    graph_name: str,
    body: TriggerRequest | None,
) -> tuple[PreparedManualStartRequest, str] | ApiErrorEnvelope:
    request_id = current_exchange().request_id
    namespace_id = await authorized_namespace(
        services.database, principal, namespace_name, NamespaceOperation.START
    )
    if namespace_id is None:
        return definitive_error(ApiErrorCode.FORBIDDEN, request_id=request_id)
    key = idempotency_key(request)
    if isinstance(key, RequestRejection):
        return request_rejection(key, request_id=request_id)
    if body is None:
        try:
            body = await read_json_body(
                request, TriggerRequest, MAX_REQUEST_BYTES, parse_float=parameter_float
            )
        except BodyRejected as rejected:
            return rejected.envelope(request_id)

    async def graph_unit(connection: AsyncConnection) -> str | None:
        return await graph_id_by_name(connection, namespace_id, graph_name)

    graph_id = await services.database.read(graph_unit)
    if graph_id is None:
        return definitive_error(ApiErrorCode.NOT_FOUND, request_id=request_id)
    try:
        start = await asyncio.to_thread(
            prepare_manual_start_request,
            namespace_id,
            graph_id,
            dict(body.params),
            graph_version_id=None
            if body.graph_version is None
            else body.graph_version.removeprefix(GRAPH_VERSION_PREFIX),
            allow_unenforced_secrets=body.allow_unenforced_secrets,
            rotation_target_id=body.rotation_target_id,
        )
    except StartRecordRejected:
        return request_rejection(RequestRejection.PARAMETERS, request_id=request_id)
    return start, services.identifiers.new() if key is None else key


@dataclass(slots=True, weakref_slot=True)
class _StartGate:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    generation: int = 0


@dataclass(slots=True, repr=False)
class _PendingStart:
    gate: _StartGate
    selection: ManualStartSelection
    principal: Principal
    start: PreparedManualStartRequest
    key: str
    browser: BrowserStart | None
    prepare: StartPreparation
    _acquired: bool = field(default=False, init=False)

    async def _prepare_version(
        self, generation: int, candidate: StartCandidate, deadline: float
    ) -> StartAcceptance | StartFactsResult | None:
        if self._acquired:
            return await self.prepare(candidate, deadline)
        try:
            async with asyncio.timeout_at(deadline):
                await self.gate.lock.acquire()
        except TimeoutError:
            return StartAcceptance(AcceptanceOutcome.READ_EXPIRED)
        self._acquired = True
        if generation != self.gate.generation:
            refreshed = await self.selection.select(
                self.principal,
                self.start,
                self.key,
                deadline=deadline,
                browser=self.browser,
            )
            if isinstance(refreshed, StartAcceptance):
                return refreshed
            candidate = refreshed
        return await self.prepare(candidate, deadline)

    async def accept(self, services: GraphServices, clock: Clock) -> StartResult:
        try:
            return await accept_manual_start(
                self.selection,
                self.principal,
                self.start,
                self.key,
                partial(self._prepare_version, self.gate.generation),
                deadline=asyncio.get_running_loop().time() + START_READ_SECONDS,
                identifiers=services.identifiers,
                clock=clock.now,
                browser=self.browser,
            )
        finally:
            if self._acquired:
                self.gate.generation += 1
                self.gate.lock.release()


def trigger_handler(
    services: GraphServices, clock: Clock, *, team: bool = False
) -> TriggerHandler:
    selection = services.start_selection(clock)
    pending: WeakValueDictionary[tuple[str, str, str], _StartGate] = (
        WeakValueDictionary()
    )

    async def trigger(
        request: Request,
        ns: str,
        graph: str,
        body: TriggerRequest | None,
        browser: BrowserStart | None,
    ) -> Response:
        exchange = current_exchange()
        principal = exchange.principal
        if principal is None:
            raise RuntimeError("A start requires an authenticated principal.")
        if (
            (browser is not None and not team)
            or team
            and (
                services.team_execution is None
                or services.team_execution.confirmed() is not True
            )
        ):
            return error_response(
                definitive_error(
                    ApiErrorCode.FORBIDDEN, request_id=exchange.request_id
                ),
                method=request.method,
            )
        prepared = await _prepare_trigger(services, request, principal, ns, graph, body)
        if isinstance(prepared, ApiErrorEnvelope):
            return error_response(prepared, method=request.method)
        start, key = prepared
        identity = start.identity
        gate_key = "" if services.selection.personal else key
        scope = (identity.namespace_id, identity.graph_id, gate_key)
        submission = _PendingStart(
            pending.setdefault(scope, _StartGate()),
            selection,
            principal,
            start,
            key,
            browser,
            manual_start_preparation(services, start, key),
        )
        result = start_response(
            await submission.accept(services, clock),
            ns,
            exchange.request_id,
            show_parameters=permits(
                principal, identity.namespace_id, NamespaceOperation.READ
            ),
        )
        if isinstance(result, ApiErrorEnvelope):
            return error_response(result, method=request.method)
        return result

    return trigger
