import asyncio
import base64
import json
from dataclasses import dataclass
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import event, insert, select, update
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from kora.api.artifact_routes import (
    ArtifactDetailRoute,
    ArtifactLineagePosition,
    ArtifactLineageRoute,
    ArtifactListPosition,
    RunArtifactsRoute,
)
from kora.api.exchange import COMPONENT, CURRENT, Exchange
from kora.cli.artifacts import (
    format_artifact_detail,
    format_artifact_page,
    format_lineage_page,
)
from kora.conformance.capture import Capture
from kora.db.artifact_reads import METADATA_JSON_MAX_BYTES, PREVIEW_MAX_BYTES
from kora.db.connection import Database
from kora.db.tables import artifact_lineage, artifact_version, node_instance, run
from kora.db.types import JsonValue
from kora.models.artifacts import (
    ArtifactDetail,
    ArtifactPage,
    ArtifactSummary,
    LineageEdge,
    LineagePage,
)
from kora.protocols.authentication import (
    NamespaceGrant,
    Principal,
    TeamNamespaceGrant,
)
from tests.api.support import api_capture
from tests.db.seed import DIGEST, START, Seeder
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture"]

OTHER_DIGEST = "1" * 64
CONTRACT_DIGEST = "2" * 64


@dataclass(frozen=True, slots=True)
class SeededRun:
    namespace_id: str
    run_id: str
    node_id: str
    attempt_id: str


class _PrincipalMiddleware:
    def __init__(self, app: ASGIApp, principal: Principal, capture: Capture) -> None:
        self.app = app
        self.principal = principal
        self.diagnostics = capture.diagnostics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        exchange = Exchange(
            request_id="req_test",
            logger=self.diagnostics.logger(COMPONENT),
            principal=self.principal,
        )
        token = CURRENT.set(exchange)
        try:
            await self.app(scope, receive, send)
        finally:
            CURRENT.reset(token)


def _principal(namespace_id: str, *, transcripts: bool) -> Principal:
    return Principal(
        token_id=namespace_id,
        kind="user",
        owner="tester",
        namespaces=(
            NamespaceGrant(namespace_id=namespace_id, transcripts=transcripts),
        ),
        approve=False,
        platform=False,
        runtime=None,
    )


def _team_principal(namespace_id: str, *, viewer: bool, transcripts: bool) -> Principal:
    return Principal(
        token_id=namespace_id,
        kind="user",
        owner="team-tester",
        namespaces=(),
        team_grants=(
            TeamNamespaceGrant(
                namespace_id=namespace_id,
                viewer=viewer,
                transcripts=transcripts,
                operator=False,
                editor=False,
                admin=False,
                approve=False,
            ),
        ),
        approve=False,
        platform=False,
        runtime=None,
    )


def _build_app(
    database: Database,
    principal: Principal,
    capture: Capture,
    clock: AuthorityClock | None = None,
) -> ASGIApp:
    clock = clock or AuthorityClock(START)
    list_route = RunArtifactsRoute(database=database, clock=clock)
    detail_route = ArtifactDetailRoute(database=database, clock=clock)
    lineage_route = ArtifactLineageRoute(database=database, clock=clock)
    app = FastAPI()

    @app.get("/api/v1/namespaces/{ns}/runs/{run}/artifacts")
    async def list_artifacts(ns: str, run: str, request: Request) -> Response:
        return await list_route(ns, run, request)

    @app.get("/api/v1/namespaces/{ns}/artifacts/{art}")
    async def get_artifact(ns: str, art: str, request: Request) -> Response:
        return await detail_route(ns, art, request)

    @app.get("/api/v1/namespaces/{ns}/artifacts/{art}/lineage")
    async def get_lineage(ns: str, art: str, request: Request) -> Response:
        return await lineage_route(ns, art, request)

    return _PrincipalMiddleware(app, principal, capture)


async def _seed_run(database: Database, namespace_name: str) -> SeededRun:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace_id = await seed.namespace(namespace_name)
        graph_id = await seed.graph(namespace_id)
        version_id = await seed.graph_version(graph_id)
        run_id = await seed.run(namespace_id, graph_id, version_id)
        node_id = await seed.node(run_id, "step")
        attempt_id = await seed.attempt(node_id)
        return SeededRun(
            namespace_id=namespace_id,
            run_id=run_id,
            node_id=node_id,
            attempt_id=attempt_id,
        )


async def _insert_artifact(
    database: Database,
    seeded: SeededRun,
    *,
    output_name: str = "report",
    type_name: str = "Report",
    status: str = "published",
    size: int = 128,
    inline: JsonValue = None,
    derived_payload: JsonValue = None,
    validation_result: JsonValue = None,
    digest_selection: JsonValue = None,
) -> str:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        artifact_id = seed.new_id()
        await writer.execute(
            insert(artifact_version).values(
                id=artifact_id,
                run_id=seeded.run_id,
                node_instance_id=seeded.node_id,
                attempt_id=seeded.attempt_id,
                output_name=output_name,
                type_name=type_name,
                contract_digest=CONTRACT_DIGEST,
                validation_result={"valid": True}
                if validation_result is None
                else validation_result,
                digest_selection={"mode": "full"}
                if digest_selection is None
                else digest_selection,
                derived_payload=derived_payload,
                cel_projection=None,
                cel_projection_set=None,
                digest=DIGEST,
                storage_ref="blob://private/storage/path",
                size=size,
                inline=inline,
                payload_digest=OTHER_DIGEST,
                status=status,
                payload_state="present",
                worker_id="worker-1",
                image_digest="sha256:" + DIGEST,
                **seed.stamps(),
            )
        )
        return artifact_id


async def _insert_lineage(
    database: Database,
    artifact_version_id: str,
    input_name: str,
    consumed_artifact_version_id: str,
    relation: str = "direct",
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await writer.execute(
            insert(artifact_lineage).values(
                artifact_version_id=artifact_version_id,
                input_name=input_name,
                consumed_artifact_version_id=consumed_artifact_version_id,
                relation=relation,
                **seed.stamps(),
            )
        )


def _client(app: ASGIApp) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )


@pytest.mark.asyncio
async def test_run_artifacts_route_paginates_and_scopes_cursors(
    database: Database, api_capture: Capture
) -> None:
    primary = await _seed_run(database, "default")
    other = await _seed_run(database, "other")
    first = await _insert_artifact(
        database, primary, output_name="a", inline={"secret": "value"}
    )
    await _insert_artifact(database, primary, output_name="draft", status="pending")
    second = await _insert_artifact(database, primary, output_name="b")
    third = await _insert_artifact(database, primary, output_name="c")
    expected = sorted([first, second, third])
    app = _build_app(
        database, _principal(primary.namespace_id, transcripts=False), api_capture
    )

    async with _client(app) as client:
        page_one_res = await client.get(
            f"/api/v1/namespaces/default/runs/run_{primary.run_id}/artifacts?limit=2"
        )
        assert page_one_res.status_code == 200
        page_one = ArtifactPage.model_validate_json(page_one_res.content)
        assert page_one.next_cursor is not None
        page_two_res = await client.get(
            f"/api/v1/namespaces/default/runs/run_{primary.run_id}/artifacts"
            f"?limit=2&cursor={page_one.next_cursor}"
        )
        assert page_one.next_cursor.endswith("Q")
        noncanonical_cursor = page_one.next_cursor[:-1] + "R"
        noncanonical_res = await client.get(
            f"/api/v1/namespaces/default/runs/run_{primary.run_id}/artifacts"
            f"?limit=2&cursor={noncanonical_cursor}"
        )
        retry_res = await client.get(page_two_res.request.url)
        wrong_limit_res = await client.get(
            f"/api/v1/namespaces/default/runs/run_{primary.run_id}/artifacts"
            f"?limit=3&cursor={page_one.next_cursor}"
        )
        cross_run_cursor = ArtifactListPosition(
            namespace=primary.namespace_id,
            run=other.run_id,
            limit=2,
            after=expected[0],
        ).encode()
        cross_run_res = await client.get(
            f"/api/v1/namespaces/default/runs/run_{primary.run_id}/artifacts"
            f"?limit=2&cursor={cross_run_cursor}"
        )
        cross_ns_cursor = ArtifactListPosition(
            namespace=other.namespace_id,
            run=primary.run_id,
            limit=2,
            after=expected[0],
        ).encode()
        cross_ns_res = await client.get(
            f"/api/v1/namespaces/default/runs/run_{primary.run_id}/artifacts"
            f"?limit=2&cursor={cross_ns_cursor}"
        )
        padded_cursor = page_one.next_cursor + "="
        padded_res = await client.get(
            f"/api/v1/namespaces/default/runs/run_{primary.run_id}/artifacts"
            f"?limit=2&cursor={padded_cursor}"
        )
        bad_id_res = await client.get(
            "/api/v1/namespaces/default/runs/not_a_run/artifacts"
        )
        duplicate_res = await client.get(
            f"/api/v1/namespaces/default/runs/run_{primary.run_id}/artifacts"
            "?limit=1&limit=2"
        )
        foreign_res = await client.get(
            f"/api/v1/namespaces/default/runs/run_{other.run_id}/artifacts"
        )
        forbidden_res = await client.get(
            f"/api/v1/namespaces/other/runs/run_{other.run_id}/artifacts"
        )

    assert page_one_res.headers["cache-control"] == "no-store"
    assert "storage_ref" not in page_one_res.text
    assert "inline" not in page_one_res.text
    assert [item.id for item in page_one.items] == [
        f"art_{expected[0]}",
        f"art_{expected[1]}",
    ]
    assert page_one.items[0].run_id == f"run_{primary.run_id}"
    assert page_one.items[0].node_instance_id == f"node_{primary.node_id}"
    assert page_one.items[0].node_path == "step"
    assert page_one.items[0].attempt_id == f"att_{primary.attempt_id}"
    assert page_two_res.status_code == 200
    assert page_two_res.headers["cache-control"] == "no-store"
    page_two = ArtifactPage.model_validate_json(page_two_res.content)
    assert [item.id for item in page_two.items] == [f"art_{expected[2]}"]
    assert page_two.next_cursor is None
    assert base64.urlsafe_b64decode(noncanonical_cursor + "==") == (
        base64.urlsafe_b64decode(page_one.next_cursor + "==")
    )
    assert noncanonical_res.status_code == 422
    assert retry_res.status_code == 200
    assert ArtifactPage.model_validate_json(retry_res.content) == page_two
    assert wrong_limit_res.status_code == 422
    assert cross_run_res.status_code == 422
    assert cross_ns_res.status_code == 422
    assert padded_res.status_code == 422
    assert bad_id_res.status_code == 422
    assert duplicate_res.status_code == 422
    assert foreign_res.status_code == 404
    assert forbidden_res.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "expected"),
    [("parent@2.check", "parent@2.check"), ("private/path", None), ("x" * 1025, None)],
)
async def test_artifacts_only_expose_safe_producer_paths(
    database: Database, api_capture: Capture, path: str, expected: str | None
) -> None:
    seeded = await _seed_run(database, "default")
    artifact = await _insert_artifact(database, seeded)
    async with database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == seeded.node_id)
            .values(node_path=path)
        )
    app = _build_app(
        database, _principal(seeded.namespace_id, transcripts=False), api_capture
    )
    base = "/api/v1/namespaces/default"

    async with _client(app) as client:
        page = await client.get(f"{base}/runs/run_{seeded.run_id}/artifacts")
        detail = await client.get(f"{base}/artifacts/art_{artifact}")

    assert page.status_code == detail.status_code == 200
    assert (
        page.json()["items"][0]["node_path"] == detail.json()["node_path"] == expected
    )
    if expected is None:
        assert path not in page.text + detail.text + str(api_capture.finish())


@pytest.mark.asyncio
async def test_artifact_detail_route_enforces_transcripts_and_bounds(
    database: Database, api_capture: Capture
) -> None:
    primary = await _seed_run(database, "default")
    other = await _seed_run(database, "other")
    art_id = await _insert_artifact(database, primary, inline={"answer": "hello"})
    large_id = await _insert_artifact(
        database, primary, inline={"blob": "x" * (PREVIEW_MAX_BYTES + 10)}
    )
    oversized_meta_id = await _insert_artifact(
        database,
        primary,
        validation_result={"errors": ["z" * (METADATA_JSON_MAX_BYTES + 50)]},
    )
    unpublished_id = await _insert_artifact(database, primary, status="pending")
    foreign_id = await _insert_artifact(database, other, inline={"secret": True})
    reader_app = _build_app(
        database, _principal(primary.namespace_id, transcripts=False), api_capture
    )
    transcript_app = _build_app(
        database, _principal(primary.namespace_id, transcripts=True), api_capture
    )

    async with (
        _client(reader_app) as reader_client,
        _client(transcript_app) as transcript_client,
    ):
        redacted_res = await reader_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{art_id}"
        )
        full_res = await transcript_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{art_id}"
        )
        truncated_res = await transcript_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{large_id}"
        )
        meta_limit_res = await transcript_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{oversized_meta_id}"
        )
        unpublished_res = await transcript_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{unpublished_id}"
        )
        foreign_res = await transcript_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{foreign_id}"
        )
        forbidden_res = await reader_client.get(
            f"/api/v1/namespaces/other/artifacts/art_{foreign_id}"
        )
        query_res = await transcript_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{art_id}?extra=1"
        )

    assert redacted_res.status_code == 200
    assert redacted_res.headers["cache-control"] == "no-store"
    redacted = ArtifactDetail.model_validate_json(redacted_res.content)
    assert redacted.preview_redacted is True
    assert redacted.preview is None
    assert redacted.preview_source is None
    assert redacted.preview_truncated is False
    assert "hello" not in redacted_res.text
    assert full_res.status_code == 200
    assert full_res.headers["cache-control"] == "no-store"
    full = ArtifactDetail.model_validate_json(full_res.content)
    assert full.node_path == redacted.node_path == "step"
    assert full.preview_source == "inline"
    assert full.preview == {"answer": "hello"}
    assert full.preview_truncated is False
    assert full.preview_redacted is False
    assert truncated_res.status_code == 200
    truncated = ArtifactDetail.model_validate_json(truncated_res.content)
    assert truncated.preview_source == "inline"
    assert truncated.preview is None
    assert truncated.preview_truncated is True
    assert meta_limit_res.status_code == 409
    meta_error = json.loads(meta_limit_res.content)["error"]
    assert meta_error["details"]["reason"] == "read_projection_too_large"
    assert meta_error["details"]["run_id"] == f"run_{primary.run_id}"
    assert unpublished_res.status_code == 404
    assert foreign_res.status_code == 404
    assert forbidden_res.status_code == 403
    assert query_res.status_code == 422


@pytest.mark.asyncio
async def test_artifact_lineage_route_traverses_and_validates(
    database: Database, api_capture: Capture
) -> None:
    primary = await _seed_run(database, "default")
    other = await _seed_run(database, "other")
    up_one = await _insert_artifact(database, primary, output_name="up1")
    up_two = await _insert_artifact(database, primary, output_name="up2")
    up_foreign = await _insert_artifact(database, other, output_name="up_foreign")
    up_draft = await _insert_artifact(
        database, primary, output_name="up_draft", status="pending"
    )
    anchor = await _insert_artifact(database, primary, output_name="anchor")
    down_one = await _insert_artifact(database, primary, output_name="down1")
    down_two = await _insert_artifact(database, primary, output_name="down2")
    await _insert_lineage(database, anchor, "in_a", up_one)
    await _insert_lineage(database, anchor, "in_b", up_two)
    await _insert_lineage(database, anchor, "in_foreign", up_foreign)
    await _insert_lineage(database, anchor, "in_draft", up_draft)
    await _insert_lineage(database, down_one, "src", anchor)
    await _insert_lineage(database, down_two, "src", anchor)
    expected_down = sorted([down_one, down_two])
    app = _build_app(
        database, _principal(primary.namespace_id, transcripts=False), api_capture
    )

    async with _client(app) as client:
        up_page_one_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{anchor}/lineage"
            "?direction=upstream&limit=1"
        )
        assert up_page_one_res.status_code == 200
        up_page_one = LineagePage.model_validate_json(up_page_one_res.content)
        up_page_two_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{anchor}/lineage"
            f"?direction=upstream&limit=1&cursor={up_page_one.next_cursor}"
        )
        wrong_direction_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{anchor}/lineage"
            f"?direction=downstream&limit=1&cursor={up_page_one.next_cursor}"
        )
        down_page_one_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{anchor}/lineage"
            "?direction=downstream&limit=1"
        )
        assert down_page_one_res.status_code == 200
        down_page_one = LineagePage.model_validate_json(down_page_one_res.content)
        down_page_two_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{anchor}/lineage"
            f"?direction=downstream&limit=1&cursor={down_page_one.next_cursor}"
        )
        invalid_direction_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{anchor}/lineage"
            "?direction=sideways"
        )
        missing_direction_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{anchor}/lineage"
        )
        bad_cursor = (
            base64.urlsafe_b64encode(b'{"bad":true}').rstrip(b"=").decode("ascii")
        )
        bad_cursor_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{anchor}/lineage"
            f"?direction=upstream&cursor={bad_cursor}"
        )
        nul_payload = json.dumps(
            {
                "version": 1,
                "operation": "artifact_lineage",
                "order": "input_peer_asc",
                "namespace": primary.namespace_id,
                "artifact": anchor,
                "direction": "upstream",
                "limit": 1,
                "after_input_name": "in\x00a",
                "after_peer_id": up_one,
            },
            separators=(",", ":"),
        ).encode()
        nul_cursor = base64.urlsafe_b64encode(nul_payload).rstrip(b"=").decode("ascii")
        nul_cursor_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{anchor}/lineage"
            f"?direction=upstream&limit=1&cursor={nul_cursor}"
        )
        foreign_anchor_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{up_foreign}/lineage"
            "?direction=downstream"
        )
        cross_art_cursor = ArtifactLineagePosition(
            namespace=primary.namespace_id,
            artifact=up_one,
            direction="upstream",
            limit=1,
            after_input_name="in_a",
            after_peer_id=up_one,
        ).encode()
        cross_art_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{anchor}/lineage"
            f"?direction=upstream&limit=1&cursor={cross_art_cursor}"
        )
        cross_ns_cursor = ArtifactLineagePosition(
            namespace=other.namespace_id,
            artifact=anchor,
            direction="upstream",
            limit=1,
            after_input_name="in_a",
            after_peer_id=up_one,
        ).encode()
        cross_ns_res = await client.get(
            f"/api/v1/namespaces/default/artifacts/art_{anchor}/lineage"
            f"?direction=upstream&limit=1&cursor={cross_ns_cursor}"
        )

    assert up_page_one_res.headers["cache-control"] == "no-store"
    assert [edge.input_name for edge in up_page_one.items] == ["in_a"]
    assert up_page_one.items[0].artifact.id == f"art_{up_one}"
    assert up_page_one.items[0].artifact.node_path == "step"
    assert up_page_two_res.status_code == 200
    up_page_two = LineagePage.model_validate_json(up_page_two_res.content)
    assert [edge.input_name for edge in up_page_two.items] == ["in_b"]
    assert up_page_two.next_cursor is None
    assert [edge.artifact_version_id for edge in down_page_one.items] == [
        f"art_{expected_down[0]}"
    ]
    assert down_page_two_res.status_code == 200
    down_page_two = LineagePage.model_validate_json(down_page_two_res.content)
    assert [edge.artifact_version_id for edge in down_page_two.items] == [
        f"art_{expected_down[1]}"
    ]
    assert down_page_two.next_cursor is None
    assert wrong_direction_res.status_code == 422
    assert invalid_direction_res.status_code == 422
    assert missing_direction_res.status_code == 422
    assert bad_cursor_res.status_code == 422
    assert nul_cursor_res.status_code == 422
    assert foreign_anchor_res.status_code == 404
    assert cross_art_res.status_code == 422
    assert cross_ns_res.status_code == 422


@pytest.mark.asyncio
async def test_team_grants_matrix_and_deferred_scope_event(
    database: Database, api_capture: Capture
) -> None:
    primary = await _seed_run(database, "default")
    other = await _seed_run(database, "other")
    art_id = await _insert_artifact(database, primary, inline={"secret": "team-value"})
    foreign_id = await _insert_artifact(database, other, inline={"secret": "other"})
    no_viewer_app = _build_app(
        database,
        _team_principal(primary.namespace_id, viewer=False, transcripts=False),
        api_capture,
    )
    viewer_app = _build_app(
        database,
        _team_principal(primary.namespace_id, viewer=True, transcripts=False),
        api_capture,
    )
    transcript_app = _build_app(
        database,
        _team_principal(primary.namespace_id, viewer=True, transcripts=True),
        api_capture,
    )

    async with (
        _client(no_viewer_app) as no_viewer_client,
        _client(viewer_app) as viewer_client,
        _client(transcript_app) as transcript_client,
    ):
        denied_list = await no_viewer_client.get(
            f"/api/v1/namespaces/default/runs/run_{primary.run_id}/artifacts"
        )
        denied_detail = await no_viewer_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{art_id}"
        )
        denied_lineage = await no_viewer_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{art_id}/lineage"
            "?direction=upstream"
        )
        viewer_list = await viewer_client.get(
            f"/api/v1/namespaces/default/runs/run_{primary.run_id}/artifacts"
        )
        viewer_detail = await viewer_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{art_id}"
        )
        viewer_lineage = await viewer_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{art_id}/lineage"
            "?direction=upstream"
        )
        full_detail = await transcript_client.get(
            f"/api/v1/namespaces/default/artifacts/art_{art_id}"
        )

    detail_scoped = asyncio.Event()
    lineage_scoped = asyncio.Event()
    loop = asyncio.get_running_loop()
    body = loop.create_future()
    body.set_result(True)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": f"/api/v1/namespaces/default/artifacts/art_{foreign_id}",
            "query_string": b"direction=upstream",
            "headers": [],
        }
    )
    exchange = Exchange(
        request_id="req_scope",
        logger=api_capture.diagnostics.logger(COMPONENT),
        principal=_team_principal(primary.namespace_id, viewer=True, transcripts=True),
    )
    token = CURRENT.set(exchange)
    try:
        detail_missing, _ = await ArtifactDetailRoute(database=database).detail(
            "default",
            f"art_{foreign_id}",
            request,
            loop.time() + 5,
            detail_scoped,
            body,
        )
        lineage_missing, _ = await ArtifactLineageRoute(
            database=database, clock=AuthorityClock(START)
        ).lineage(
            "default",
            f"art_{foreign_id}",
            request,
            loop.time() + 5,
            lineage_scoped,
            body,
        )
    finally:
        CURRENT.reset(token)

    assert denied_list.status_code == 403
    assert denied_detail.status_code == 403
    assert denied_lineage.status_code == 403
    assert viewer_list.status_code == 200
    assert viewer_detail.status_code == 200
    assert viewer_lineage.status_code == 200
    redacted = ArtifactDetail.model_validate_json(viewer_detail.content)
    assert redacted.preview_redacted is True
    assert redacted.preview is None
    assert "team-value" not in viewer_detail.text
    assert full_detail.status_code == 200
    revealed = ArtifactDetail.model_validate_json(full_detail.content)
    assert revealed.preview_redacted is False
    assert revealed.preview == {"secret": "team-value"}
    assert detail_missing.status_code == 404
    assert lineage_missing.status_code == 404
    assert detail_scoped.is_set() is False
    assert lineage_scoped.is_set() is False


def test_artifact_models_and_cli_formatters() -> None:
    ulid = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    peer_ulid = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
    summary = ArtifactSummary(
        id=f"art_{ulid}",
        run_id=f"run_{ulid}",
        node_instance_id=f"node_{ulid}",
        attempt_id=f"att_{ulid}",
        output_name="out",
        type_name="Report",
        contract_digest=CONTRACT_DIGEST,
        digest=DIGEST,
        payload_digest=OTHER_DIGEST,
        size=12,
        status="published",
        payload_state="present",
        worker_id=None,
        image_digest=None,
        created_at=START,
        updated_at=START,
    )
    peer = summary.model_copy(update={"id": f"art_{peer_ulid}", "output_name": "src"})
    detail = ArtifactDetail(
        **summary.model_dump(),
        validation_result={"valid": True},
        digest_selection={"mode": "full"},
        preview_source="inline",
        preview={"ok": True},
        preview_truncated=False,
        preview_redacted=False,
    )
    redacted = ArtifactDetail(
        **summary.model_dump(),
        validation_result={"valid": True},
        digest_selection={"mode": "full"},
        preview_source=None,
        preview=None,
        preview_truncated=False,
        preview_redacted=True,
    )
    page = ArtifactPage(items=(summary,), next_cursor="abc", observed_at=START)
    lineage_page = LineagePage(
        artifact_id=f"art_{ulid}",
        direction="upstream",
        items=(
            LineageEdge(
                artifact_version_id=f"art_{ulid}",
                input_name="input",
                consumed_artifact_version_id=f"art_{peer_ulid}",
                relation="direct",
                artifact=peer,
                created_at=START,
            ),
        ),
        next_cursor=None,
        observed_at=START,
    )

    page_text = format_artifact_page(page)
    detail_text = format_artifact_detail(detail)
    redacted_text = format_artifact_detail(redacted)
    lineage_text = format_lineage_page(lineage_page)
    with pytest.raises(ValidationError):
        ArtifactSummary.model_validate({**summary.model_dump(), "extra": 1})
    with pytest.raises(ValidationError):
        ArtifactDetail(
            **summary.model_dump(),
            validation_result={"valid": True},
            digest_selection={"mode": "full"},
            preview_source="inline",
            preview={"leak": True},
            preview_truncated=False,
            preview_redacted=True,
        )
    with pytest.raises(ValidationError):
        LineagePage(
            artifact_id=f"art_{ulid}",
            direction="downstream",
            items=lineage_page.items,
            next_cursor=None,
            observed_at=START,
        )

    assert f"art_{ulid}" in page_text
    assert "Next cursor abc" in page_text
    assert "Preview (inline)" in detail_text
    assert "redacted (transcripts access required)" in redacted_text
    assert f"art_{ulid} <- art_{peer_ulid} [input] (direct)" in lineage_text


@pytest.mark.asyncio
async def test_retention_follows_each_producer_even_with_identical_content(
    database: Database, api_capture: Capture
) -> None:
    old = await _seed_run(database, "default")
    async with database.transaction() as writer:
        seed = Seeder(writer)
        graph, version = (
            await writer.execute(select(run.c.graph_id, run.c.graph_version_id))
        ).one()
        fresh_id = await seed.run(old.namespace_id, graph, version)
        node = await seed.node(fresh_id, "fresh")
        fresh = SeededRun(old.namespace_id, fresh_id, node, await seed.attempt(node))
        await writer.execute(
            update(run).values(
                retention_version=1,
                retention={"transcripts": "forever", "artifact_payloads": "0d"},
            )
        )
        await writer.execute(
            update(run)
            .where(run.c.id == old.run_id)
            .values(status="failed", finished_at=START)
        )
    value: JsonValue = {"answer": "same-data"}
    source = await _insert_artifact(database, old, derived_payload=value)
    reference = await _insert_artifact(
        database, old, type_name="VcsRef", inline={"revision": "abc"}
    )
    current = await _insert_artifact(database, fresh, derived_payload=value)
    await _insert_lineage(database, current, "input", source)
    app = _build_app(
        database, _principal(old.namespace_id, transcripts=True), api_capture
    )
    base = "/api/v1/namespaces/default/artifacts/art_"

    async with _client(app) as client:
        expired = await client.get(base + source)
        preserved = await client.get(base + reference)
        live = await client.get(base + current)
        upstream = await client.get(base + current + "/lineage?direction=upstream")
        downstream = await client.get(base + source + "/lineage?direction=downstream")

    assert expired.json()["payload_state"] == "expired"
    assert expired.json()["preview"] is expired.json()["preview_source"] is None
    assert preserved.json()["payload_state"] == "present"
    assert preserved.json()["preview"] == {"revision": "abc"}
    assert live.json()["preview_source"] == "derived_payload"
    assert live.json()["preview"] == value
    assert upstream.json()["items"][0]["artifact"]["payload_state"] == "expired"
    assert downstream.json()["items"][0]["artifact"]["payload_state"] == "present"


@pytest.mark.asyncio
async def test_expiry_during_preview_read_discards_the_value_and_skips_later_fetches(
    database: Database, api_capture: Capture
) -> None:
    owner = await _seed_run(database, "default")
    clock = AuthorityClock(START)
    cutoff = START + timedelta(days=1)
    async with database.transaction() as writer:
        await writer.execute(
            update(run).values(
                status="cancelled",
                finished_at=START,
                retention_version=1,
                retention={"transcripts": "2d", "artifact_payloads": "1d"},
            )
        )
    identity = await _insert_artifact(database, owner, inline={"answer": "private"})
    app = _build_app(
        database, _principal(owner.namespace_id, transcripts=True), api_capture, clock
    )
    path = f"/api/v1/namespaces/default/artifacts/art_{identity}"
    reads: list[str] = []

    def finish_read(
        conn: object, cursor: object, statement: str, *args: object
    ) -> None:
        if "WITH artifact_preview_sizes AS MATERIALIZED" in statement:
            reads.append(statement)
            clock.moment = cutoff

    engine = database.reader_engine.sync_engine
    event.listen(engine, "after_cursor_execute", finish_read)
    try:
        async with _client(app) as client:
            crossing = await client.get(path)
            late = await client.get(path)
    finally:
        event.remove(engine, "after_cursor_execute", finish_read)

    assert len(reads) == 1
    assert crossing.status_code == late.status_code == 200
    assert crossing.json() == late.json()
    assert late.json()["payload_state"] == "expired"
    assert late.json()["preview"] is late.json()["preview_source"] is None
    assert late.json()["preview_redacted"] is late.json()["preview_truncated"] is False
