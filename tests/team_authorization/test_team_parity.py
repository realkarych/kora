import ast
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import AsyncClient
from starlette.responses import Response

from kora.api.application import AgentTransition, create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_limits import READ
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.installed_worker import installed_worker_profile
from kora.api.team_routes import TeamRoutes
from kora.api.worker_claims_route import WorkerClaimsRoute
from kora.api.worker_heartbeat_route import WorkerHeartbeatRoute
from kora.api.worker_history_route import WorkerHistoryRoute
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.api.worker_usage_route import WorkerUsageRoute
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.engine.admission_initialization import AdmissionInitialization
from kora.engine.worker_claim_poll import WorkerClaimPoll
from kora.ir.json import parse_json_object
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_service import TeamService
from tests.api.deployment_cases import LOCAL_CAPABILITIES, preparer
from tests.api.support import RequestIds, api_capture, storage_dir
from tests.api.test_console_sessions import ORIGIN
from tests.db.seed import Seeder
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.support.ast_modules import SourceModule, parse_module
from tests.support.parity import (
    FRONTEND_AUTH_OPERATIONS,
    normalized,
    schema_operations,
    uncovered_operations,
)
from tests.team_authorization.test_team_browser import CALLBACK

__all__ = ["api_capture", "client", "preparer", "signer", "storage_dir"]

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"
HEALTH_OPERATIONS: frozenset[tuple[str, str]] = frozenset({("GET", "/healthz")})
TEAM_BROWSER_AUTH_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/auth/oidc/login"),
        ("GET", "/api/v1/auth/oidc/callback"),
        ("POST", "/api/v1/auth/tokens"),
        ("DELETE", "/api/v1/auth/tokens/{}"),
    }
)
PRIVATE_WORKER_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/workers"),
        ("POST", "/api/v1/workers/{}/claims"),
        ("GET", "/api/v1/attempts/{}/grants"),
        ("POST", "/api/v1/attempts/{}/usage"),
        ("POST", "/api/v1/attempts/{}/heartbeat"),
        ("POST", "/api/v1/attempts/{}/agent"),
    }
)
STATIC_PARITY_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/namespaces/{}/graphs/{}/versions"),
        ("PUT", "/api/v1/namespaces/{}/graphs/{}/default-version"),
        ("POST", "/api/v1/namespaces/{}/graphs/{}/runs"),
        ("GET", "/api/v1/namespaces/{}/graphs/{}/triggers"),
        ("PUT", "/api/v1/namespaces/{}/graphs/{}/triggers/weekly"),
        ("POST", "/api/v1/namespaces/{}/graphs/{}/triggers/weekly/pause"),
        ("POST", "/api/v1/namespaces/{}/graphs/{}/triggers/weekly/resume"),
        ("GET", "/api/v1/namespaces/{}/launchable-graphs"),
        ("GET", "/api/v1/namespaces/{}/launchable-graphs/{}"),
        ("GET", "/api/v1/namespaces/{}/runs/{}/events"),
        ("GET", "/api/v1/namespaces/{}/runs/{}/cost"),
        ("GET", "/api/v1/namespaces/{}/runs/{}/result"),
    }
)
INBOX_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/namespaces/{}/inbox"),
        ("GET", "/api/v1/namespaces/{}/inbox/{}"),
        ("POST", "/api/v1/namespaces/{}/inbox/{}/respond"),
    }
)
HIDDEN_TEAM_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/openapi.json"),
        ("GET", "/console/session"),
        ("GET", "/console/runs/{}/{}"),
        ("GET", "/assets/{}"),
        ("GET", "/console/api/v1/namespaces/{}/runs/{}/events"),
        ("GET", "/console/api/v1/namespaces/{}/runs/{}/cost"),
        ("GET", "/console/api/v1/namespaces/{}/runs/{}/result"),
        ("GET", "/console/api/v1/namespaces/{}/launchable-graphs"),
        ("GET", "/console/api/v1/namespaces/{}/launchable-graphs/{}"),
        ("POST", "/console/api/v1/namespaces/{}/graphs/{}/runs"),
        ("GET", "/console/api/v1/namespaces/{}/inbox"),
        ("GET", "/console/api/v1/namespaces/{}/inbox/{}"),
        ("POST", "/console/api/v1/namespaces/{}/inbox/{}/respond"),
    }
)
CLASSIFIED_TEAM_OPERATIONS: frozenset[tuple[str, str]] = (
    HEALTH_OPERATIONS
    | FRONTEND_AUTH_OPERATIONS
    | TEAM_BROWSER_AUTH_OPERATIONS
    | STATIC_PARITY_OPERATIONS
    | INBOX_OPERATIONS
)
EXPECTED_STATIC_PARITY_GAPS: list[str] = [
    f"{surface}: {method} {path}"
    for surface in ("cli", "mcp")
    for method, path in sorted(TEAM_BROWSER_AUTH_OPERATIONS | INBOX_OPERATIONS)
]
FORBIDDEN_WORKER_ROUTE_NAMES: tuple[str, ...] = (
    "worker_registration",
    "worker_claims",
    "worker_history",
    "worker_usage",
    "agent_transition",
    "worker_heartbeat",
    "admission_initialization",
)


def _classify_unrecognized(operations: set[tuple[str, str]]) -> list[str]:
    leaked_workers = sorted(operations & PRIVATE_WORKER_OPERATIONS)
    unclassified = sorted(operations - CLASSIFIED_TEAM_OPERATIONS)
    return [
        *(f"worker: {method} {path}" for method, path in leaked_workers),
        *(
            f"unclassified: {method} {path}"
            for method, path in unclassified
            if (method, path) not in PRIVATE_WORKER_OPERATIONS
        ),
    ]


def _route_inventory(
    framework: FastAPI,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    public: list[tuple[str, str]] = []
    hidden: list[tuple[str, str]] = []
    for route in framework.routes:
        assert isinstance(route, APIRoute)
        target = public if route.include_in_schema else hidden
        for method in sorted(route.methods or ()):
            target.append((method.upper(), normalized(route.path)))
    return public, hidden


def _operation_ids(paths: Mapping[str, object]) -> list[str]:
    identifiers: list[str] = []
    for item in paths.values():
        assert isinstance(item, dict)
        methods = cast("dict[str, object]", item)
        for operation in methods.values():
            assert isinstance(operation, dict)
            fields = cast("dict[str, object]", operation)
            operation_id = fields.get("operationId")
            assert isinstance(operation_id, str)
            assert operation_id
            identifiers.append(operation_id)
    return identifiers


def _load_tree(module_name: str) -> ast.Module:
    path = SOURCE_ROOT.joinpath(*module_name.split(".")).with_suffix(".py")
    return parse_module(SourceModule(path, module_name))


def _is_name(node: ast.expr, expected: str) -> bool:
    return isinstance(node, ast.Name) and node.id == expected


def _is_answer_is_none(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Compare)
        and _is_name(node.left, "answer")
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.Is)
        and len(node.comparators) == 1
        and isinstance(node.comparators[0], ast.Constant)
        and node.comparators[0].value is None
    )


def _client_inbox_request(
    tree: ast.Module,
) -> tuple[frozenset[str], tuple[str, ...], str | None, str | None]:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "KoraClient":
            for member in node.body:
                if isinstance(member, ast.AsyncFunctionDef) and member.name == "inbox":
                    base_segments: tuple[str, ...] = ()
                    item_separator: str | None = None
                    methods: frozenset[str] = frozenset()
                    respond_suffix: str | None = None
                    for child in ast.walk(member):
                        if (
                            isinstance(child, ast.Assign)
                            and len(child.targets) == 1
                            and _is_name(child.targets[0], "path")
                            and isinstance(child.value, ast.JoinedStr)
                        ):
                            base_segments = tuple(
                                part.value
                                for part in child.value.values
                                if isinstance(part, ast.Constant)
                                and isinstance(part.value, str)
                            )
                        elif (
                            isinstance(child, ast.AugAssign)
                            and _is_name(child.target, "path")
                            and isinstance(child.op, ast.Add)
                            and isinstance(child.value, ast.BinOp)
                            and isinstance(child.value.op, ast.Add)
                            and isinstance(child.value.left, ast.Constant)
                            and isinstance(child.value.left.value, str)
                            and _is_name(child.value.right, "item")
                        ):
                            item_separator = child.value.left.value
                        elif (
                            isinstance(child, ast.Call)
                            and isinstance(child.func, ast.Attribute)
                            and _is_name(child.func.value, "self")
                            and child.func.attr == "_request_json"
                            and len(child.args) >= 2
                        ):
                            method_arg, path_arg = child.args[0], child.args[1]
                            if (
                                isinstance(method_arg, ast.IfExp)
                                and _is_answer_is_none(method_arg.test)
                                and isinstance(method_arg.body, ast.Constant)
                                and isinstance(method_arg.body.value, str)
                                and isinstance(method_arg.orelse, ast.Constant)
                                and isinstance(method_arg.orelse.value, str)
                            ):
                                methods = frozenset(
                                    {method_arg.body.value, method_arg.orelse.value}
                                )
                            if (
                                isinstance(path_arg, ast.IfExp)
                                and _is_answer_is_none(path_arg.test)
                                and _is_name(path_arg.body, "path")
                                and isinstance(path_arg.orelse, ast.BinOp)
                                and isinstance(path_arg.orelse.op, ast.Add)
                                and _is_name(path_arg.orelse.left, "path")
                                and isinstance(path_arg.orelse.right, ast.Constant)
                                and isinstance(path_arg.orelse.right.value, str)
                            ):
                                respond_suffix = path_arg.orelse.right.value
                    return methods, base_segments, item_separator, respond_suffix
    return frozenset(), (), None, None


def _cli_inbox_handlers(tree: ast.Module) -> dict[str, int]:
    handlers: dict[str, int] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        command_name: str | None = None
        for decorator in node.decorator_list:
            if (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Attribute)
                and decorator.func.attr == "command"
            ):
                for keyword in decorator.keywords:
                    if (
                        keyword.arg == "name"
                        and isinstance(keyword.value, ast.Constant)
                        and isinstance(keyword.value.value, str)
                        and keyword.value.value in {"inbox", "respond"}
                    ):
                        command_name = keyword.value.value
        if command_name is None:
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.Call) and _is_name(child.func, "inbox_command"):
                handlers[command_name] = len(child.args)
    return handlers


def _mcp_inbox_tools(tree: ast.Module) -> tuple[set[str], dict[str, bool]]:
    declared: set[str] = set()
    dispatched: dict[str, bool] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "Tool"
        ):
            for keyword in node.keywords:
                if (
                    keyword.arg == "name"
                    and isinstance(keyword.value, ast.Constant)
                    and isinstance(keyword.value.value, str)
                    and keyword.value.value in {"kora_inbox", "kora_respond"}
                ):
                    declared.add(keyword.value.value)
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and len(node.test.ops) == 1
            and isinstance(node.test.ops[0], ast.Eq)
            and len(node.test.comparators) == 1
            and isinstance(node.test.comparators[0], ast.Constant)
            and isinstance(node.test.comparators[0].value, str)
            and node.test.comparators[0].value in {"kora_inbox", "kora_respond"}
        ):
            for stmt in node.body:
                for child in ast.walk(stmt):
                    if (
                        isinstance(child, ast.Call)
                        and isinstance(child.func, ast.Attribute)
                        and child.func.attr == "inbox"
                    ):
                        has_answer = any(
                            keyword.arg == "answer" for keyword in child.keywords
                        )
                        dispatched[node.test.comparators[0].value] = has_answer
    return declared, dispatched


async def _unexpected_transition(att: str, body: AgentTransition) -> Response:
    raise AssertionError(f"unexpected transition for {att}: {body.phase}")


def _worker_route_application(
    name: str,
    database: Database,
    capture: Capture,
    clock: AuthorityClock,
    team: TeamRoutes,
) -> Callable[[], ApiExchange]:
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    limits = profile.limits
    identifiers = IdentifierGenerator(clock.now)
    runtimes = {"local": LOCAL_CAPABILITIES}
    match name:
        case "worker_registration":
            registration = WorkerRegistrationRoute(
                database, runtimes, clock, capture.diagnostics
            )
            return lambda: create_application(
                team.authenticator,
                capture.diagnostics,
                clock,
                RequestIds(),
                team=team,
                worker_registration=registration,
            )
        case "worker_claims":
            poll = WorkerClaimPoll(
                database, runtimes, clock, limits, profile.uncertainty
            )
            claims = WorkerClaimsRoute(poll)
            return lambda: create_application(
                team.authenticator,
                capture.diagnostics,
                clock,
                RequestIds(),
                team=team,
                worker_claims=claims,
            )
        case "worker_history":
            history = WorkerHistoryRoute(
                database,
                limits.history,
                clock,
                worker_bytes=limits.worker_bytes,
                read_timeout=limits.read_seconds,
            )
            return lambda: create_application(
                team.authenticator,
                capture.diagnostics,
                clock,
                RequestIds(),
                team=team,
                worker_history=history,
            )
        case "worker_usage":
            usage = WorkerUsageRoute(
                database, READ, clock, identifiers, lock_timeout_ms=1000
            )
            return lambda: create_application(
                team.authenticator,
                capture.diagnostics,
                clock,
                RequestIds(),
                team=team,
                worker_usage=usage,
            )
        case "agent_transition":
            return lambda: create_application(
                team.authenticator,
                capture.diagnostics,
                clock,
                RequestIds(),
                team=team,
                agent_transition=_unexpected_transition,
            )
        case "worker_heartbeat":
            heartbeat = WorkerHeartbeatRoute(
                database,
                limits.history,
                limits.expiry,
                clock,
                identifiers,
                worker_bytes=limits.worker_bytes,
                read_timeout=limits.read_seconds,
                lock_timeout_ms=1000,
            )
            return lambda: create_application(
                team.authenticator,
                capture.diagnostics,
                clock,
                RequestIds(),
                team=team,
                worker_heartbeat=heartbeat,
            )
        case "admission_initialization":
            admission = AdmissionInitialization(database, clock, identifiers.new)
            return lambda: create_application(
                team.authenticator,
                capture.diagnostics,
                clock,
                RequestIds(),
                team=team,
                admission_initialization=admission,
            )
        case _:
            raise AssertionError(f"unknown worker route argument: {name}")


@pytest.mark.asyncio
async def test_team_openapi_excludes_worker_routes_and_classifies_every_operation(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    preparer: DeploymentPreparer,
    storage_dir: Path,
) -> None:
    async with database.transaction() as writer:
        namespace_id = await Seeder(writer).namespace()
    clock = AuthorityClock()
    async with AsyncClient(trust_env=False) as transport:
        team = team_routes(
            ORIGIN,
            ConsoleAssets(b"doc", {}),
            database,
            clock,
            replace(client, redirect_uri=ORIGIN + CALLBACK),
            transport,
        )
        service = TeamService(
            database,
            namespace_id,
            storage_dir / "artifacts",
            clock,
            api_capture.diagnostics,
        )
        exchange = await service.application(preparer, team)
    framework = exchange.application
    assert isinstance(framework, FastAPI)

    schema = parse_json_object(framework.openapi())
    public_routes, hidden_routes = _route_inventory(framework)

    paths = schema["paths"]
    assert isinstance(paths, dict)
    operations = schema_operations(paths)
    buckets = (
        HEALTH_OPERATIONS,
        FRONTEND_AUTH_OPERATIONS,
        TEAM_BROWSER_AUTH_OPERATIONS,
        STATIC_PARITY_OPERATIONS,
        INBOX_OPERATIONS,
    )
    assert sum(len(bucket) for bucket in buckets) == len(CLASSIFIED_TEAM_OPERATIONS)
    assert operations == CLASSIFIED_TEAM_OPERATIONS
    assert _classify_unrecognized(operations) == []
    assert not (operations & PRIVATE_WORKER_OPERATIONS)
    assert not (set(hidden_routes) & PRIVATE_WORKER_OPERATIONS)
    assert len(public_routes) == len(set(public_routes))
    assert len(hidden_routes) == len(set(hidden_routes))
    assert set(public_routes) == operations
    assert set(hidden_routes) == HIDDEN_TEAM_ROUTES
    all_paths = {path for _, path in public_routes + hidden_routes}
    assert all("compile" not in path.lower() for path in all_paths)
    assert all("/workers" not in path and "/attempts" not in path for path in all_paths)
    operation_ids = _operation_ids(paths)
    assert len(operation_ids) == len(set(operation_ids))
    assert uncovered_operations(paths, SOURCE_ROOT) == EXPECTED_STATIC_PARITY_GAPS


def test_team_inbox_operations_have_client_cli_and_mcp_wiring() -> None:
    transport_tree = _load_tree("kora.client.transport")
    cli_inbox_tree = _load_tree("kora.cli.inbox")
    cli_main_tree = _load_tree("kora.__main__")
    mcp_operating_tree = _load_tree("kora.mcp.operating")

    methods, base_segments, item_separator, respond_suffix = _client_inbox_request(
        transport_tree
    )
    cli_handlers = _cli_inbox_handlers(cli_main_tree)
    cli_calls_inbox = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "inbox"
        and _is_name(node.func.value, "client")
        and any(keyword.arg == "answer" for keyword in node.keywords)
        for node in ast.walk(cli_inbox_tree)
    )
    declared_tools, dispatched_tools = _mcp_inbox_tools(mcp_operating_tree)

    assert methods == frozenset({"GET", "POST"})
    assert base_segments == ("/api/v1/namespaces/", "/inbox")
    assert item_separator == "/"
    assert respond_suffix == "/respond"
    assert cli_handlers == {"inbox": 6, "respond": 7}
    assert cli_calls_inbox is True
    assert declared_tools == {"kora_inbox", "kora_respond"}
    assert dispatched_tools == {"kora_inbox": False, "kora_respond": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", FORBIDDEN_WORKER_ROUTE_NAMES)
async def test_team_application_rejects_every_worker_route_argument(
    database: Database,
    api_capture: Capture,
    client: OidcClient,
    name: str,
) -> None:
    clock = AuthorityClock()
    async with AsyncClient(trust_env=False) as transport:
        team = team_routes(
            ORIGIN,
            ConsoleAssets(b"doc", {}),
            database,
            clock,
            replace(client, redirect_uri=ORIGIN + CALLBACK),
            transport,
        )
        build = _worker_route_application(name, database, api_capture, clock, team)

        with pytest.raises(
            ValueError, match="Team sign-in requires a separate application"
        ):
            build()


def test_classification_reports_worker_and_unclassified_leaks() -> None:
    operations = {
        ("GET", "/healthz"),
        ("POST", "/api/v1/workers"),
        ("POST", "/api/v1/attempts/{}/agent"),
        ("GET", "/api/v1/admin/debug"),
        ("POST", "/api/v1/auth/session"),
    }

    problems = _classify_unrecognized(operations)

    assert problems == [
        "worker: POST /api/v1/attempts/{}/agent",
        "worker: POST /api/v1/workers",
        "unclassified: GET /api/v1/admin/debug",
        "unclassified: POST /api/v1/auth/session",
    ]
