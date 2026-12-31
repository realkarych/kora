import ast
from pathlib import Path

import pytest

from kora.api.action_status import RunActionsRoute
from kora.api.application import create_application
from kora.api.artifact_routes import (
    ArtifactDetailRoute,
    ArtifactLineageRoute,
    RunArtifactsRoute,
)
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.personal_inbox import PersonalInboxRoutes
from kora.api.run_inputs_route import RunInputsRoute
from kora.api.run_list_route import RunListRoute
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.openapi import openapi_paths
from tests.api.support import RequestIds, api_capture, deployment_services
from tests.api.worker_support import CAPABILITIES, worker_application
from tests.plugins.authentication.support import AuthorityClock
from tests.support.ast_modules import write_module
from tests.support.parity import (
    MAX_BRANCH_STATES,
    client_operations,
    request_path,
    schema_operations,
    uncovered_operations,
)

__all__ = ["api_capture", "preparer"]

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"
DEPLOY = ("POST", "/api/v1/namespaces/{}/graphs/{}/versions")
CLIENT = """
GRAPH_VERSIONS_PATH: str = "/api/v1/namespaces/{ns}/graphs/{graph}/versions"


class KoraClient:
    async def deploy(self, ns, request):
        return await self._request_json("POST", GRAPH_VERSIONS_PATH.format(ns=ns))
"""
CALLER = """
async def deploy(client, namespace, request):
    return await client.deploy(namespace, request)
"""
UNRELATED_CALLER = """
async def deploy(tools, namespace, request):
    return await tools.deploy(namespace, request)
"""
PATHS: dict[str, object] = {
    "/healthz": {"get": {}},
    "/api/v1/namespaces/{ns}/graphs/{graph}/versions": {"post": {}},
}


def synthetic_tree(root: Path, *, cli: bool, mcp: bool) -> Path:
    write_module(root, "kora.client.transport", CLIENT)
    write_module(root, "kora.__main__", "")
    write_module(root, "kora.cli.graphs", CALLER if cli else UNRELATED_CALLER)
    write_module(root, "kora.mcp.stdio", CALLER if mcp else UNRELATED_CALLER)
    return root


@pytest.mark.asyncio
async def test_parity_operations_are_reachable(
    api_capture: Capture, database: Database, preparer: DeploymentPreparer
) -> None:
    app = worker_application(
        database,
        api_capture,
        AuthorityClock(),
        deployment=deployment_services(database, preparer, HARNESS),
    )

    paths = await openapi_paths(database, app)

    assert all("compile" not in path.lower() for path in paths)
    assert DEPLOY in schema_operations(paths)
    assert ("POST", "/api/v1/namespaces/{}/graphs/{}/preflight") in schema_operations(
        paths
    )
    assert ("POST", "/api/v1/workers") in schema_operations(paths)
    assert "/api/v1/auth/current-session" not in paths
    assert uncovered_operations(paths, SOURCE_ROOT) == []


@pytest.mark.asyncio
async def test_run_list_action_artifact_and_lineage_operations_are_in_parity(
    api_capture: Capture, database: Database, preparer: DeploymentPreparer
) -> None:
    clock = AuthorityClock()
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
        run_list=RunListRoute(database, clock),
        run_inputs=RunInputsRoute(database),
        run_actions=RunActionsRoute(database, clock),
        personal_inbox=PersonalInboxRoutes(database, clock),
        run_artifacts=RunArtifactsRoute(database, clock),
        artifact_detail=ArtifactDetailRoute(database),
        artifact_lineage=ArtifactLineageRoute(database, clock),
        worker_registration=WorkerRegistrationRoute(
            database,
            {"local": CAPABILITIES},
            clock,
            api_capture.diagnostics,
        ),
    )

    paths = await openapi_paths(database, app)

    operations = schema_operations(paths)
    assert ("GET", "/api/v1/namespaces/{}/graphs/{}/rotation") in operations
    assert ("GET", "/api/v1/namespaces/{}/graphs/{}/state") in operations
    assert ("GET", "/api/v1/namespaces/{}/personal-inbox") in operations
    assert ("POST", "/api/v1/namespaces/{}/personal-inbox/{}/ack") in operations
    assert ("GET", "/api/v1/namespaces/{}/runs") in operations
    assert ("GET", "/api/v1/namespaces/{}/runs/{}/inputs") in operations
    assert ("GET", "/api/v1/namespaces/{}/runs/{}/actions") in operations
    assert ("GET", "/api/v1/namespaces/{}/runs/{}/artifacts") in operations
    assert ("GET", "/api/v1/namespaces/{}/artifacts/{}") in operations
    assert ("GET", "/api/v1/namespaces/{}/artifacts/{}/lineage") in operations
    assert uncovered_operations(paths, SOURCE_ROOT) == []


@pytest.mark.parametrize(
    ("cli", "mcp", "expected"),
    [
        (True, True, []),
        (False, True, [f"cli: {DEPLOY[0]} {DEPLOY[1]}"]),
        (True, False, [f"mcp: {DEPLOY[0]} {DEPLOY[1]}"]),
    ],
)
def test_parity_fails_when_a_client_mapping_is_removed(
    tmp_path: Path, cli: bool, mcp: bool, expected: list[str]
) -> None:
    root = synthetic_tree(tmp_path, cli=cli, mcp=mcp)

    uncovered = uncovered_operations(PATHS, root)

    assert uncovered == expected


def test_worker_protocol_exclusion_preserves_worker_read_parity(tmp_path: Path) -> None:
    root = synthetic_tree(tmp_path, cli=True, mcp=True)
    paths: dict[str, object] = {
        **PATHS,
        "/api/v1/workers": {"post": {}, "get": {}},
    }

    uncovered = uncovered_operations(paths, root)

    assert uncovered == ["cli: GET /api/v1/workers", "mcp: GET /api/v1/workers"]


def test_frontend_auth_exclusion_keeps_deferred_post_visible(tmp_path: Path) -> None:
    root = synthetic_tree(tmp_path, cli=True, mcp=True)
    paths: dict[str, object] = {
        **PATHS,
        "/api/v1/auth/login-links": {"post": {}},
        "/api/v1/auth/session/{code}": {"get": {}},
        "/api/v1/auth/current-session": {"get": {}, "post": {}},
        "/api/v1/auth/session": {"delete": {}, "post": {}},
    }

    uncovered = uncovered_operations(paths, root)

    assert uncovered == [
        "cli: GET /api/v1/auth/current-session",
        "cli: POST /api/v1/auth/current-session",
        "cli: POST /api/v1/auth/session",
        "mcp: GET /api/v1/auth/current-session",
        "mcp: POST /api/v1/auth/current-session",
        "mcp: POST /api/v1/auth/session",
    ]


def test_client_operations_resolves_inbox_and_keeps_other_methods_honest() -> None:
    expected_inbox = {
        ("GET", "/api/v1/namespaces/{}/inbox"),
        ("GET", "/api/v1/namespaces/{}/inbox/{}"),
        ("POST", "/api/v1/namespaces/{}/inbox/{}/respond"),
    }
    expected_schedule = {
        ("GET", "/api/v1/namespaces/{}/graphs/{}/triggers"),
        ("PUT", "/api/v1/namespaces/{}/graphs/{}/triggers/cron"),
        ("POST", "/api/v1/namespaces/{}/graphs/{}/triggers/cron/pause"),
        ("POST", "/api/v1/namespaces/{}/graphs/{}/triggers/cron/resume"),
    }

    operations = client_operations(SOURCE_ROOT)

    assert operations["preview_run_cancellation"] == {
        ("GET", "/api/v1/namespaces/{}/runs/{}/cancel-preview")
    }
    assert operations["signal_run"] == {
        ("POST", "/api/v1/namespaces/{}/runs/{}/signal")
    }
    assert operations["resolve_run"] == {
        ("POST", "/api/v1/namespaces/{}/runs/{}/resolve")
    }
    assert operations["cancel_run"] == {
        ("POST", "/api/v1/namespaces/{}/runs/{}/cancel")
    }
    assert operations["inbox"] == expected_inbox
    assert operations["schedule"] == expected_schedule
    assert operations["deploy"] == {DEPLOY}
    assert operations["claim_worker"] == {("POST", "/api/v1/workers/{}/claims")}
    assert operations["issue_console_login_link"] == set()


def _guarded_items_client(*, guarded: bool) -> str:
    guard = (
        """
        if item is None and answer is not None:
            raise ValueError("invalid")
"""
        if guarded
        else ""
    )
    return f"""
class KoraClient:
    async def items(self, ns, item=None, *, answer=None):{guard}
        path = f"/api/v1/namespaces/{{ns}}/items"
        if item is not None:
            path += "/" + item

        def decode(value):
            return value

        return await self._request_json(
            "GET" if answer is None else "POST",
            path if answer is None else path + "/respond",
            decode,
        )
"""


@pytest.mark.parametrize(
    ("cli", "mcp", "expected"),
    [
        (True, True, []),
        (
            False,
            True,
            [
                "cli: GET /api/v1/namespaces/{}/items",
                "cli: GET /api/v1/namespaces/{}/items/{}",
                "cli: POST /api/v1/namespaces/{}/items/{}/respond",
            ],
        ),
        (
            True,
            False,
            [
                "mcp: GET /api/v1/namespaces/{}/items",
                "mcp: GET /api/v1/namespaces/{}/items/{}",
                "mcp: POST /api/v1/namespaces/{}/items/{}/respond",
            ],
        ),
    ],
)
def test_parity_reports_missing_dynamic_route_wiring_per_surface(
    tmp_path: Path, cli: bool, mcp: bool, expected: list[str]
) -> None:
    caller = "async def items(client, ns):\n    return await client.items(ns)\n"
    unrelated = "async def items(tools, ns):\n    return await tools.items(ns)\n"
    paths: dict[str, object] = {
        "/api/v1/namespaces/{ns}/items": {"get": {}},
        "/api/v1/namespaces/{ns}/items/{item}": {"get": {}},
        "/api/v1/namespaces/{ns}/items/{item}/respond": {"post": {}},
    }
    write_module(tmp_path, "kora.client.transport", _guarded_items_client(guarded=True))
    write_module(tmp_path, "kora.__main__", "")
    write_module(tmp_path, "kora.cli.items", caller if cli else unrelated)
    write_module(tmp_path, "kora.mcp.items", caller if mcp else unrelated)

    uncovered = uncovered_operations(paths, tmp_path)

    assert uncovered == expected


def test_dynamic_route_resolution_tracks_guard_honestly(tmp_path: Path) -> None:
    write_module(
        tmp_path, "kora.client.transport", _guarded_items_client(guarded=False)
    )

    operations = client_operations(tmp_path)

    assert operations["items"] == {
        ("GET", "/api/v1/namespaces/{}/items"),
        ("GET", "/api/v1/namespaces/{}/items/{}"),
        ("POST", "/api/v1/namespaces/{}/items/respond"),
        ("POST", "/api/v1/namespaces/{}/items/{}/respond"),
    }


def test_dynamic_route_resolution_correlates_boolean_ternary(tmp_path: Path) -> None:
    source = """
class KoraClient:
    async def item(self, *, write=False):
        path = "/api/v1/items"
        return await self._request_json(
            "POST" if write else "GET",
            path + "/update" if write else path,
        )
"""
    write_module(tmp_path, "kora.client.transport", source)

    operations = client_operations(tmp_path)

    assert operations["item"] == {
        ("GET", "/api/v1/items"),
        ("POST", "/api/v1/items/update"),
    }


def test_dynamic_route_resolution_drops_reassigned_and_non_path_values(
    tmp_path: Path,
) -> None:
    source = """
class KoraClient:
    async def rewritten(self):
        path = "/api/v1/items"
        path = rewrite(path)
        return await self._request_json("GET", path)

    async def relative(self, base):
        return await self._request_json("POST", f"{base}/respond")
"""
    write_module(tmp_path, "kora.client.transport", source)

    operations = client_operations(tmp_path)

    assert operations["rewritten"] == set()
    assert operations["relative"] == set()


def test_dynamic_route_resolution_checks_truth_and_nullness_contradictions(
    tmp_path: Path,
) -> None:
    source = """
class KoraClient:
    async def checked(self, item):
        if item:
            if item is None:
                await self._request_json("POST", "/api/v1/dead-null")
        else:
            if item is not None:
                await self._request_json("POST", "/api/v1/falsy-present")
        if item is None:
            if item:
                await self._request_json("POST", "/api/v1/dead-truthy")
        else:
            if not item:
                await self._request_json("POST", "/api/v1/present-falsy")
"""
    write_module(tmp_path, "kora.client.transport", source)

    operations = client_operations(tmp_path)

    assert operations["checked"] == {
        ("POST", "/api/v1/falsy-present"),
        ("POST", "/api/v1/present-falsy"),
    }


def test_dynamic_route_resolution_prunes_dead_facts(tmp_path: Path) -> None:
    dead_branches = "\n".join(
        f"        if flag_{i}:\n            ignored = {i}" for i in range(20)
    )
    pruned_source = (
        "class KoraClient:\n"
        "    async def pruned(self):\n"
        f"{dead_branches}\n"
        '        return await self._request_json("GET", "/api/v1/items")\n'
    )
    write_module(tmp_path, "kora.client.transport", pruned_source)

    operations = client_operations(tmp_path)

    assert operations["pruned"] == {("GET", "/api/v1/items")}


def test_dynamic_route_resolution_caps_branch_explosion(tmp_path: Path) -> None:
    exploding_branches = "\n".join(
        f'        if flag_{i}:\n            path += "/s{i}"' for i in range(10)
    )
    exploding_source = (
        "class KoraClient:\n"
        "    async def exploding(self):\n"
        '        path = "/api/v1/items"\n'
        f"{exploding_branches}\n"
        '        return await self._request_json("GET", path)\n'
    )
    write_module(tmp_path, "kora.client.transport", exploding_source)

    with pytest.raises(ValueError, match=f"exceeded {MAX_BRANCH_STATES} branch states"):
        client_operations(tmp_path)


def test_dynamic_route_resolution_scans_finally_after_return_and_raise(
    tmp_path: Path,
) -> None:
    source = """
class KoraClient:
    async def returning(self):
        path = "/api/v1/a"
        try:
            return await self._request_json("GET", path)
        finally:
            await self._request_json("POST", path + "/done")

    async def raising(self, flag):
        path = "/api/v1/live"
        try:
            if flag:
                raise RuntimeError("boom")
            return await self._request_json("PUT", path)
        finally:
            await self._request_json("DELETE", "/api/v1/cleanup")
        await self._request_json("GET", "/api/v1/unreachable")

    async def loop_returning(self):
        path = "/api/v1/loop"
        try:
            for _ in (1, 2):
                return await self._request_json("PUT", path)
        finally:
            await self._request_json("DELETE", path + "/cleanup")
"""
    write_module(tmp_path, "kora.client.transport", source)

    operations = client_operations(tmp_path)

    assert operations["returning"] == {
        ("GET", "/api/v1/a"),
        ("POST", "/api/v1/a/done"),
    }
    assert operations["raising"] == {
        ("PUT", "/api/v1/live"),
        ("DELETE", "/api/v1/cleanup"),
    }
    assert operations["loop_returning"] == {
        ("PUT", "/api/v1/loop"),
        ("DELETE", "/api/v1/loop/cleanup"),
    }


def test_request_path_deduplicates_identical_ternary_branches() -> None:
    expr = ast.parse('"/api/v1/items" if cond else "/api/v1/items"', mode="eval").body

    resolved = request_path(expr, {})

    assert resolved == "/api/v1/items"
