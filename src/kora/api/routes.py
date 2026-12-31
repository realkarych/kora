from dataclasses import dataclass
from enum import StrEnum

from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.routing import Match
from starlette.types import Scope

from kora.models.console import LOGIN_LINK_PATH, REDEEM_PATH
from kora.models.team_http_worker import (
    WORKER_AGENT_COMPLETE_PATH,
    WORKER_AGENT_SEAL_PATH,
    WORKER_INPUTS_PATH,
)
from kora.models.worktrees import PRUNE_PATH

RECOGNIZED_METHODS: frozenset[str] = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}
)


class RouteName(StrEnum):
    PRUNE_WORKTREES = PRUNE_PATH
    HEALTH = "/healthz"
    SCHEMA = "/api/v1/openapi.json"
    LAUNCHABLE_GRAPHS = "/api/v1/namespaces/{ns}/launchable-graphs"
    LAUNCHABLE_GRAPH = "/api/v1/namespaces/{ns}/launchable-graphs/{graph}"
    GRAPH_TOPOLOGY = LAUNCHABLE_GRAPH + "/topology"
    GRAPH_ROTATION = "/api/v1/namespaces/{ns}/graphs/{graph}/rotation"
    GRAPH_STATE = "/api/v1/namespaces/{ns}/graphs/{graph}/state"
    GRAPH_PREFLIGHT = "/api/v1/namespaces/{ns}/graphs/{graph}/preflight"
    GRAPH_VERSIONS = "/api/v1/namespaces/{ns}/graphs/{graph}/versions"
    CANDIDATES = "/api/v1/namespaces/{ns}/graphs/{graph}/candidates"
    CONSOLE_CANDIDATES = "/console" + CANDIDATES
    GRAPH_DEFAULT = "/api/v1/namespaces/{ns}/graphs/{graph}/default-version"
    EVALUATIONS = "/api/v1/namespaces/{ns}/graphs/{graph}/evals"
    EXPERIMENTS = "/api/v1/namespaces/{ns}/graphs/{graph}/experiments"
    CONSOLE_EXPERIMENTS = "/console" + EXPERIMENTS
    CONSOLE_EVALUATIONS = "/console" + EVALUATIONS
    EVAL_COMPARE = "/api/v1/namespaces/{ns}/graphs/{graph}/evals/compare"
    GRAPH_RUNS = "/api/v1/namespaces/{ns}/graphs/{graph}/runs"
    TRIGGERS = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers"
    CRON = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/cron"
    PAUSE_CRON = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/cron/pause"
    RESUME_CRON = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/cron/resume"
    WEBHOOK = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/webhooks/{trigger_name}"
    WEBHOOK_STATUS = WEBHOOK + "/status"
    PAUSE_WEBHOOK = WEBHOOK + "/pause"
    RESUME_WEBHOOK = WEBHOOK + "/resume"
    DELIVER_WEBHOOK = "/api/v1/hooks/{ns}/{graph}/{trigger_name}"
    RUN_EVENTS = "/api/v1/namespaces/{ns}/runs/{run}/events"
    RUN_LIST = "/api/v1/namespaces/{ns}/runs"
    CANCEL_PREVIEW = "/api/v1/namespaces/{ns}/runs/{run}/cancel-preview"
    CANCEL_RUN = "/api/v1/namespaces/{ns}/runs/{run}/cancel"
    RESOLVE_RUN = "/api/v1/namespaces/{ns}/runs/{run}/resolve"
    SIGNAL_RUN = "/api/v1/namespaces/{ns}/runs/{run}/signal"
    CONSOLE_CANCEL_PREVIEW = "/console" + CANCEL_PREVIEW
    CONSOLE_CANCEL_RUN = "/console" + CANCEL_RUN
    CONSOLE_RESOLVE_RUN = "/console" + RESOLVE_RUN
    CONSOLE_SIGNAL_RUN = "/console" + SIGNAL_RUN
    RUN_REVIEW = "/api/v1/namespaces/{ns}/runs/{run}/review"
    CONSOLE_REVIEW_RUN = "/console" + RUN_REVIEW
    RUN_COST = "/api/v1/namespaces/{ns}/runs/{run}/cost"
    ATTEMPT_TRACE = "/api/v1/namespaces/{ns}/runs/{run}/attempts/{attempt}/trace"
    CONSOLE_ATTEMPT_TRACE = "/console" + ATTEMPT_TRACE
    RUN_PATCHES = "/api/v1/namespaces/{ns}/runs/{run}/patches"
    CONSOLE_RUN_PATCHES = "/console" + RUN_PATCHES
    RUN_INPUTS = "/api/v1/namespaces/{ns}/runs/{run}/inputs"
    RUN_ACTIONS = "/api/v1/namespaces/{ns}/runs/{run}/actions"
    BOUND_INBOX = "/api/v1/namespaces/{ns}/inbox/bound"
    BOUND_REVIEW = "/api/v1/namespaces/{ns}/inbox/bound/{item}"
    BOUND_ANSWER = "/api/v1/namespaces/{ns}/inbox/bound/{item}/respond"
    RUN_ARTIFACTS = "/api/v1/namespaces/{ns}/runs/{run}/artifacts"
    ARTIFACT_DETAIL = "/api/v1/namespaces/{ns}/artifacts/{art}"
    ARTIFACT_LINEAGE = "/api/v1/namespaces/{ns}/artifacts/{art}/lineage"
    PERSONAL_INBOX = "/api/v1/namespaces/{ns}/personal-inbox"
    PERSONAL_INBOX_ACK = "/api/v1/namespaces/{ns}/personal-inbox/{item}/ack"
    CONSOLE_PERSONAL_INBOX = "/console" + PERSONAL_INBOX
    CONSOLE_PERSONAL_INBOX_ACK = "/console" + PERSONAL_INBOX_ACK
    INBOX = "/api/v1/namespaces/{ns}/inbox"
    REVIEW = "/api/v1/namespaces/{ns}/inbox/{item}"
    ANSWER = "/api/v1/namespaces/{ns}/inbox/{item}/respond"
    CONSOLE_BOUND_INBOX = "/console" + BOUND_INBOX
    CONSOLE_BOUND_REVIEW = "/console" + BOUND_REVIEW
    CONSOLE_BOUND_ANSWER = "/console" + BOUND_ANSWER
    CONSOLE_INBOX = "/console/api/v1/namespaces/{ns}/inbox"
    CONSOLE_REVIEW = "/console/api/v1/namespaces/{ns}/inbox/{item}"
    CONSOLE_ANSWER = "/console/api/v1/namespaces/{ns}/inbox/{item}/respond"
    RUN_RESULT = "/api/v1/namespaces/{ns}/runs/{run}/result"
    OIDC_LOGIN = "/api/v1/auth/oidc/login"
    OIDC_CALLBACK = "/api/v1/auth/oidc/callback"
    TEAM_TOKENS = "/api/v1/auth/tokens"
    REVOKE_TEAM_CREDENTIAL = "/api/v1/auth/tokens/{token_id}"
    LOGIN_LINKS = LOGIN_LINK_PATH
    REDEEM_LOGIN = REDEEM_PATH
    CONSOLE_LOGOUT = "/api/v1/auth/session"
    CURRENT_SESSION = "/api/v1/auth/current-session"
    CONSOLE_ROOT = "/"
    SESSION_PAGE = "/console/session"
    CONSOLE_PAGE = "/console/runs/{ns}/{run}"
    CONSOLE_ASSET = "/assets/{asset}"
    CONSOLE_EVENTS = "/console/api/v1/namespaces/{ns}/runs/{run}/events"
    CONSOLE_RUN_LIST = "/console/api/v1/namespaces/{ns}/runs"
    CONSOLE_COST = "/console/api/v1/namespaces/{ns}/runs/{run}/cost"
    CONSOLE_INPUTS = "/console/api/v1/namespaces/{ns}/runs/{run}/inputs"
    CONSOLE_ACTIONS = "/console/api/v1/namespaces/{ns}/runs/{run}/actions"
    CONSOLE_RESULT = "/console/api/v1/namespaces/{ns}/runs/{run}/result"
    CONSOLE_RUN_ARTIFACTS = "/console/api/v1/namespaces/{ns}/runs/{run}/artifacts"
    CONSOLE_ARTIFACT_DETAIL = "/console/api/v1/namespaces/{ns}/artifacts/{art}"
    CONSOLE_ARTIFACT_LINEAGE = "/console/api/v1/namespaces/{ns}/artifacts/{art}/lineage"
    CONSOLE_GRAPHS = "/console/api/v1/namespaces/{ns}/launchable-graphs"
    CONSOLE_GRAPH = "/console/api/v1/namespaces/{ns}/launchable-graphs/{graph}"
    CONSOLE_TOPOLOGY = CONSOLE_GRAPH + "/topology"
    CONSOLE_START = "/console/api/v1/namespaces/{ns}/graphs/{graph}/runs"
    WORKERS = "/api/v1/workers"
    WORKER_CLAIMS = "/api/v1/workers/{worker_id:path}/claims"
    WORKER_HISTORY = "/api/v1/attempts/{att}/grants"
    USAGE = "/api/v1/attempts/{att}/usage"
    AGENT = "/api/v1/attempts/{att}/agent"
    HEARTBEAT = "/api/v1/attempts/{att}/heartbeat"
    ADMIN_MEMBERSHIPS = "/api/v1/namespaces/{ns}/memberships"
    ADMIN_MEMBERSHIP = "/api/v1/namespaces/{ns}/memberships/{owner_id}"
    ADMIN_GRAPH_ACCOUNT = "/api/v1/namespaces/{ns}/graphs/{graph}/account"
    ADMIN_IDENTITIES = "/api/v1/admin/identities"
    ADMIN_IDENTITY = "/api/v1/admin/identities/{owner_id}"
    ADMIN_CREDENTIAL = "/api/v1/admin/tokens/{token_id}"
    WORKER_INPUTS = WORKER_INPUTS_PATH
    WORKER_AGENT_SEAL = WORKER_AGENT_SEAL_PATH
    WORKER_AGENT_COMPLETE = WORKER_AGENT_COMPLETE_PATH


WORKER_AGENT_ROUTES: frozenset[RouteName] = frozenset(
    {
        RouteName.WORKER_INPUTS,
        RouteName.WORKER_AGENT_SEAL,
        RouteName.WORKER_AGENT_COMPLETE,
    }
)
CONSOLE_ROUTES: dict[RouteName, frozenset[str]] = {
    RouteName.OIDC_LOGIN: frozenset({"GET"}),
    RouteName.OIDC_CALLBACK: frozenset({"GET"}),
    RouteName.TEAM_TOKENS: frozenset({"GET", "POST"}),
    RouteName.REVOKE_TEAM_CREDENTIAL: frozenset({"DELETE"}),
    RouteName.LOGIN_LINKS: frozenset({"POST"}),
    RouteName.REDEEM_LOGIN: frozenset({"GET"}),
    RouteName.CONSOLE_LOGOUT: frozenset({"DELETE"}),
    RouteName.CURRENT_SESSION: frozenset({"GET"}),
    RouteName.CONSOLE_ROOT: frozenset({"GET"}),
    RouteName.SESSION_PAGE: frozenset({"GET"}),
    RouteName.CONSOLE_PAGE: frozenset({"GET"}),
    RouteName.CONSOLE_ASSET: frozenset({"GET"}),
    RouteName.CONSOLE_EVENTS: frozenset({"GET"}),
    RouteName.CONSOLE_RUN_LIST: frozenset({"GET"}),
    RouteName.CONSOLE_CANCEL_PREVIEW: frozenset({"GET"}),
    RouteName.CONSOLE_CANCEL_RUN: frozenset({"POST"}),
    RouteName.CONSOLE_RESOLVE_RUN: frozenset({"POST"}),
    RouteName.CONSOLE_SIGNAL_RUN: frozenset({"POST"}),
    RouteName.CONSOLE_REVIEW_RUN: frozenset({"GET", "POST"}),
    RouteName.CONSOLE_COST: frozenset({"GET"}),
    RouteName.CONSOLE_ATTEMPT_TRACE: frozenset({"GET"}),
    RouteName.CONSOLE_RUN_PATCHES: frozenset({"GET"}),
    RouteName.CONSOLE_INPUTS: frozenset({"GET"}),
    RouteName.CONSOLE_ACTIONS: frozenset({"GET"}),
    RouteName.CONSOLE_BOUND_INBOX: frozenset({"GET"}),
    RouteName.CONSOLE_BOUND_REVIEW: frozenset({"GET"}),
    RouteName.CONSOLE_BOUND_ANSWER: frozenset({"POST"}),
    RouteName.CONSOLE_PERSONAL_INBOX: frozenset({"GET"}),
    RouteName.CONSOLE_PERSONAL_INBOX_ACK: frozenset({"POST"}),
    RouteName.CONSOLE_INBOX: frozenset({"GET"}),
    RouteName.CONSOLE_REVIEW: frozenset({"GET"}),
    RouteName.CONSOLE_ANSWER: frozenset({"POST"}),
    RouteName.CONSOLE_RESULT: frozenset({"GET"}),
    RouteName.CONSOLE_RUN_ARTIFACTS: frozenset({"GET"}),
    RouteName.CONSOLE_ARTIFACT_DETAIL: frozenset({"GET"}),
    RouteName.CONSOLE_ARTIFACT_LINEAGE: frozenset({"GET"}),
    RouteName.CONSOLE_GRAPHS: frozenset({"GET"}),
    RouteName.CONSOLE_GRAPH: frozenset({"GET"}),
    RouteName.CONSOLE_TOPOLOGY: frozenset({"GET"}),
    RouteName.CONSOLE_EVALUATIONS: frozenset({"GET", "POST"}),
    RouteName.CONSOLE_EXPERIMENTS: frozenset({"GET", "POST"}),
    RouteName.CONSOLE_CANDIDATES: frozenset({"GET", "POST"}),
    RouteName.CONSOLE_START: frozenset({"POST"}),
}
WEBHOOK_MANAGEMENT: dict[RouteName, frozenset[str]] = {
    RouteName.WEBHOOK: frozenset({"PUT"}),
    RouteName.WEBHOOK_STATUS: frozenset({"GET"}),
    RouteName.PAUSE_WEBHOOK: frozenset({"POST"}),
    RouteName.RESUME_WEBHOOK: frozenset({"POST"}),
}
ROUTE_METHODS: dict[RouteName, frozenset[str]] = {
    RouteName.HEALTH: frozenset({"GET"}),
    RouteName.SCHEMA: frozenset({"GET"}),
    RouteName.LAUNCHABLE_GRAPHS: frozenset({"GET"}),
    RouteName.LAUNCHABLE_GRAPH: frozenset({"GET"}),
    RouteName.GRAPH_TOPOLOGY: frozenset({"GET"}),
    RouteName.GRAPH_ROTATION: frozenset({"GET"}),
    RouteName.GRAPH_STATE: frozenset({"GET"}),
    RouteName.GRAPH_PREFLIGHT: frozenset({"POST"}),
    RouteName.GRAPH_VERSIONS: frozenset({"POST"}),
    RouteName.EVALUATIONS: frozenset({"GET", "POST"}),
    RouteName.EXPERIMENTS: frozenset({"GET", "POST"}),
    RouteName.CANDIDATES: frozenset({"GET", "POST"}),
    RouteName.GRAPH_DEFAULT: frozenset({"PUT"}),
    RouteName.EVAL_COMPARE: frozenset({"POST"}),
    RouteName.GRAPH_RUNS: frozenset({"POST"}),
    RouteName.TRIGGERS: frozenset({"GET"}),
    RouteName.CRON: frozenset({"PUT"}),
    RouteName.PAUSE_CRON: frozenset({"POST"}),
    RouteName.RESUME_CRON: frozenset({"POST"}),
    RouteName.RUN_EVENTS: frozenset({"GET"}),
    RouteName.RUN_LIST: frozenset({"GET"}),
    RouteName.CANCEL_PREVIEW: frozenset({"GET"}),
    RouteName.CANCEL_RUN: frozenset({"POST"}),
    RouteName.RESOLVE_RUN: frozenset({"POST"}),
    RouteName.SIGNAL_RUN: frozenset({"POST"}),
    RouteName.RUN_REVIEW: frozenset({"GET", "POST"}),
    RouteName.RUN_COST: frozenset({"GET"}),
    RouteName.ATTEMPT_TRACE: frozenset({"GET"}),
    RouteName.PRUNE_WORKTREES: frozenset({"POST"}),
    RouteName.RUN_PATCHES: frozenset({"GET"}),
    RouteName.RUN_INPUTS: frozenset({"GET"}),
    RouteName.RUN_ACTIONS: frozenset({"GET"}),
    RouteName.BOUND_INBOX: frozenset({"GET"}),
    RouteName.BOUND_REVIEW: frozenset({"GET"}),
    RouteName.BOUND_ANSWER: frozenset({"POST"}),
    RouteName.RUN_ARTIFACTS: frozenset({"GET"}),
    RouteName.ARTIFACT_DETAIL: frozenset({"GET"}),
    RouteName.ARTIFACT_LINEAGE: frozenset({"GET"}),
    RouteName.PERSONAL_INBOX: frozenset({"GET"}),
    RouteName.PERSONAL_INBOX_ACK: frozenset({"POST"}),
    RouteName.INBOX: frozenset({"GET"}),
    RouteName.REVIEW: frozenset({"GET"}),
    RouteName.ANSWER: frozenset({"POST"}),
    RouteName.RUN_RESULT: frozenset({"GET"}),
    RouteName.WORKERS: frozenset({"POST"}),
    RouteName.WORKER_CLAIMS: frozenset({"POST"}),
    RouteName.WORKER_HISTORY: frozenset({"GET"}),
    RouteName.USAGE: frozenset({"POST"}),
    RouteName.AGENT: frozenset({"POST"}),
    RouteName.HEARTBEAT: frozenset({"POST"}),
    RouteName.ADMIN_MEMBERSHIPS: frozenset({"GET"}),
    RouteName.ADMIN_MEMBERSHIP: frozenset({"PUT", "DELETE"}),
    RouteName.ADMIN_GRAPH_ACCOUNT: frozenset({"GET", "PUT"}),
    RouteName.ADMIN_IDENTITIES: frozenset({"POST"}),
    RouteName.ADMIN_IDENTITY: frozenset({"PATCH"}),
    RouteName.ADMIN_CREDENTIAL: frozenset({"DELETE"}),
    RouteName.WORKER_INPUTS: frozenset({"POST"}),
    RouteName.WORKER_AGENT_SEAL: frozenset({"POST"}),
    RouteName.WORKER_AGENT_COMPLETE: frozenset({"POST"}),
    **CONSOLE_ROUTES,
    **WEBHOOK_MANAGEMENT,
    RouteName.DELIVER_WEBHOOK: frozenset({"POST"}),
}
REQUIRED_ROUTES: frozenset[RouteName] = frozenset({RouteName.HEALTH, RouteName.SCHEMA})
PROTECTED_ROUTES: frozenset[RouteName] = frozenset(
    {
        RouteName.SCHEMA,
        RouteName.LAUNCHABLE_GRAPHS,
        RouteName.LAUNCHABLE_GRAPH,
        RouteName.GRAPH_TOPOLOGY,
        RouteName.GRAPH_ROTATION,
        RouteName.GRAPH_STATE,
        RouteName.GRAPH_PREFLIGHT,
        RouteName.GRAPH_VERSIONS,
        RouteName.EVALUATIONS,
        RouteName.EXPERIMENTS,
        RouteName.CANDIDATES,
        RouteName.GRAPH_DEFAULT,
        RouteName.EVAL_COMPARE,
        RouteName.GRAPH_RUNS,
        RouteName.TRIGGERS,
        RouteName.CRON,
        RouteName.PAUSE_CRON,
        RouteName.RESUME_CRON,
        *WEBHOOK_MANAGEMENT,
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
        RouteName.BOUND_INBOX,
        RouteName.BOUND_REVIEW,
        RouteName.BOUND_ANSWER,
        RouteName.RUN_ARTIFACTS,
        RouteName.ARTIFACT_DETAIL,
        RouteName.ARTIFACT_LINEAGE,
        RouteName.PERSONAL_INBOX,
        RouteName.PERSONAL_INBOX_ACK,
        RouteName.INBOX,
        RouteName.REVIEW,
        RouteName.ANSWER,
        RouteName.RUN_RESULT,
        RouteName.LOGIN_LINKS,
        RouteName.WORKERS,
        RouteName.WORKER_CLAIMS,
        RouteName.WORKER_HISTORY,
        RouteName.USAGE,
        RouteName.HEARTBEAT,
        RouteName.AGENT,
        RouteName.ADMIN_MEMBERSHIPS,
        RouteName.ADMIN_MEMBERSHIP,
        RouteName.ADMIN_GRAPH_ACCOUNT,
        RouteName.ADMIN_IDENTITIES,
        RouteName.ADMIN_IDENTITY,
        RouteName.ADMIN_CREDENTIAL,
        RouteName.WORKER_INPUTS,
        RouteName.WORKER_AGENT_SEAL,
        RouteName.WORKER_AGENT_COMPLETE,
    }
)


@dataclass(frozen=True)
class ActiveRoute:
    route: APIRoute
    name: RouteName
    methods: frozenset[str]

    @property
    def allowed(self) -> str:
        return ", ".join(sorted(self.methods))


class ActiveCatalog:
    def __init__(self, application: FastAPI) -> None:
        first: dict[RouteName, APIRoute] = {}
        methods_by_name: dict[RouteName, frozenset[str]] = {}
        for route in application.routes:
            if not isinstance(route, APIRoute) or route.path not in set(RouteName):
                raise ValueError("The API handler inventory is invalid.")
            name = RouteName(route.path)
            methods = frozenset(route.methods or ())
            existing = methods_by_name.get(name, frozenset())
            if not methods or methods & existing:
                raise ValueError("The API handler inventory is invalid.")
            first.setdefault(name, route)
            methods_by_name[name] = existing | methods
        if not REQUIRED_ROUTES <= methods_by_name.keys():
            raise ValueError("The API handler inventory is invalid.")
        routes: list[ActiveRoute] = []
        for name, methods in methods_by_name.items():
            if methods != ROUTE_METHODS[name]:
                raise ValueError("The API handler inventory is invalid.")
            routes.append(ActiveRoute(first[name], name, methods))
        self.routes = tuple(routes)

    def match(self, scope: Scope) -> ActiveRoute | None:
        for route in self.routes:
            matched, child = route.route.matches(scope)
            if matched in (Match.FULL, Match.PARTIAL):
                if (
                    route.name
                    in (
                        RouteName.REVIEW,
                        RouteName.CONSOLE_REVIEW,
                        RouteName.ANSWER,
                        RouteName.CONSOLE_ANSWER,
                    )
                    and child["path_params"]["item"] == "bound"
                ):
                    continue
                return route
        return None
