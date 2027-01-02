from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Literal, cast

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from kora.api._application_graphs import register_graphs
from kora.api._application_runs import RunRoutes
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
from kora.api.console_routes import (
    BROWSER_HEADERS,
    ConsoleRoutes,
    console_error,
)
from kora.api.console_session_page import register_session_page, take_session_query
from kora.api.errors import RequestRejection, definitive_error, request_rejection
from kora.api.evaluations import EvaluationRoutes
from kora.api.exchange import ApiExchange, current_exchange, method_of
from kora.api.graph_protection import ProtectionSettings
from kora.api.graph_services import GraphServices
from kora.api.inbox import InboxRoutes
from kora.api.judge_worker import JudgeInstallation, TeamJudgePeer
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
from kora.api.team_admin_routes import TeamAdminRoutes
from kora.api.team_routes import TeamRoutes
from kora.api.webhook_auth import WebhookKey
from kora.api.worker_agent_http import WorkerAgentHttpRoute
from kora.api.worker_claims_route import WorkerClaimsRoute
from kora.api.worker_heartbeat_route import WorkerHeartbeatRoute
from kora.api.worker_history_route import WorkerHistoryRoute
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.api.worker_usage_route import WorkerUsageRoute
from kora.api.worktrees import WorktreePruner
from kora.engine.admission_initialization import AdmissionInitialization
from kora.engine.worker_claim_poll import ClaimOverloaded
from kora.models.errors import ApiErrorCode, ApiErrorEnvelope, WireRecord
from kora.models.graphs import Sha256Hex
from kora.models.run_review import ReviewCommand
from kora.models.worker_claims import WorkerClaimRequest, WorkerClaimResponse
from kora.models.worker_history import WorkerHistoryQuery
from kora.models.worker_usage import AcceptedUsageReport, UsageReport
from kora.models.workers import RegisteredWorker, WorkerName, WorkerRegistration
from kora.observability import ProcessDiagnostics, SecretRegistration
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


def _worker_errors(*statuses: int) -> dict[int | str, dict[str, object]]:
    return {status: {"model": ApiErrorEnvelope} for status in statuses}


@dataclass(frozen=True, slots=True, kw_only=True)
class _WorkerRoutes:
    registration: WorkerRegistrationRoute | None
    claims: WorkerClaimsRoute | None
    history: WorkerHistoryRoute | None
    usage: WorkerUsageRoute | None
    agent_transition: Callable[[str, AgentTransition], Awaitable[Response]] | None
    heartbeat: WorkerHeartbeatRoute | None
    admission_initialization: AdmissionInitialization | None

    def has_attempt_services(self) -> bool:
        return any(
            service is not None
            for service in (
                self.claims,
                self.history,
                self.usage,
                self.agent_transition,
                self.heartbeat,
                self.admission_initialization,
            )
        )

    def register_workers(self, framework: FastAPI) -> None:
        if (worker_registration := self.registration) is not None:

            async def register(body: WorkerRegistration) -> RegisteredWorker | Response:
                return await worker_registration(body)

            framework.add_api_route(
                RouteName.WORKERS.value,
                register,
                methods=["POST"],
                operation_id="register_worker",
                response_model=RegisteredWorker,
                responses=_worker_errors(401, 403, 409, 500, 503),
            )
        if (worker_claims := self.claims) is not None:

            async def claim(
                worker_id: WorkerName, body: WorkerClaimRequest
            ) -> Response:
                return await worker_claims(worker_id, body)

            framework.add_api_route(
                RouteName.WORKER_CLAIMS.value,
                claim,
                methods=["POST"],
                operation_id="claim_worker",
                response_model=WorkerClaimResponse,
                responses=_worker_errors(401, 403, 409, 500, 503),
            )

    def register_attempts(self, framework: FastAPI) -> None:
        if (worker_history := self.history) is not None:

            async def history(att: Identifier, request: Request) -> Response:
                return await worker_history(att, request)

            properties = WorkerHistoryQuery.model_json_schema()["properties"]
            framework.add_api_route(
                RouteName.WORKER_HISTORY.value,
                history,
                methods=["GET"],
                operation_id="grant_history",
                response_model=GrantHistoryPage,
                responses=_worker_errors(401, 403, 404, 409, 500, 503),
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
        if (worker_usage := self.usage) is not None:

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
                responses=_worker_errors(401, 403, 404, 409, 500, 503),
            )
        if (worker_heartbeat := self.heartbeat) is not None:

            async def heartbeat(att: Identifier, body: WorkerHeartbeat) -> Response:
                return await worker_heartbeat(att, body)

            framework.add_api_route(
                RouteName.HEARTBEAT.value,
                heartbeat,
                methods=["POST"],
                operation_id="heartbeat_attempt",
                response_model=HeartbeatResponse,
                responses=_worker_errors(401, 403, 404, 409, 500, 503),
            )
        if (agent_transition := self.agent_transition) is not None:

            async def transition(att: Identifier, body: AgentTransition) -> Response:
                return await agent_transition(att, body)

            framework.add_api_route(
                RouteName.AGENT.value,
                transition,
                methods=["POST"],
                operation_id="transition_agent",
                include_in_schema=False,
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class _AccessRoutes:
    team: TeamRoutes | None
    inbox: InboxRoutes | None
    personal_inbox: PersonalInboxRoutes | None
    bound_inbox: BoundInboxRoutes | None
    team_admin: TeamAdminRoutes | None
    worker_agent: WorkerAgentHttpRoute | None

    def validate(
        self,
        clock: Clock,
        deployment: GraphServices | None,
        console: ConsoleRoutes | None,
    ) -> None:
        team = self.team
        if self.personal_inbox is not None and (
            team is not None
            or self.personal_inbox.clock is not clock
            or console is not None
            and self.personal_inbox.database is not console.database
        ):
            raise ValueError("Personal Inbox requires the Personal database and clock.")
        if self.inbox is not None and (
            team is None or self.inbox.console is not team.console
        ):
            raise ValueError("Inbox requires the team console.")
        if (
            self.bound_inbox is not None
            and team is not None
            and (
                self.bound_inbox.database is not team.console.database
                or self.bound_inbox.clock is not clock
            )
        ):
            raise ValueError("Bound inbox must share the team database and clock.")
        if self.team_admin is not None and (
            team is None
            or self.team_admin.database is not team.console.database
            or self.team_admin.clock is not clock
        ):
            raise ValueError("Team admin routes require the team console.")
        if self.worker_agent is not None:
            if deployment is not None and (
                deployment.team_execution is None
                or self.worker_agent.team is not deployment.team_execution
            ):
                raise ValueError(
                    "Worker agent route must share the deployment team execution."
                )
            if team is not None and (
                self.worker_agent.database is not team.console.database
                or self.worker_agent.clock is not clock
            ):
                raise ValueError(
                    "Worker agent route must share the team database and clock."
                )

    def register(
        self,
        framework: KoraAPI,
        runs: RunRoutes,
        clock: Clock,
        console: ConsoleRoutes | None,
        *,
        topology: bool,
    ) -> None:
        team = self.team
        if console is not None:
            framework.session_cookie = console.cookies.session
            register_session_page(
                framework,
                console.database,
                console.sessions.clock,
                console.session_access,
                self.inbox.namespace_id if self.inbox else None,
                personal_inbox=self.personal_inbox is not None,
            )
            console.register(
                framework,
                runs.events,
                runs.result,
                bound_inbox=team is not None and self.bound_inbox is not None,
                topology=topology,
                run_list=runs.listing,
                run_cost=runs.cost,
                run_inputs=runs.inputs,
                run_actions=runs.actions,
                run_artifacts=runs.artifacts,
                artifact_detail=runs.artifact_detail,
                artifact_lineage=runs.artifact_lineage,
            )
        elif runs.events is not None:
            register_session_page(
                framework,
                runs.events.database,
                clock,
                None,
                None,
                personal_inbox=self.personal_inbox is not None,
            )
        if self.personal_inbox is not None:
            self.personal_inbox.register(framework, console)
        if team is not None:
            team.register(framework)
        if self.bound_inbox is not None:
            self.bound_inbox.register(
                framework, team.console if team is not None else None
            )
        if self.inbox is not None:
            self.inbox.register(framework)
        if self.team_admin is not None:
            self.team_admin.register(framework)
        if self.worker_agent is not None:
            self.worker_agent.register(framework)


def _validate_application(
    authenticator: Authenticator,
    clock: Clock,
    deployment: GraphServices | None,
    runs: RunRoutes,
    workers: _WorkerRoutes,
    access: _AccessRoutes,
    *,
    console: ConsoleRoutes | None,
    webhook_keys: WebhookKey | None,
) -> tuple[ConsoleRoutes | None, PrivateRegistration | None]:
    access.validate(clock, deployment, console)
    team = access.team
    run_services = (
        runs.listing,
        runs.cancellation,
        runs.cost,
        runs.attempt_trace,
        runs.patches,
        runs.inputs,
        runs.actions,
        runs.result,
        runs.artifacts,
        runs.artifact_detail,
        runs.artifact_lineage,
    )
    if team is not None:
        if (
            console is not None
            or authenticator is not team.authenticator
            or team.console.sessions.clock is not clock
            or any(
                route is not None and route.database is not team.console.database
                for route in (deployment, runs.events, *run_services)
            )
            or (deployment is not None and deployment.selection.personal)
            or workers.registration is not None
            or workers.has_attempt_services()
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
    private = workers.registration.private if workers.registration is not None else None
    if private is not None and (
        workers.has_attempt_services()
        or any(
            value is not None
            for value in (
                deployment,
                *run_services,
                access.personal_inbox,
                access.bound_inbox,
                console,
                access.worker_agent,
            )
        )
    ):
        raise ValueError("private registration requires a separate application")
    return console, private


def _new_framework(
    diagnostics: ProcessDiagnostics,
    runs: RunRoutes,
    workers: _WorkerRoutes,
    console: ConsoleRoutes | None,
    team: TeamRoutes | None,
) -> KoraAPI:
    benchmark_provider = runs.benchmark_provider
    review_provider = runs.review_provider
    judge_installation = runs.judge_installation
    admission_initialization = workers.admission_initialization
    worker_claims = workers.claims

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None]:
        masks: list[SecretRegistration] = []
        try:
            if isinstance(benchmark_provider, RemoteBenchmark):
                masks.append(diagnostics.register_secret(benchmark_provider.token))
            if isinstance(review_provider, RemoteJudge):
                masks.append(diagnostics.register_secret(review_provider.token))
            if judge_installation and isinstance(
                judge_installation.peer, TeamJudgePeer
            ):
                masks.append(diagnostics.register_secret(judge_installation.peer.token))
            if admission_initialization is not None:
                await admission_initialization.initialize(diagnostics)
            if worker_claims is not None:
                await worker_claims.recover_expiry(diagnostics)
            yield
        finally:
            for mask in masks:
                mask.release()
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
    return framework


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
    runs = RunRoutes(
        events=run_events,
        listing=run_list,
        cancellation=run_cancellation,
        cost=run_cost,
        inputs=run_inputs,
        attempt_trace=attempt_trace,
        patches=run_patches,
        worktree_pruner=worktree_pruner,
        actions=run_actions,
        result=run_result,
        review_provider=review_provider,
        judge_installation=judge_installation,
        benchmark_provider=benchmark_provider,
        artifacts=run_artifacts,
        artifact_detail=artifact_detail,
        artifact_lineage=artifact_lineage,
    )
    workers = _WorkerRoutes(
        registration=worker_registration,
        claims=worker_claims,
        history=worker_history,
        usage=worker_usage,
        agent_transition=agent_transition,
        heartbeat=worker_heartbeat,
        admission_initialization=admission_initialization,
    )
    access = _AccessRoutes(
        team=team,
        inbox=inbox,
        personal_inbox=personal_inbox,
        bound_inbox=bound_inbox,
        team_admin=team_admin,
        worker_agent=worker_agent,
    )
    console, private = _validate_application(
        authenticator,
        clock,
        deployment,
        runs,
        workers,
        access,
        console=console,
        webhook_keys=webhook_keys,
    )

    framework = _new_framework(diagnostics, runs, workers, console, team)
    if deployment is not None:
        register_graphs(
            framework,
            deployment,
            authenticator,
            clock,
            diagnostics,
            team=team,
            console=console,
            protection=protection,
            evaluations=evaluations,
            webhook_keys=webhook_keys,
        )
    workers.register_workers(framework)
    runs.register(
        framework,
        authenticator,
        clock,
        team=team,
        console=console,
        deployment=deployment,
    )
    workers.register_attempts(framework)
    access.register(framework, runs, clock, console, topology=deployment is not None)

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
