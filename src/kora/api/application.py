from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from typing import Literal, cast

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from kora.api.action_status import RunActionsRoute
from kora.api.artifact_routes import (
    ArtifactDetailRoute,
    ArtifactLineageRoute,
    RunArtifactsRoute,
)
from kora.api.attempt_trace import AttemptTraceRoute
from kora.api.authentication import authenticate_route, request_info
from kora.api.benchmark_provider import BenchmarkProvider, RemoteBenchmark
from kora.api.bound_inbox import BoundInboxRoutes
from kora.api.candidates import CandidateRoutes
from kora.api.console_routes import (
    BROWSER_HEADERS,
    ConsoleRoutes,
    console_error,
)
from kora.api.console_session_page import register_session_page, take_session_query
from kora.api.errors import RequestRejection, definitive_error, request_rejection
from kora.api.eval_compare import EvalCompareRoute
from kora.api.evaluations import EvaluationRoutes
from kora.api.exchange import ApiExchange, current_exchange, method_of
from kora.api.experiments import ExperimentRoutes
from kora.api.graph_default_route import GraphDefaultRoute
from kora.api.graph_deployment_route import deployment_handler
from kora.api.graph_preflight import preflight_handler
from kora.api.graph_protection import ProtectionSettings
from kora.api.graph_services import GraphServices
from kora.api.graph_state import graph_state_handler
from kora.api.inbox import InboxRoutes
from kora.api.judge_worker import JudgeInstallation, TeamJudgePeer
from kora.api.launchable_graphs import LaunchableGraphsRoute
from kora.api.personal_inbox import PersonalInboxRoutes
from kora.api.private_registration import PRIVATE_EXCHANGE, PrivateRegistration
from kora.api.responses import (
    error_response,
    framework_error,
    unexpected_error,
    validation_error,
)
from kora.api.review_judge import Provider, RemoteJudge
from kora.api.routes import (
    CONSOLE_ROUTES,
    PROTECTED_ROUTES,
    RECOGNIZED_METHODS,
    WEBHOOK_MANAGEMENT,
    WORKER_AGENT_ROUTES,
    ActiveCatalog,
    RouteName,
)
from kora.api.run_cancellation import RunCancellationRoutes
from kora.api.run_cost_route import RunCostRoute
from kora.api.run_event_route import RunEventRoute
from kora.api.run_inputs_route import RunInputsRoute
from kora.api.run_list_route import RunListRoute
from kora.api.run_patches import RunPatchesRoute
from kora.api.run_result_route import RunResultRoute
from kora.api.run_review import ReviewRoutes
from kora.api.run_trigger_route import trigger_handler
from kora.api.schedule_routes import ScheduleRoutes
from kora.api.team_admin_routes import TeamAdminRoutes
from kora.api.team_routes import TeamRoutes
from kora.api.webhook_auth import WebhookKey
from kora.api.webhook_routes import WebhookRoutes
from kora.api.worker_agent_http import WorkerAgentHttpRoute
from kora.api.worker_claims_route import WorkerClaimsRoute
from kora.api.worker_heartbeat_route import WorkerHeartbeatRoute
from kora.api.worker_history_route import WorkerHistoryRoute
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.api.worker_usage_route import WorkerUsageRoute
from kora.api.worktrees import WorktreePruner
from kora.db.types import NAME_LENGTH
from kora.engine.admission_initialization import AdmissionInitialization
from kora.engine.worker_claim_poll import ClaimOverloaded
from kora.models.action_status import ActionsQuery, ExternalActionPage
from kora.models.artifacts import (
    ArtifactDetail,
    ArtifactPage,
    ArtifactsQuery,
    LineagePage,
    LineageQuery,
)
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope, WireRecord
from kora.models.graph_topology import GraphTopology
from kora.models.graphs import DeployRequest, DeployResponse, Sha256Hex
from kora.models.launchable_graphs import (
    GraphVersionQuery,
    LaunchableGraphDetails,
    LaunchableGraphs,
    LaunchableGraphsQuery,
)
from kora.models.preflight import PreflightResponse
from kora.models.run_cost import RunCostTree
from kora.models.run_events import RunEventPage, RunEventsQuery
from kora.models.run_inputs import RunInputs
from kora.models.run_list import RunListPage, RunListQuery
from kora.models.run_result import RunResult
from kora.models.run_review import ReviewCommand
from kora.models.runs import AcceptedRun, SkippedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaimRequest, WorkerClaimResponse
from kora.models.worker_history import WorkerHistoryQuery
from kora.models.worker_usage import AcceptedUsageReport, UsageReport
from kora.models.workers import RegisteredWorker, WorkerName, WorkerRegistration
from kora.observability import ProcessDiagnostics
from kora.protocols.authentication import Authenticator
from kora.protocols.history import GrantHistoryPage
from kora.protocols.identity import Identifier
from kora.protocols.time import Clock
from kora.protocols.worker_heartbeats import HeartbeatResponse, WorkerHeartbeat


class KoraAPI(FastAPI):
    session_cookie: str | None = None

    def openapi(self) -> dict[str, object]:
        previous = self.openapi_schema
        document = super().openapi()
        if document is previous:
            return document
        components = cast("dict[str, object]", document["components"])
        paths = cast("dict[str, dict[str, dict[str, object]]]", document["paths"])
        if RouteName.RUN_REVIEW in paths:
            schema = ReviewCommand.model_json_schema(
                ref_template="#/components/schemas/{model}"
            )
            schemas = cast("dict[str,object]", components["schemas"])
            schemas.update(schema.pop("$defs"))
            schemas["ReviewCommand"] = schema
        schemes = {"BearerAuth": {"type": "http", "scheme": "bearer"}}
        if self.session_cookie is not None:
            schemes["SessionCookie"] = {
                "type": "apiKey",
                "in": "cookie",
                "name": self.session_cookie,
            }
        components["securitySchemes"] = schemes
        for route in self.routes:
            if not isinstance(route, APIRoute) or not route.include_in_schema:
                continue
            security: list[dict[str, list[str]]] = []
            if (
                route.path in PROTECTED_ROUTES
                or route.path == RouteName.CURRENT_SESSION
            ):
                security.append({"BearerAuth": []})
            if self.session_cookie is not None and route.path in (
                RouteName.CURRENT_SESSION,
                RouteName.CONSOLE_LOGOUT,
                RouteName.TEAM_TOKENS,
                RouteName.REVOKE_TEAM_CREDENTIAL,
            ):
                security.append({"SessionCookie": []})
            if security:
                for method in route.methods or ():
                    paths[route.path_format][method.lower()]["security"] = security
        return document


class AgentTransition(WireRecord):
    phase: Literal["seal", "complete"]
    request_digest: Sha256Hex


class Health(BaseModel):
    status: Literal["ok"]


def registration_forbidden(request_id: str, method: str) -> Response:
    error = definitive_error(ApiErrorCode.FORBIDDEN, request_id=request_id)
    return error_response(error, method=method)


class ClaimWorkSlot:
    def __init__(self) -> None:
        self._occupied: bool = False

    @contextmanager
    def for_exchange(self) -> Generator[Callable[[], None]]:
        acquired = False

        def admit() -> None:
            nonlocal acquired
            if self._occupied:
                raise ClaimOverloaded()
            self._occupied = acquired = True

        try:
            yield admit
        finally:
            if acquired:
                self._occupied = False


_NO_STORE_ROUTES: frozenset[RouteName] = frozenset(
    {
        RouteName.CURRENT_SESSION,
        RouteName.GRAPH_ROTATION,
        RouteName.GRAPH_STATE,
        RouteName.GRAPH_PREFLIGHT,
        RouteName.RUN_RESULT,
        RouteName.EVAL_COMPARE,
        RouteName.EVALUATIONS,
        RouteName.EXPERIMENTS,
        RouteName.RUN_EVENTS,
        RouteName.RUN_LIST,
        RouteName.CANCEL_PREVIEW,
        RouteName.CANCEL_RUN,
        RouteName.RESOLVE_RUN,
        RouteName.SIGNAL_RUN,
        RouteName.RUN_REVIEW,
        RouteName.RUN_COST,
        RouteName.ATTEMPT_TRACE,
        RouteName.RUN_PATCHES,
        RouteName.PRUNE_WORKTREES,
        RouteName.RUN_INPUTS,
        RouteName.RUN_ACTIONS,
        RouteName.PERSONAL_INBOX,
        RouteName.PERSONAL_INBOX_ACK,
        RouteName.RUN_ARTIFACTS,
        RouteName.ARTIFACT_DETAIL,
        RouteName.ARTIFACT_LINEAGE,
        RouteName.LAUNCHABLE_GRAPHS,
        RouteName.CANDIDATES,
        RouteName.GRAPH_DEFAULT,
        RouteName.TRIGGERS,
        RouteName.CRON,
        RouteName.PAUSE_CRON,
        RouteName.RESUME_CRON,
        RouteName.LAUNCHABLE_GRAPH,
        RouteName.GRAPH_TOPOLOGY,
        RouteName.BOUND_INBOX,
        RouteName.BOUND_REVIEW,
        RouteName.BOUND_ANSWER,
        RouteName.ADMIN_MEMBERSHIPS,
        RouteName.ADMIN_MEMBERSHIP,
        RouteName.ADMIN_GRAPH_ACCOUNT,
        RouteName.ADMIN_IDENTITIES,
        RouteName.ADMIN_IDENTITY,
        RouteName.ADMIN_CREDENTIAL,
        *WORKER_AGENT_ROUTES,
    }
)
_SERVICE_ROUTES: frozenset[RouteName] = frozenset(
    {
        RouteName.WORKERS,
        RouteName.WORKER_CLAIMS,
        RouteName.WORKER_HISTORY,
        RouteName.HEARTBEAT,
        RouteName.AGENT,
        RouteName.USAGE,
        *WORKER_AGENT_ROUTES,
    }
)
_CURRENT_AUTHORITY_ROUTES: frozenset[RouteName] = frozenset(
    {
        RouteName.WORKER_CLAIMS,
        RouteName.GRAPH_ROTATION,
        RouteName.GRAPH_STATE,
        RouteName.GRAPH_PREFLIGHT,
        RouteName.GRAPH_VERSIONS,
        RouteName.GRAPH_RUNS,
        RouteName.LAUNCHABLE_GRAPHS,
        RouteName.CANDIDATES,
        RouteName.GRAPH_DEFAULT,
        RouteName.TRIGGERS,
        RouteName.CRON,
        RouteName.PAUSE_CRON,
        RouteName.RESUME_CRON,
        RouteName.LAUNCHABLE_GRAPH,
        RouteName.GRAPH_TOPOLOGY,
        RouteName.RUN_EVENTS,
        RouteName.RUN_LIST,
        RouteName.CANCEL_PREVIEW,
        RouteName.CANCEL_RUN,
        RouteName.RESOLVE_RUN,
        RouteName.SIGNAL_RUN,
        RouteName.RUN_REVIEW,
        RouteName.RUN_COST,
        RouteName.ATTEMPT_TRACE,
        RouteName.RUN_PATCHES,
        RouteName.PRUNE_WORKTREES,
        RouteName.RUN_INPUTS,
        RouteName.RUN_ACTIONS,
        RouteName.PERSONAL_INBOX,
        RouteName.PERSONAL_INBOX_ACK,
        RouteName.BOUND_INBOX,
        RouteName.BOUND_REVIEW,
        RouteName.BOUND_ANSWER,
        RouteName.RUN_ARTIFACTS,
        RouteName.ARTIFACT_DETAIL,
        RouteName.ARTIFACT_LINEAGE,
        RouteName.INBOX,
        RouteName.REVIEW,
        RouteName.ANSWER,
        RouteName.RUN_RESULT,
        RouteName.EVAL_COMPARE,
        RouteName.EVALUATIONS,
        RouteName.EXPERIMENTS,
        RouteName.LOGIN_LINKS,
        RouteName.ADMIN_MEMBERSHIPS,
        RouteName.ADMIN_MEMBERSHIP,
        RouteName.ADMIN_GRAPH_ACCOUNT,
        RouteName.ADMIN_IDENTITIES,
        RouteName.ADMIN_IDENTITY,
        RouteName.ADMIN_CREDENTIAL,
        *WORKER_AGENT_ROUTES,
    }
)


class ApiDispatch:
    def __init__(
        self,
        app: ASGIApp,
        *,
        catalog: ActiveCatalog,
        authenticator: Authenticator,
        clock: Clock,
        worker_history: WorkerHistoryRoute | None = None,
        private_registration: PrivateRegistration | None = None,
        claim_slot: ClaimWorkSlot | None = None,
        console: ConsoleRoutes | None = None,
        worker_agent: WorkerAgentHttpRoute | None = None,
    ) -> None:
        self.application = app
        self.catalog = catalog
        self.authenticator = authenticator
        self.clock = clock
        self.worker_history = worker_history
        self.private_registration = private_registration
        self.claim_slot = claim_slot
        self.console = console
        self.worker_agent = worker_agent

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.application(scope, receive, send)
            return
        exchange = current_exchange()
        matched = self.catalog.match(scope)
        session = matched is not None and matched.name is RouteName.CURRENT_SESSION
        bearer_session = False
        if session:
            headers = Request(scope).headers
            bearer_session = not any(
                name in headers for name in ("cookie", "origin", "sec-fetch-site")
            )
        webhook = matched is not None and (
            matched.name in WEBHOOK_MANAGEMENT
            or matched.name is RouteName.DELIVER_WEBHOOK
        )
        if matched is not None and (
            webhook
            or (matched.name in CONSOLE_ROUTES and self.console is not None)
            or (
                self.console is not None
                and self.console.authenticate_browser is not None
            )
        ):
            console = self.console
            if console is None:
                raise RuntimeError("The console is not configured.")
            request = Request(scope)
            exchange.response_policy = BROWSER_HEADERS
            if not console.admit(scope, matched.name):
                matched = None
            elif not console.correct_host(request) or (
                webhook
                and (request.client is None or request.client.host != "127.0.0.1")
            ):
                exchange.route = matched.name.value
                rejected = console_error(request, ApiErrorCode.FORBIDDEN)
                await rejected(scope, receive, send)
                return
        if matched is not None:
            exchange.route = matched.name.value
            if matched.name in _NO_STORE_ROUTES and not exchange.response_policy:
                exchange.response_policy = ((b"cache-control", b"no-store"),)
        method = method_of(scope)
        private = PRIVATE_EXCHANGE.get()
        registration = (
            self.private_registration
            if matched is not None
            and matched.name is RouteName.WORKERS
            and method == "POST"
            else None
        )
        if registration is not (private.owner if private is not None else None):
            refusal = registration_forbidden(exchange.request_id, method)
            await refusal(scope, receive, send)
            return
        if matched is not None and (matched.name in PROTECTED_ROUTES or bearer_session):
            is_worker_agent = matched.name in WORKER_AGENT_ROUTES
            route_authenticator = self.authenticator
            if is_worker_agent:
                if self.worker_agent is None:
                    raise RuntimeError("The worker agent route is not configured.")
                route_authenticator = self.worker_agent.authenticator
            authority = await authenticate_route(
                Request(scope),
                route_authenticator,
                self.clock,
                "service" if matched.name in _SERVICE_ROUTES else "user",
                current_authority=bearer_session
                or private is not None
                or matched.name in _CURRENT_AUTHORITY_ROUTES
                or matched.name in WEBHOOK_MANAGEMENT,
            )
            if isinstance(authority, ApiErrorEnvelope):
                await error_response(authority, method=method)(scope, receive, send)
                return
            exchange.principal = authority
            if private is not None:
                if not private.authorize(authority, request_info(Request(scope), True)):
                    refusal = registration_forbidden(exchange.request_id, method)
                    await refusal(scope, receive, send)
                    return
                await private.owner.phase("body")
        code: ApiErrorCode | None = None
        if method not in RECOGNIZED_METHODS:
            code = ApiErrorCode.METHOD_NOT_IMPLEMENTED
        elif matched is None:
            code = ApiErrorCode.NOT_FOUND
        elif method not in matched.methods:
            code = ApiErrorCode.METHOD_NOT_ALLOWED
        if code is not None:
            response = error_response(
                definitive_error(code, request_id=exchange.request_id),
                method=method,
                matched=matched,
            )
            await response(scope, receive, send)
            return
        if matched is not None and matched.name is RouteName.CURRENT_SESSION:
            exchange.session_query = take_session_query(scope)
        if matched is not None and matched.name is RouteName.WORKER_HISTORY:
            if self.worker_history is None:
                raise RuntimeError("the worker history route is not configured")
            refusal = await self.worker_history.admit(scope)
            if refusal is not None:
                await refusal(scope, receive, send)
                return
        if matched is not None and matched.name in (
            RouteName.WORKERS,
            RouteName.WORKER_CLAIMS,
            RouteName.USAGE,
            RouteName.HEARTBEAT,
            RouteName.AGENT,
        ):
            body = bytearray()
            try:
                async for chunk in Request(scope, receive).stream():
                    if len(chunk) > 4 * 1024 * 1024 - len(body):
                        await error_response(
                            definitive_error(
                                ApiErrorCode.VALIDATION, request_id=exchange.request_id
                            ),
                            method=method,
                        )(scope, receive, send)
                        return
                    body.extend(chunk)
            except ClientDisconnect:
                await error_response(
                    request_rejection(
                        RequestRejection.INCOMPLETE_BODY, request_id=exchange.request_id
                    ),
                    method=method,
                )(scope, receive, send)
                return

            async def received_body() -> Message:
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            if matched.name is RouteName.WORKER_CLAIMS and self.claim_slot is not None:
                with self.claim_slot.for_exchange() as admit:
                    exchange.admit_claim = admit
                    await self.application(scope, received_body, send)
            else:
                await self.application(scope, received_body, send)
        else:
            await self.application(scope, receive, send)


def create_application(
    authenticator: Authenticator,
    diagnostics: ProcessDiagnostics,
    clock: Clock,
    request_id: Callable[[], str],
    deployment: GraphServices | None = None,
    *,
    run_events: RunEventRoute | None = None,
    run_list: RunListRoute | None = None,
    run_cancellation: RunCancellationRoutes | None = None,
    run_cost: RunCostRoute | None = None,
    run_inputs: RunInputsRoute | None = None,
    attempt_trace: AttemptTraceRoute | None = None,
    run_patches: RunPatchesRoute | None = None,
    worktree_pruner: WorktreePruner | None = None,
    run_actions: RunActionsRoute | None = None,
    run_result: RunResultRoute | None = None,
    review_provider: Provider | None = None,
    judge_installation: JudgeInstallation | None = None,
    benchmark_provider: BenchmarkProvider | None = None,
    run_artifacts: RunArtifactsRoute | None = None,
    artifact_detail: ArtifactDetailRoute | None = None,
    artifact_lineage: ArtifactLineageRoute | None = None,
    worker_registration: WorkerRegistrationRoute | None = None,
    worker_claims: WorkerClaimsRoute | None = None,
    worker_history: WorkerHistoryRoute | None = None,
    worker_usage: WorkerUsageRoute | None = None,
    agent_transition: Callable[[str, AgentTransition], Awaitable[Response]]
    | None = None,
    worker_heartbeat: WorkerHeartbeatRoute | None = None,
    admission_initialization: AdmissionInitialization | None = None,
    single_claim: bool = False,
    console: ConsoleRoutes | None = None,
    team: TeamRoutes | None = None,
    protection: ProtectionSettings | None = None,
    evaluations: EvaluationRoutes | None = None,
    inbox: InboxRoutes | None = None,
    personal_inbox: PersonalInboxRoutes | None = None,
    bound_inbox: BoundInboxRoutes | None = None,
    team_admin: TeamAdminRoutes | None = None,
    worker_agent: WorkerAgentHttpRoute | None = None,
    webhook_keys: WebhookKey | None = None,
) -> ApiExchange:
    if personal_inbox is not None and (
        team is not None
        or personal_inbox.clock is not clock
        or console is not None
        and personal_inbox.database is not console.database
    ):
        raise ValueError("Personal Inbox requires the Personal database and clock.")
    if inbox is not None and (team is None or inbox.console is not team.console):
        raise ValueError("Inbox requires the team console.")
    if (
        bound_inbox is not None
        and team is not None
        and (
            bound_inbox.database is not team.console.database
            or bound_inbox.clock is not clock
        )
    ):
        raise ValueError("Bound inbox must share the team database and clock.")
    if team_admin is not None and (
        team is None
        or team_admin.database is not team.console.database
        or team_admin.clock is not clock
    ):
        raise ValueError("Team admin routes require the team console.")
    if worker_agent is not None:
        if deployment is not None and (
            deployment.team_execution is None
            or worker_agent.team is not deployment.team_execution
        ):
            raise ValueError(
                "Worker agent route must share the deployment team execution."
            )
        if team is not None and (
            worker_agent.database is not team.console.database
            or worker_agent.clock is not clock
        ):
            raise ValueError(
                "Worker agent route must share the team database and clock."
            )
    if team is not None:
        if (
            console is not None
            or authenticator is not team.authenticator
            or team.console.sessions.clock is not clock
            or any(
                route is not None and route.database is not team.console.database
                for route in (
                    deployment,
                    run_events,
                    run_list,
                    run_cancellation,
                    run_cost,
                    attempt_trace,
                    run_patches,
                    run_inputs,
                    run_actions,
                    run_result,
                    run_artifacts,
                    artifact_detail,
                    artifact_lineage,
                )
            )
            or (deployment is not None and deployment.selection.personal)
            or any(
                route is not None
                for route in (
                    worker_registration,
                    worker_claims,
                    worker_history,
                    worker_usage,
                    agent_transition,
                    worker_heartbeat,
                    admission_initialization,
                )
            )
        ):
            raise ValueError("Team sign-in requires a separate application.")
        console = team.console
    elif (
        authenticator.name == "team"
        or (console is not None and console.authenticate_browser is not None)
        or (deployment is not None and deployment.team_execution is not None)
    ):
        raise ValueError("Team authentication requires explicit team routes.")
    if webhook_keys is not None and (
        console is None
        or not console.loopback_https
        or deployment is None
        or console.database is not deployment.database
    ):
        raise ValueError("Webhooks require the local HTTPS console and graph services.")
    private = worker_registration.private if worker_registration is not None else None
    if private is not None and any(
        value is not None
        for value in (
            deployment,
            run_list,
            run_cancellation,
            run_cost,
            attempt_trace,
            run_patches,
            run_inputs,
            run_actions,
            run_result,
            run_artifacts,
            artifact_detail,
            artifact_lineage,
            personal_inbox,
            bound_inbox,
            worker_claims,
            worker_history,
            worker_usage,
            agent_transition,
            worker_heartbeat,
            admission_initialization,
            console,
            worker_agent,
        )
    ):
        raise ValueError("private registration requires a separate application")

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None]:
        benchmark_mask = (
            diagnostics.register_secret(benchmark_provider.token)
            if isinstance(benchmark_provider, RemoteBenchmark)
            else None
        )
        mask = (
            diagnostics.register_secret(review_provider.token)
            if isinstance(review_provider, RemoteJudge)
            else None
        )
        judge_mask = (
            diagnostics.register_secret(judge_installation.peer.token)
            if judge_installation and isinstance(judge_installation.peer, TeamJudgePeer)
            else None
        )
        try:
            if admission_initialization is not None:
                await admission_initialization.initialize(diagnostics)
            if worker_claims is not None:
                await worker_claims.recover_expiry(diagnostics)
            yield
        finally:
            if benchmark_mask is not None:
                benchmark_mask.release()
            if mask is not None:
                mask.release()
            if judge_mask is not None:
                judge_mask.release()
            if console is not None:
                console.sessions.close()
            if team is not None:
                team.close()

    framework = KoraAPI(
        lifespan=lifespan,
        title="kora",
        version="1",
        debug=False,
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        redirect_slashes=False,
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
            "auto_configure": False,
        },
    )

    async def health() -> Health:
        return Health(status="ok")

    async def schema() -> Response:
        return JSONResponse(framework.openapi())

    framework.add_api_route(
        RouteName.HEALTH.value,
        health,
        methods=["GET"],
        operation_id="health",
        response_model=Health,
    )
    framework.add_api_route(
        RouteName.SCHEMA.value, schema, methods=["GET"], include_in_schema=False
    )
    framework.router.responses[422] = {"model": ApiErrorEnvelope}
    if deployment is not None:
        if team is None:
            for route in (RouteName.GRAPH_ROTATION, RouteName.GRAPH_STATE):
                framework.add_api_route(
                    route.value,
                    graph_state_handler(
                        deployment.database, rotation=route == RouteName.GRAPH_ROTATION
                    ),
                    methods=["GET"],
                    operation_id="get_" + route.name.lower(),
                )
        graph_body = {
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": DeployRequest.model_json_schema()}
                },
            }
        }
        framework.add_api_route(
            RouteName.GRAPH_PREFLIGHT.value,
            preflight_handler(deployment, clock, team=team is not None),
            methods=["POST"],
            operation_id="preflight_graph",
            response_model=PreflightResponse,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 409, 500, 503)
            },
            openapi_extra=graph_body,
        )
        framework.add_api_route(
            RouteName.GRAPH_VERSIONS.value,
            deployment_handler(deployment, clock, team=team is not None),
            methods=["POST"],
            operation_id="deploy_graph",
            status_code=201,
            response_model=DeployResponse,
            responses={
                200: {
                    "model": DeployResponse,
                    "description": "An equal version exists.",
                },
                **{
                    status: {"model": ApiErrorEnvelope}
                    for status in (401, 403, 500, 503)
                },
            },
            openapi_extra=graph_body,
        )

        trigger = trigger_handler(deployment, clock, team=team is not None)

        async def start_run(request: Request, ns: str, graph: str) -> Response:
            return await trigger(request, ns, graph, None, None)

        framework.add_api_route(
            RouteName.GRAPH_RUNS.value,
            start_run,
            methods=["POST"],
            operation_id="trigger_run",
            status_code=201,
            response_model=AcceptedRun,
            responses={
                200: {
                    "model": AcceptedRun | SkippedRun,
                    "description": "A saved outcome or an overlap skip.",
                },
                **{
                    status: {"model": ApiErrorEnvelope}
                    for status in (401, 403, 404, 409, 500, 503)
                },
            },
            openapi_extra={
                "parameters": [
                    {
                        "name": "Idempotency-Key",
                        "in": "header",
                        "required": False,
                        "description": (
                            "Reuse the same key and arguments to replay a saved "
                            "outcome. A retry without a key can start another run."
                        ),
                        "schema": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": NAME_LENGTH,
                            "pattern": "^[!-~]+$",
                        },
                    }
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": TriggerRequest.model_json_schema()
                        }
                    },
                },
            },
        )

        experiments = ExperimentRoutes(evaluations) if evaluations and team else None
        if team is not None:
            if evaluations is not None and experiments is not None:
                evaluations.register(framework)
                experiments.register(framework)
            CandidateRoutes(deployment, clock, protection, team.console).register(
                framework
            )
        launchable = LaunchableGraphsRoute(
            deployment,
            authenticator,
            clock,
            experiments.recorded_panels if experiments else None,
        )
        GraphDefaultRoute(launchable, clock, team is not None, authenticator).register(
            framework
        )
        ScheduleRoutes(deployment, clock, team is not None, authenticator).register(
            framework
        )
        if webhook_keys is not None:
            WebhookRoutes(
                deployment,
                clock,
                team is not None,
                authenticator,
                webhook_keys,
                diagnostics,
            ).register(framework)
        if console is not None:
            console.register_graphs(framework, launchable, trigger)
        graph_errors: dict[int | str, dict[str, object]] = {
            status: {"model": ApiErrorEnvelope}
            for status in (401, 403, 404, 409, 422, 500, 503)
        }
        framework.add_api_route(
            RouteName.LAUNCHABLE_GRAPHS.value,
            launchable.page,
            methods=["GET"],
            operation_id="list_launchable_graphs",
            response_model=LaunchableGraphs,
            responses=graph_errors,
            openapi_extra={
                "parameters": [
                    {"name": name, "in": "query", "schema": schema}
                    for name, schema in LaunchableGraphsQuery.model_json_schema()[
                        "properties"
                    ].items()
                ]
            },
        )
        version_parameter = {
            "name": "graph_version",
            "in": "query",
            "schema": GraphVersionQuery.model_json_schema()["properties"][
                "graph_version"
            ],
        }
        framework.add_api_route(
            RouteName.LAUNCHABLE_GRAPH.value,
            launchable.details,
            methods=["GET"],
            operation_id="get_launchable_graph",
            response_model=LaunchableGraphDetails,
            responses=graph_errors,
            openapi_extra={"parameters": [version_parameter]},
        )
        framework.add_api_route(
            RouteName.GRAPH_TOPOLOGY.value,
            launchable.topology,
            methods=["GET"],
            operation_id="get_graph_topology",
            response_model=GraphTopology,
            responses=graph_errors,
            openapi_extra={"parameters": [{**version_parameter, "required": True}]},
        )

    if worker_registration is not None:

        async def register(body: WorkerRegistration) -> RegisteredWorker | Response:
            return await worker_registration(body)

        framework.add_api_route(
            RouteName.WORKERS.value,
            register,
            methods=["POST"],
            operation_id="register_worker",
            response_model=RegisteredWorker,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 409, 500, 503)
            },
        )
    if worker_claims is not None:

        async def claim(worker_id: WorkerName, body: WorkerClaimRequest) -> Response:
            return await worker_claims(worker_id, body)

        framework.add_api_route(
            RouteName.WORKER_CLAIMS.value,
            claim,
            methods=["POST"],
            operation_id="claim_worker",
            response_model=WorkerClaimResponse,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 409, 500, 503)
            },
        )
    if run_list is not None:
        properties = RunListQuery.model_json_schema()["properties"]
        framework.add_api_route(
            RouteName.RUN_LIST.value,
            run_list,
            methods=["GET"],
            operation_id="list_runs",
            response_model=RunListPage,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 409, 422, 500, 503)
            },
            openapi_extra={
                "parameters": [
                    {
                        "name": name,
                        "in": "query",
                        "schema": properties[name],
                    }
                    for name in RunListQuery.model_fields
                ]
            },
        )
    if run_events is not None:
        properties = RunEventsQuery.model_json_schema()["properties"]
        framework.add_api_route(
            RouteName.RUN_EVENTS.value,
            run_events,
            methods=["GET"],
            operation_id="list_run_events",
            response_model=RunEventPage,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
            openapi_extra={
                "parameters": [
                    {
                        "name": name,
                        "in": "query",
                        "schema": properties[name],
                    }
                    for name in RunEventsQuery.model_fields
                ]
            },
        )
    if run_cancellation is not None:
        run_cancellation.register(framework, clock, console)
    if run_cost is not None:
        framework.add_api_route(
            RouteName.RUN_COST.value,
            run_cost,
            methods=["GET"],
            operation_id="get_run_cost",
            response_model=RunCostTree,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
        )
    if attempt_trace is not None:
        attempt_trace.register(framework, authenticator, clock, console)
    if worktree_pruner is not None:
        if team is not None or deployment is None or not deployment.selection.personal:
            raise ValueError("Worktree cleanup requires a personal installation.")
        worktree_pruner.register(framework, authenticator)
    if run_patches is not None:
        if team is None:
            raise ValueError("Patch downloads require Team authentication.")
        run_patches.register(framework, authenticator, clock, team.console)
    if run_inputs is not None:
        framework.add_api_route(
            RouteName.RUN_INPUTS.value,
            run_inputs,
            methods=["GET"],
            operation_id="get_run_inputs",
            response_model=RunInputs,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
        )
    if run_result is not None:
        EvalCompareRoute(run_result, authenticator, clock).register(framework)
        ReviewRoutes(
            run_result,
            authenticator,
            clock,
            console,
            review_provider,
            installation=judge_installation,
            benchmark_provider=benchmark_provider,
        ).register(framework)
        framework.add_api_route(
            RouteName.RUN_RESULT.value,
            run_result,
            methods=["GET"],
            operation_id="get_run_result",
            response_model=RunResult,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
        )
    if run_actions is not None:
        properties = ActionsQuery.model_json_schema()["properties"]
        framework.add_api_route(
            RouteName.RUN_ACTIONS.value,
            run_actions,
            methods=["GET"],
            operation_id="list_run_actions",
            response_model=ExternalActionPage,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
            openapi_extra={
                "parameters": [
                    {
                        "name": name,
                        "in": "query",
                        "schema": properties[name],
                    }
                    for name in ActionsQuery.model_fields
                ]
            },
        )
    if run_artifacts is not None:
        properties = ArtifactsQuery.model_json_schema()["properties"]
        framework.add_api_route(
            RouteName.RUN_ARTIFACTS.value,
            run_artifacts,
            methods=["GET"],
            operation_id="list_run_artifacts",
            response_model=ArtifactPage,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
            openapi_extra={
                "parameters": [
                    {
                        "name": name,
                        "in": "query",
                        "schema": properties[name],
                    }
                    for name in ArtifactsQuery.model_fields
                ]
            },
        )
    if artifact_detail is not None:
        framework.add_api_route(
            RouteName.ARTIFACT_DETAIL.value,
            artifact_detail,
            methods=["GET"],
            operation_id="get_artifact",
            response_model=ArtifactDetail,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
        )
    if artifact_lineage is not None:
        properties = LineageQuery.model_json_schema()["properties"]
        framework.add_api_route(
            RouteName.ARTIFACT_LINEAGE.value,
            artifact_lineage,
            methods=["GET"],
            operation_id="get_artifact_lineage",
            response_model=LineagePage,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 422, 500, 503)
            },
            openapi_extra={
                "parameters": [
                    {
                        "name": name,
                        "in": "query",
                        "required": field.is_required(),
                        "schema": properties[name],
                    }
                    for name, field in LineageQuery.model_fields.items()
                ]
            },
        )
    if worker_history is not None:

        async def history(att: Identifier, request: Request) -> Response:
            return await worker_history(att, request)

        properties = WorkerHistoryQuery.model_json_schema()["properties"]
        framework.add_api_route(
            RouteName.WORKER_HISTORY.value,
            history,
            methods=["GET"],
            operation_id="grant_history",
            response_model=GrantHistoryPage,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 500, 503)
            },
            openapi_extra={
                "parameters": [
                    {
                        "name": name,
                        "in": "query",
                        "required": field.is_required(),
                        "schema": properties[name],
                    }
                    for name, field in WorkerHistoryQuery.model_fields.items()
                ]
            },
        )
    if worker_usage is not None:

        async def usage(
            att: Identifier, body: UsageReport
        ) -> AcceptedUsageReport | Response:
            return await worker_usage(att, body)

        framework.add_api_route(
            RouteName.USAGE.value,
            usage,
            methods=["POST"],
            operation_id="report_usage",
            response_model=AcceptedUsageReport,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 500, 503)
            },
        )
    if worker_heartbeat is not None:

        async def heartbeat(att: Identifier, body: WorkerHeartbeat) -> Response:
            return await worker_heartbeat(att, body)

        framework.add_api_route(
            RouteName.HEARTBEAT.value,
            heartbeat,
            methods=["POST"],
            operation_id="heartbeat_attempt",
            response_model=HeartbeatResponse,
            responses={
                status: {"model": ApiErrorEnvelope}
                for status in (401, 403, 404, 409, 500, 503)
            },
        )
    if agent_transition is not None:

        async def transition(att: Identifier, body: AgentTransition) -> Response:
            return await agent_transition(att, body)

        framework.add_api_route(
            RouteName.AGENT.value,
            transition,
            methods=["POST"],
            operation_id="transition_agent",
            include_in_schema=False,
        )
    if console is not None:
        framework.session_cookie = console.cookies.session
        register_session_page(
            framework,
            console.database,
            console.sessions.clock,
            console.session_access,
            inbox.namespace_id if inbox else None,
            personal_inbox=personal_inbox is not None,
        )
        console.register(
            framework,
            run_events,
            run_result,
            bound_inbox=team is not None and bound_inbox is not None,
            topology=deployment is not None,
            run_list=run_list,
            run_cost=run_cost,
            run_inputs=run_inputs,
            run_actions=run_actions,
            run_artifacts=run_artifacts,
            artifact_detail=artifact_detail,
            artifact_lineage=artifact_lineage,
        )
    elif run_events is not None:
        register_session_page(
            framework,
            run_events.database,
            clock,
            None,
            None,
            personal_inbox=personal_inbox is not None,
        )
    if personal_inbox is not None:
        personal_inbox.register(framework, console)
    if team is not None:
        team.register(framework)
    if bound_inbox is not None:
        bound_inbox.register(framework, team.console if team is not None else None)
    if inbox is not None:
        inbox.register(framework)
    if team_admin is not None:
        team_admin.register(framework)
    if worker_agent is not None:
        worker_agent.register(framework)
    framework.add_exception_handler(HTTPException, framework_error)
    framework.add_exception_handler(RequestValidationError, validation_error)
    framework.add_exception_handler(Exception, unexpected_error)
    framework.add_middleware(
        ApiDispatch,
        catalog=ActiveCatalog(framework),
        authenticator=authenticator,
        clock=clock,
        worker_history=worker_history,
        claim_slot=ClaimWorkSlot() if single_claim else None,
        private_registration=private,
        console=console,
        worker_agent=worker_agent,
    )
    return ApiExchange(
        framework, diagnostics, request_id, redact_queries=team is not None
    )
