from dataclasses import dataclass
from enum import StrEnum

from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.routing import Match
from starlette.types import Scope

from kora.models.console import LOGIN_LINK_PATH, REDEEM_PATH

RECOGNIZED_METHODS: frozenset[str] = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}
)


class RouteName(StrEnum):
    HEALTH = "/healthz"
    SCHEMA = "/api/v1/openapi.json"
    LAUNCHABLE_GRAPHS = "/api/v1/namespaces/{ns}/launchable-graphs"
    LAUNCHABLE_GRAPH = "/api/v1/namespaces/{ns}/launchable-graphs/{graph}"
    GRAPH_VERSIONS = "/api/v1/namespaces/{ns}/graphs/{graph}/versions"
    GRAPH_DEFAULT = "/api/v1/namespaces/{ns}/graphs/{graph}/default-version"
    GRAPH_RUNS = "/api/v1/namespaces/{ns}/graphs/{graph}/runs"
    TRIGGERS = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers"
    WEEKLY = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/weekly"
    PAUSE_WEEKLY = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/weekly/pause"
    RESUME_WEEKLY = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/weekly/resume"
    WEBHOOK = "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/webhooks/{trigger_name}"
    WEBHOOK_STATUS = WEBHOOK + "/status"
    PAUSE_WEBHOOK = WEBHOOK + "/pause"
    RESUME_WEBHOOK = WEBHOOK + "/resume"
    DELIVER_WEBHOOK = "/api/v1/hooks/{ns}/{graph}/{trigger_name}"
    RUN_EVENTS = "/api/v1/namespaces/{ns}/runs/{run}/events"
    RUN_COST = "/api/v1/namespaces/{ns}/runs/{run}/cost"
    BOUND_INBOX = "/api/v1/namespaces/{ns}/inbox/bound"
    BOUND_REVIEW = "/api/v1/namespaces/{ns}/inbox/bound/{item}"
    BOUND_ANSWER = "/api/v1/namespaces/{ns}/inbox/bound/{item}/respond"
    RUN_ARTIFACTS = "/api/v1/namespaces/{ns}/runs/{run}/artifacts"
    ARTIFACT_DETAIL = "/api/v1/namespaces/{ns}/artifacts/{art}"
    ARTIFACT_LINEAGE = "/api/v1/namespaces/{ns}/artifacts/{art}/lineage"
    INBOX = "/api/v1/namespaces/{ns}/inbox"
    REVIEW = "/api/v1/namespaces/{ns}/inbox/{item}"
    ANSWER = "/api/v1/namespaces/{ns}/inbox/{item}/respond"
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
    CONSOLE_COST = "/console/api/v1/namespaces/{ns}/runs/{run}/cost"
    CONSOLE_RESULT = "/console/api/v1/namespaces/{ns}/runs/{run}/result"
    CONSOLE_GRAPHS = "/console/api/v1/namespaces/{ns}/launchable-graphs"
    CONSOLE_GRAPH = "/console/api/v1/namespaces/{ns}/launchable-graphs/{graph}"
    CONSOLE_START = "/console/api/v1/namespaces/{ns}/graphs/{graph}/runs"
    WORKERS = "/api/v1/workers"
    WORKER_CLAIMS = "/api/v1/workers/{worker_id:path}/claims"
    WORKER_HISTORY = "/api/v1/attempts/{att}/grants"
    USAGE = "/api/v1/attempts/{att}/usage"
    AGENT = "/api/v1/attempts/{att}/agent"
    HEARTBEAT = "/api/v1/attempts/{att}/heartbeat"


CONSOLE_ROUTES: dict[RouteName, frozenset[str]] = {
    RouteName.OIDC_LOGIN: frozenset({"GET"}),
    RouteName.OIDC_CALLBACK: frozenset({"GET"}),
    RouteName.TEAM_TOKENS: frozenset({"POST"}),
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
    RouteName.CONSOLE_COST: frozenset({"GET"}),
    RouteName.CONSOLE_INBOX: frozenset({"GET"}),
    RouteName.CONSOLE_REVIEW: frozenset({"GET"}),
    RouteName.CONSOLE_ANSWER: frozenset({"POST"}),
    RouteName.CONSOLE_RESULT: frozenset({"GET"}),
    RouteName.CONSOLE_GRAPHS: frozenset({"GET"}),
    RouteName.CONSOLE_GRAPH: frozenset({"GET"}),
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
    RouteName.GRAPH_VERSIONS: frozenset({"POST"}),
    RouteName.GRAPH_DEFAULT: frozenset({"PUT"}),
    RouteName.GRAPH_RUNS: frozenset({"POST"}),
    RouteName.TRIGGERS: frozenset({"GET"}),
    RouteName.WEEKLY: frozenset({"PUT"}),
    RouteName.PAUSE_WEEKLY: frozenset({"POST"}),
    RouteName.RESUME_WEEKLY: frozenset({"POST"}),
    RouteName.RUN_EVENTS: frozenset({"GET"}),
    RouteName.RUN_COST: frozenset({"GET"}),
    RouteName.BOUND_INBOX: frozenset({"GET"}),
    RouteName.BOUND_REVIEW: frozenset({"GET"}),
    RouteName.BOUND_ANSWER: frozenset({"POST"}),
    RouteName.RUN_ARTIFACTS: frozenset({"GET"}),
    RouteName.ARTIFACT_DETAIL: frozenset({"GET"}),
    RouteName.ARTIFACT_LINEAGE: frozenset({"GET"}),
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
        RouteName.GRAPH_VERSIONS,
        RouteName.GRAPH_DEFAULT,
        RouteName.GRAPH_RUNS,
        RouteName.TRIGGERS,
        RouteName.WEEKLY,
        RouteName.PAUSE_WEEKLY,
        RouteName.RESUME_WEEKLY,
        *WEBHOOK_MANAGEMENT,
        RouteName.RUN_EVENTS,
        RouteName.RUN_COST,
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
        RouteName.LOGIN_LINKS,
        RouteName.WORKERS,
        RouteName.WORKER_CLAIMS,
        RouteName.WORKER_HISTORY,
        RouteName.USAGE,
        RouteName.HEARTBEAT,
        RouteName.AGENT,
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
        routes: list[ActiveRoute] = []
        for route in application.routes:
            if not isinstance(route, APIRoute) or route.path not in set(RouteName):
                raise ValueError("The API handler inventory is invalid.")
            name = RouteName(route.path)
            methods = frozenset(route.methods or ())
            if methods != ROUTE_METHODS[name]:
                raise ValueError("The API handler inventory is invalid.")
            routes.append(ActiveRoute(route, name, methods))
        names = {route.name for route in routes}
        if len(names) != len(routes) or not REQUIRED_ROUTES <= names:
            raise ValueError("The API handler inventory is invalid.")
        self.routes = tuple(routes)

    def match(self, scope: Scope) -> ActiveRoute | None:
        for route in self.routes:
            matched, _ = route.route.matches(scope)
            if matched in (Match.FULL, Match.PARTIAL):
                return route
        return None
