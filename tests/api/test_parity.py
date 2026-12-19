from pathlib import Path

import pytest
from fastapi import FastAPI

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.ir.json import parse_json_object
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.support import api_capture, deployment_services
from tests.api.worker_support import worker_application
from tests.plugins.authentication.support import AuthorityClock
from tests.support.ast_modules import write_module
from tests.support.parity import (
    client_operations,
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
    framework = app.application
    assert isinstance(framework, FastAPI)

    schema = parse_json_object(framework.openapi())

    paths = schema["paths"]
    assert isinstance(paths, dict)
    assert all("compile" not in path.lower() for path in paths)
    assert DEPLOY in schema_operations(paths)
    assert ("POST", "/api/v1/workers") in schema_operations(paths)
    assert "/api/v1/auth/current-session" not in paths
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
        "cli: POST /api/v1/auth/current-session",
        "cli: POST /api/v1/auth/session",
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
        ("PUT", "/api/v1/namespaces/{}/graphs/{}/triggers/weekly"),
        ("POST", "/api/v1/namespaces/{}/graphs/{}/triggers/weekly/pause"),
        ("POST", "/api/v1/namespaces/{}/graphs/{}/triggers/weekly/resume"),
    }

    operations = client_operations(SOURCE_ROOT)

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
