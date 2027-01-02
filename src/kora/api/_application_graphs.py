from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import Response

from kora.api.candidates import CandidateRoutes
from kora.api.console_routes import ConsoleRoutes
from kora.api.evaluations import EvaluationRoutes
from kora.api.experiments import ExperimentRoutes
from kora.api.graph_default_route import GraphDefaultRoute
from kora.api.graph_deployment_route import deployment_handler
from kora.api.graph_preflight import preflight_handler
from kora.api.graph_protection import ProtectionSettings
from kora.api.graph_services import GraphServices
from kora.api.graph_state import graph_state_handler
from kora.api.launchable_graphs import LaunchableGraphsRoute
from kora.api.routes import RouteName
from kora.api.run_trigger_route import TriggerHandler, trigger_handler
from kora.api.schedule_routes import ScheduleRoutes
from kora.api.team_routes import TeamRoutes
from kora.api.webhook_auth import WebhookKey
from kora.api.webhook_routes import WebhookRoutes
from kora.db.types import NAME_LENGTH
from kora.models.errors import ApiErrorEnvelope
from kora.models.graph_topology import GraphTopology
from kora.models.graphs import DeployRequest, DeployResponse
from kora.models.launchable_graphs import (
    GraphVersionQuery,
    LaunchableGraphDetails,
    LaunchableGraphs,
    LaunchableGraphsQuery,
)
from kora.models.preflight import PreflightResponse
from kora.models.runs import AcceptedRun, SkippedRun, TriggerRequest
from kora.observability import ProcessDiagnostics
from kora.protocols.authentication import Authenticator
from kora.protocols.time import Clock


def register_graphs(
    framework: FastAPI,
    deployment: GraphServices,
    authenticator: Authenticator,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
    *,
    team: TeamRoutes | None,
    console: ConsoleRoutes | None,
    protection: ProtectionSettings | None,
    evaluations: EvaluationRoutes | None,
    webhook_keys: WebhookKey | None,
) -> None:
    _register_deployment(framework, deployment, clock, team=team is not None)
    trigger = trigger_handler(deployment, clock, team=team is not None)
    _register_trigger(framework, trigger)

    experiments = ExperimentRoutes(evaluations) if evaluations and team else None
    if team is not None:
        if evaluations is not None and experiments is not None:
            evaluations.register(framework)
            experiments.register(framework)
        CandidateRoutes(deployment, clock, protection, team.console).register(framework)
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
    _register_launchable_graphs(framework, launchable)


def _register_deployment(
    framework: FastAPI, deployment: GraphServices, clock: Clock, *, team: bool
) -> None:
    if not team:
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
        preflight_handler(deployment, clock, team=team),
        methods=["POST"],
        operation_id="preflight_graph",
        response_model=PreflightResponse,
        responses={
            status: {"model": ApiErrorEnvelope} for status in (401, 403, 409, 500, 503)
        },
        openapi_extra=graph_body,
    )
    framework.add_api_route(
        RouteName.GRAPH_VERSIONS.value,
        deployment_handler(deployment, clock, team=team),
        methods=["POST"],
        operation_id="deploy_graph",
        status_code=201,
        response_model=DeployResponse,
        responses={
            200: {
                "model": DeployResponse,
                "description": "An equal version exists.",
            },
            **{status: {"model": ApiErrorEnvelope} for status in (401, 403, 500, 503)},
        },
        openapi_extra=graph_body,
    )


def _register_trigger(framework: FastAPI, trigger: TriggerHandler) -> None:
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
                    "application/json": {"schema": TriggerRequest.model_json_schema()}
                },
            },
        },
    )


def _register_launchable_graphs(
    framework: FastAPI, launchable: LaunchableGraphsRoute
) -> None:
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
        "schema": GraphVersionQuery.model_json_schema()["properties"]["graph_version"],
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
