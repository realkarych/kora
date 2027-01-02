import asyncio

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.responses import Response
from starlette.types import Message

from kora.api.application import AgentTransition, create_application
from kora.api.benchmark_provider import configured_benchmark
from kora.api.console_assets import ConsoleAssets
from kora.api.console_sessions import ConsoleSessions
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_limits import READ
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.installed_worker import installed_worker_profile
from kora.api.judge_worker import JudgeInstallation, TeamJudgePeer
from kora.api.review_judge import configured_judge
from kora.api.routes import RouteName
from kora.api.run_event_route import RunEventRoute
from kora.api.run_list_route import RunListRoute
from kora.api.worker_claims_route import WorkerClaimsRoute
from kora.api.worker_heartbeat_route import WorkerHeartbeatRoute
from kora.api.worker_history_route import WorkerHistoryRoute
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.api.worker_usage_route import WorkerUsageRoute
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.observability import SecretAdmissionError
from kora.observability.settings import MAX_SECRETS
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.standalone.console import InstalledConsole
from tests.api.claim_support import poller
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.support import RequestIds, api_capture, deployment_services, lifespan
from tests.api.worker_support import CAPABILITIES
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture", "preparer"]


@pytest.mark.asyncio
async def test_ordered_registration_includes_hidden_and_optional_routes(
    database: Database, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = AuthorityClock()
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    limits = profile.limits
    identifiers = IdentifierGenerator(clock.now)

    async def transition(att: str, body: AgentTransition) -> Response:
        raise AssertionError("Unexpected agent transition")

    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
        worker_registration=WorkerRegistrationRoute(
            database, {"local": CAPABILITIES}, clock, api_capture.diagnostics
        ),
        worker_claims=WorkerClaimsRoute(poller(database, clock)),
        run_list=RunListRoute(database, clock),
        run_events=RunEventRoute(database, clock),
        worker_history=WorkerHistoryRoute(
            database,
            limits.history,
            clock,
            worker_bytes=limits.worker_bytes,
            read_timeout=limits.read_seconds,
        ),
        worker_usage=WorkerUsageRoute(
            database, READ, clock, identifiers, lock_timeout_ms=1000
        ),
        worker_heartbeat=WorkerHeartbeatRoute(
            database,
            limits.history,
            limits.expiry,
            clock,
            identifiers,
            worker_bytes=limits.worker_bytes,
            read_timeout=limits.read_seconds,
            lock_timeout_ms=1000,
        ),
        agent_transition=transition,
    )

    framework = app.application
    assert isinstance(framework, FastAPI)
    assert framework.openapi_schema is None
    ordered: list[tuple[str, str, str | None]] = []
    hidden: list[str] = []
    for route in framework.routes:
        assert isinstance(route, APIRoute)
        for method in sorted(route.methods or ()):
            ordered.append((route.path, method, route.operation_id))
        if not route.include_in_schema:
            hidden.append(route.path)
    assert ordered == [
        (RouteName.HEALTH, "GET", "health"),
        (RouteName.SCHEMA, "GET", None),
        (RouteName.GRAPH_ROTATION, "GET", "get_graph_rotation"),
        (RouteName.GRAPH_STATE, "GET", "get_graph_state"),
        (RouteName.GRAPH_PREFLIGHT, "POST", "preflight_graph"),
        (RouteName.GRAPH_VERSIONS, "POST", "deploy_graph"),
        (RouteName.GRAPH_RUNS, "POST", "trigger_run"),
        (RouteName.GRAPH_DEFAULT, "PUT", "set_graph_default"),
        (RouteName.TRIGGERS, "GET", "show_cron_schedule"),
        (RouteName.CRON, "PUT", "set_cron_schedule"),
        (RouteName.PAUSE_CRON, "POST", "pause_cron_schedule"),
        (RouteName.RESUME_CRON, "POST", "resume_cron_schedule"),
        (RouteName.LAUNCHABLE_GRAPHS, "GET", "list_launchable_graphs"),
        (RouteName.LAUNCHABLE_GRAPH, "GET", "get_launchable_graph"),
        (RouteName.GRAPH_TOPOLOGY, "GET", "get_graph_topology"),
        (RouteName.WORKERS, "POST", "register_worker"),
        (RouteName.WORKER_CLAIMS, "POST", "claim_worker"),
        (RouteName.RUN_LIST, "GET", "list_runs"),
        (RouteName.RUN_EVENTS, "GET", "list_run_events"),
        (RouteName.WORKER_HISTORY, "GET", "grant_history"),
        (RouteName.USAGE, "POST", "report_usage"),
        (RouteName.HEARTBEAT, "POST", "heartbeat_attempt"),
        (RouteName.AGENT, "POST", "transition_agent"),
        (RouteName.CURRENT_SESSION, "GET", "read_current_session"),
    ]
    assert hidden == [RouteName.SCHEMA, RouteName.AGENT]


def provider_application(
    database: Database, capture: Capture, *, injected_peer: TeamJudgePeer | None = None
) -> tuple[ApiExchange, ConsoleSessions]:
    clock = AuthorityClock()
    auth = StaticTokenAuthenticator({}, database)
    console = InstalledConsole(None, ConsoleAssets(b"doc", {})).routes(
        database, clock, auth
    )
    endpoint = "https://offline.example.test"
    environment = {
        "KORA_BENCHMARK_URL": endpoint,
        "KORA_BENCHMARK_TOKEN": "benchmark-placeholder",
        "KORA_BENCHMARK_PROFILES": (
            '[{"name":"example","harness":"recorded","model":"sample"}]'
        ),
        "KORA_REVIEW_JUDGE_URL": endpoint,
        "KORA_REVIEW_JUDGE_MODEL": "sample",
        "KORA_REVIEW_JUDGE_TOKEN": "review-placeholder",
    }
    app = create_application(
        auth,
        capture.diagnostics,
        clock,
        RequestIds(),
        benchmark_provider=configured_benchmark(environment),
        review_provider=configured_judge(environment),
        judge_installation=JudgeInstallation({}, injected_peer)
        if injected_peer
        else None,
        console=console,
    )
    return app, console.sessions


@pytest.mark.asyncio
async def test_provider_masks_and_sessions_belong_to_the_lifespan(
    database: Database, api_capture: Capture
) -> None:
    registry = api_capture.diagnostics.registry
    app, sessions = provider_application(database, api_capture)
    before = registry.count()

    async with lifespan(app):
        active = registry.count()
        closed = sessions.closed

    assert before == 0
    assert active == 2
    assert not closed
    assert registry.count() == 0
    assert sessions.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("count", "injected_peer"),
    [
        pytest.param(MAX_SECRETS - 1, None, id="configured_providers_at_capacity"),
        pytest.param(
            1,
            TeamJudgePeer("https://offline.example.test", ""),
            id="injected_invalid_peer",
        ),
    ],
)
async def test_partial_provider_setup_preserves_prior_registrations(
    database: Database,
    api_capture: Capture,
    count: int,
    injected_peer: TeamJudgePeer | None,
) -> None:
    diagnostics = api_capture.diagnostics
    registry = diagnostics.registry
    app, sessions = provider_application(
        database, api_capture, injected_peer=injected_peer
    )
    framework = app.application
    assert isinstance(framework, FastAPI)
    prior = [
        diagnostics.register_secret(f"prior-placeholder-{index}")
        for index in range(count)
    ]
    before = registry.snapshot()
    retained = registry.retained_bytes()

    try:
        with pytest.raises(SecretAdmissionError):
            async with framework.router.lifespan_context(framework):
                raise AssertionError("A rejected registration must prevent startup")
        preserved = registry.snapshot() == before
        remaining = registry.count(), registry.retained_bytes()
    finally:
        for registration in prior:
            registration.release()

    assert remaining == (count, retained)
    assert preserved
    assert sessions.closed
    assert registry.count() == 0


@pytest.mark.asyncio
async def test_lifespan_cancellation_releases_masks_and_closes_sessions(
    database: Database, api_capture: Capture
) -> None:
    app, sessions = provider_application(database, api_capture)
    sent: list[str] = []

    async def receive() -> Message:
        if sent:
            raise asyncio.CancelledError
        return {"type": "lifespan.startup"}

    async def send(message: Message) -> None:
        sent.append(message["type"])

    with pytest.raises(asyncio.CancelledError):
        await app({"type": "lifespan", "state": {}}, receive, send)

    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.failed"]
    assert api_capture.diagnostics.registry.count() == 0
    assert sessions.closed
