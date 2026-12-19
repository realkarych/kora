import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import cast

import pytest
import typer
from mcp import types
from mcp.server import ServerRequestContext
from sqlalchemy import insert
from starlette.types import Receive, Scope, Send

from kora.api.application import create_application
from kora.api.artifact_routes import (
    ArtifactDetailRoute,
    ArtifactLineageRoute,
    RunArtifactsRoute,
)
from kora.api.exchange import ApiExchange
from kora.cli.artifacts import (
    artifact_detail_cli,
    artifact_lineage_cli,
    run_artifacts_cli,
)
from kora.client import ClientError, KoraClient
from kora.client.errors import Failure
from kora.client.transport import (
    ListedArtifactLineage,
    ListedArtifacts,
    SavedArtifactDetail,
)
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import artifact_lineage, artifact_version
from kora.db.types import JsonValue
from kora.ir.json import JsonObject
from kora.mcp.operating import OperatingTools
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from tests.api.run_read_support import VIEWER_CREDENTIAL, token
from tests.api.support import RequestIds, api_capture
from tests.db.seed import DIGEST, START, Seeder
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture"]

DIGEST_B = "3" * 64
CONTRACT = "4" * 64


@dataclass(frozen=True, slots=True)
class SeededArtifacts:
    namespace_id: str
    run_id: str
    upstream_id: str
    downstream_id: str


async def _seed(database: Database) -> SeededArtifacts:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace("default")
        graph = await seed.graph(ns)
        gv = await seed.graph_version(graph)
        run_id = await seed.run(ns, graph, gv)
        node_a = await seed.node(run_id, "draft")
        node_b = await seed.node(run_id, "report")
        att_a = await seed.attempt(node_a)
        att_b = await seed.attempt(node_b)
        up_id = seed.new_id()
        down_id = seed.new_id()
        stamps = seed.stamps()
        rows: list[dict[str, JsonValue | int | str | datetime | None]] = [
            {
                "id": up_id,
                "run_id": run_id,
                "node_instance_id": node_a,
                "attempt_id": att_a,
                "output_name": "summary",
                "type_name": "StructuredOutput",
                "contract_digest": CONTRACT,
                "validation_result": {"outcome": "valid"},
                "digest_selection": {"fields": [""]},
                "derived_payload": None,
                "cel_projection": None,
                "cel_projection_set": None,
                "digest": DIGEST,
                "storage_ref": "blob://summary",
                "size": 12,
                "inline": {"topic": "billing"},
                "payload_digest": DIGEST_B,
                "status": "published",
                "payload_state": "present",
                "worker_id": "worker-1",
                "image_digest": None,
                **stamps,
            },
            {
                "id": down_id,
                "run_id": run_id,
                "node_instance_id": node_b,
                "attempt_id": att_b,
                "output_name": "report",
                "type_name": "StructuredOutput",
                "contract_digest": CONTRACT,
                "validation_result": {"outcome": "valid"},
                "digest_selection": {"fields": [""]},
                "derived_payload": None,
                "cel_projection": None,
                "cel_projection_set": None,
                "digest": DIGEST,
                "storage_ref": "blob://report",
                "size": 24,
                "inline": {"topics": ["billing"]},
                "payload_digest": DIGEST_B,
                "status": "published",
                "payload_state": "present",
                "worker_id": "worker-1",
                "image_digest": None,
                **stamps,
            },
        ]
        await writer.execute(insert(artifact_version).values(rows))
        await writer.execute(
            insert(artifact_lineage).values(
                artifact_version_id=down_id,
                input_name="rank",
                consumed_artifact_version_id=up_id,
                relation="consumed",
                **stamps,
            )
        )
    return SeededArtifacts(ns, run_id, up_id, down_id)


def _app(database: Database, capture: Capture) -> ApiExchange:
    clock = AuthorityClock(START)
    return create_application(
        StaticTokenAuthenticator({}, database),
        capture.diagnostics,
        clock,
        RequestIds(),
        run_artifacts=RunArtifactsRoute(database, clock),
        artifact_detail=ArtifactDetailRoute(database),
        artifact_lineage=ArtifactLineageRoute(database, clock),
    )


def _context() -> ServerRequestContext[object]:
    return cast("ServerRequestContext[object]", object())


@pytest.mark.asyncio
async def test_client_and_mcp_parity_for_artifacts_and_lineage(
    database: Database, api_capture: Capture
) -> None:
    seeded = await _seed(database)
    await token(database, seeded.namespace_id, transcripts=True)
    app = _app(database, api_capture)
    tools_names = ("kora_artifacts", "kora_artifact", "kora_lineage")

    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as client:
        tools = OperatingTools(client, api_capture.diagnostics)
        listed_tools = await tools.list_tools(_context(), None)
        page_client = await client.list_run_artifacts(
            "default", f"run_{seeded.run_id}", limit="1"
        )
        page_next = await client.list_run_artifacts(
            "default",
            f"run_{seeded.run_id}",
            limit="1",
            cursor=page_client.response.next_cursor,
        )
        detail_client = await client.get_artifact(
            "default", f"art_{seeded.downstream_id}"
        )
        upstream_client = await client.get_artifact_lineage(
            "default", f"art_{seeded.downstream_id}", direction="upstream"
        )
        downstream_client = await client.get_artifact_lineage(
            "default", f"art_{seeded.upstream_id}", direction="downstream"
        )
        mcp_artifacts = await tools.call_tool(
            _context(),
            types.CallToolRequestParams(
                name="kora_artifacts",
                arguments={
                    "namespace": "default",
                    "run_id": f"run_{seeded.run_id}",
                    "limit": 1,
                },
            ),
        )
        mcp_artifact = await tools.call_tool(
            _context(),
            types.CallToolRequestParams(
                name="kora_artifact",
                arguments={
                    "namespace": "default",
                    "artifact_id": f"art_{seeded.downstream_id}",
                },
            ),
        )
        mcp_lineage = await tools.call_tool(
            _context(),
            types.CallToolRequestParams(
                name="kora_lineage",
                arguments={
                    "namespace": "default",
                    "artifact_id": f"art_{seeded.downstream_id}",
                    "direction": "upstream",
                },
            ),
        )
        bad_lineage = await tools.call_tool(
            _context(),
            types.CallToolRequestParams(
                name="kora_lineage",
                arguments={
                    "namespace": "default",
                    "artifact_id": f"art_{seeded.downstream_id}",
                    "direction": "sideways",
                },
            ),
        )

    assert all(
        name in [tool.name for tool in listed_tools.tools] for name in tools_names
    )
    assert isinstance(page_client, ListedArtifacts)
    assert isinstance(detail_client, SavedArtifactDetail)
    assert isinstance(upstream_client, ListedArtifactLineage)
    assert len(page_client.response.items) == 1
    assert page_client.response.next_cursor is not None
    assert len(page_next.response.items) == 1
    assert page_next.response.next_cursor is None
    assert detail_client.response.preview == {"topics": ["billing"]}
    assert detail_client.response.preview_redacted is False
    assert [
        edge.consumed_artifact_version_id for edge in upstream_client.response.items
    ] == [f"art_{seeded.upstream_id}"]
    assert [edge.artifact_version_id for edge in downstream_client.response.items] == [
        f"art_{seeded.downstream_id}"
    ]
    assert mcp_artifacts.is_error is False
    assert mcp_artifact.is_error is False
    assert mcp_lineage.is_error is False
    assert mcp_artifacts.structured_content == page_client.document
    assert mcp_artifact.structured_content == detail_client.document
    assert mcp_lineage.structured_content == upstream_client.document
    assert bad_lineage.is_error is True


@pytest.mark.asyncio
async def test_client_rejects_invalid_target_and_redacts_without_transcripts(
    database: Database, api_capture: Capture
) -> None:
    seeded = await _seed(database)
    await token(database, seeded.namespace_id, transcripts=False)
    app = _app(database, api_capture)

    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as client:
        detail = await client.get_artifact("default", f"art_{seeded.upstream_id}")
        with pytest.raises(ClientError) as invalid_target:
            await client.get_artifact("default", "../escape")

    assert detail.response.preview_redacted is True
    assert detail.response.preview is None
    assert invalid_target.value.reason is Failure.DESTINATION_POLICY


@pytest.mark.asyncio
async def test_client_rejects_substituted_run_id_in_artifact_page(
    database: Database, api_capture: Capture
) -> None:
    seeded = await _seed(database)
    await token(database, seeded.namespace_id, transcripts=True)
    app = _app(database, api_capture)
    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as source:
        original = await source.list_run_artifacts("default", f"run_{seeded.run_id}")
    payload = json.dumps(original.document).encode("utf-8")
    other_run_id = "run_01ARZ3NDEKTSV4RRFFQ69G5FAV"

    async def substituted_app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    typed_app: Callable[[Scope, Receive, Send], Awaitable[None]] = substituted_app
    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=typed_app
    ) as client:
        with pytest.raises(ClientError) as refused:
            await client.list_run_artifacts("default", other_run_id)

    assert refused.value.reason is Failure.SCHEMA
    assert refused.value.code == "CLT003"


def test_cli_artifact_wrappers_render_json_output(
    api_capture: Capture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    environment = {
        "KORA_URL": "http://127.0.0.1:1",
        "KORA_TOKEN": VIEWER_CREDENTIAL,
        "KORA_NAMESPACE": "default",
    }

    with pytest.raises(typer.Exit) as list_exit:
        run_artifacts_cli(
            environment, api_capture.diagnostics, "../bad", None, None, None, True
        )
    with pytest.raises(typer.Exit) as detail_exit:
        artifact_detail_cli(environment, api_capture.diagnostics, "../bad", None, True)
    with pytest.raises(typer.Exit) as lineage_exit:
        artifact_lineage_cli(
            environment,
            api_capture.diagnostics,
            "../bad",
            "upstream",
            None,
            None,
            None,
            True,
        )

    captured = capsys.readouterr()
    lines = [
        cast("JsonObject", json.loads(line))
        for line in captured.out.splitlines()
        if line.strip()
    ]
    assert (
        list_exit.value.exit_code,
        detail_exit.value.exit_code,
        lineage_exit.value.exit_code,
    ) == (1, 1, 1)
    assert len(lines) == 3
    assert all(cast("JsonObject", line["error"])["code"] == "CLT001" for line in lines)
