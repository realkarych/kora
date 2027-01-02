from dataclasses import dataclass

from fastapi import FastAPI
from pydantic import BaseModel

from kora.api.action_status import RunActionsRoute
from kora.api.artifact_routes import (
    ArtifactDetailRoute,
    ArtifactLineageRoute,
    RunArtifactsRoute,
)
from kora.api.attempt_trace import AttemptTraceRoute
from kora.api.benchmark_provider import BenchmarkProvider
from kora.api.console_routes import ConsoleRoutes
from kora.api.eval_compare import EvalCompareRoute
from kora.api.graph_services import GraphServices
from kora.api.judge_worker import JudgeInstallation
from kora.api.review_judge import Provider
from kora.api.routes import RouteName
from kora.api.run_cancellation import RunCancellationRoutes
from kora.api.run_cost_route import RunCostRoute
from kora.api.run_event_route import RunEventRoute
from kora.api.run_inputs_route import RunInputsRoute
from kora.api.run_list_route import RunListRoute
from kora.api.run_patches import RunPatchesRoute
from kora.api.run_result_route import RunResultRoute
from kora.api.run_review import ReviewRoutes
from kora.api.team_routes import TeamRoutes
from kora.api.worktrees import WorktreePruner
from kora.models.action_status import ActionsQuery, ExternalActionPage
from kora.models.artifacts import (
    ArtifactDetail,
    ArtifactPage,
    ArtifactsQuery,
    LineagePage,
    LineageQuery,
)
from kora.models.errors import ApiErrorEnvelope
from kora.models.run_cost import RunCostTree
from kora.models.run_events import RunEventPage, RunEventsQuery
from kora.models.run_inputs import RunInputs
from kora.models.run_list import RunListPage, RunListQuery
from kora.models.run_result import RunResult
from kora.protocols.authentication import Authenticator
from kora.protocols.time import Clock


def _query_parameters(query: type[BaseModel]) -> dict[str, object]:
    properties = query.model_json_schema()["properties"]
    return {
        "parameters": [
            {"name": name, "in": "query", "schema": properties[name]}
            for name in query.model_fields
        ]
    }


def _read_errors() -> dict[int | str, dict[str, object]]:
    return {
        status: {"model": ApiErrorEnvelope}
        for status in (401, 403, 404, 409, 422, 500, 503)
    }


@dataclass(frozen=True, slots=True, kw_only=True)
class RunRoutes:
    events: RunEventRoute | None
    listing: RunListRoute | None
    cancellation: RunCancellationRoutes | None
    cost: RunCostRoute | None
    inputs: RunInputsRoute | None
    attempt_trace: AttemptTraceRoute | None
    patches: RunPatchesRoute | None
    worktree_pruner: WorktreePruner | None
    actions: RunActionsRoute | None
    result: RunResultRoute | None
    review_provider: Provider | None
    judge_installation: JudgeInstallation | None
    benchmark_provider: BenchmarkProvider | None
    artifacts: RunArtifactsRoute | None
    artifact_detail: ArtifactDetailRoute | None
    artifact_lineage: ArtifactLineageRoute | None

    def register(
        self,
        framework: FastAPI,
        authenticator: Authenticator,
        clock: Clock,
        *,
        team: TeamRoutes | None,
        console: ConsoleRoutes | None,
        deployment: GraphServices | None,
    ) -> None:
        if self.listing is not None:
            framework.add_api_route(
                RouteName.RUN_LIST.value,
                self.listing,
                methods=["GET"],
                operation_id="list_runs",
                response_model=RunListPage,
                responses={
                    status: {"model": ApiErrorEnvelope}
                    for status in (401, 403, 409, 422, 500, 503)
                },
                openapi_extra=_query_parameters(RunListQuery),
            )
        if self.events is not None:
            framework.add_api_route(
                RouteName.RUN_EVENTS.value,
                self.events,
                methods=["GET"],
                operation_id="list_run_events",
                response_model=RunEventPage,
                responses=_read_errors(),
                openapi_extra=_query_parameters(RunEventsQuery),
            )
        if self.cancellation is not None:
            self.cancellation.register(framework, clock, console)
        if self.cost is not None:
            framework.add_api_route(
                RouteName.RUN_COST.value,
                self.cost,
                methods=["GET"],
                operation_id="get_run_cost",
                response_model=RunCostTree,
                responses=_read_errors(),
            )
        if self.attempt_trace is not None:
            self.attempt_trace.register(framework, authenticator, clock, console)
        if self.worktree_pruner is not None:
            if (
                team is not None
                or deployment is None
                or not deployment.selection.personal
            ):
                raise ValueError("Worktree cleanup requires a personal installation.")
            self.worktree_pruner.register(framework, authenticator)
        if self.patches is not None:
            if team is None:
                raise ValueError("Patch downloads require Team authentication.")
            self.patches.register(framework, authenticator, clock, team.console)
        if self.inputs is not None:
            framework.add_api_route(
                RouteName.RUN_INPUTS.value,
                self.inputs,
                methods=["GET"],
                operation_id="get_run_inputs",
                response_model=RunInputs,
                responses=_read_errors(),
            )
        if self.result is not None:
            EvalCompareRoute(self.result, authenticator, clock).register(framework)
            ReviewRoutes(
                self.result,
                authenticator,
                clock,
                console,
                self.review_provider,
                installation=self.judge_installation,
                benchmark_provider=self.benchmark_provider,
            ).register(framework)
            framework.add_api_route(
                RouteName.RUN_RESULT.value,
                self.result,
                methods=["GET"],
                operation_id="get_run_result",
                response_model=RunResult,
                responses=_read_errors(),
            )
        if self.actions is not None:
            framework.add_api_route(
                RouteName.RUN_ACTIONS.value,
                self.actions,
                methods=["GET"],
                operation_id="list_run_actions",
                response_model=ExternalActionPage,
                responses=_read_errors(),
                openapi_extra=_query_parameters(ActionsQuery),
            )
        self._register_artifacts(framework)

    def _register_artifacts(self, framework: FastAPI) -> None:
        if self.artifacts is not None:
            framework.add_api_route(
                RouteName.RUN_ARTIFACTS.value,
                self.artifacts,
                methods=["GET"],
                operation_id="list_run_artifacts",
                response_model=ArtifactPage,
                responses=_read_errors(),
                openapi_extra=_query_parameters(ArtifactsQuery),
            )
        if self.artifact_detail is not None:
            framework.add_api_route(
                RouteName.ARTIFACT_DETAIL.value,
                self.artifact_detail,
                methods=["GET"],
                operation_id="get_artifact",
                response_model=ArtifactDetail,
                responses=_read_errors(),
            )
        if self.artifact_lineage is not None:
            properties = LineageQuery.model_json_schema()["properties"]
            framework.add_api_route(
                RouteName.ARTIFACT_LINEAGE.value,
                self.artifact_lineage,
                methods=["GET"],
                operation_id="get_artifact_lineage",
                response_model=LineagePage,
                responses=_read_errors(),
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
