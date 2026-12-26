import json
import socket
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from sqlalchemy import update

from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.routes import RouteName
from kora.client import ApiError, KoraClient
from kora.client.team_http_worker import TeamHttpWorkerClient
from kora.db.tables import run
from kora.db.team_authentication import TeamDirectory
from kora.ir.json import JsonObject, parse_json_object
from kora.models.attempt_trace import TraceView
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_authentication import team_routes
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import preparer
from tests.api.run_read_support import SOURCE_ROOT, authorization
from tests.api.support import api_capture, storage_dir
from tests.cli.process import kora
from tests.client.support import write_tls_material
from tests.engine.graph_output_cases import child
from tests.mcp.session import StdioSession, start
from tests.mcp.test_trace_mcp import call
from tests.plugins.authentication.test_oidc import client, signer
from tests.support.parity import uncovered_operations
from tests.team_authorization.conftest import (
    compiled_feedback_graph,
    directory,
    team_harness,
)
from tests.team_authorization.test_team_clients import pair, serve
from tests.team_authorization.test_team_http_worker import (
    open_http_worker,
    report_http_turn,
)
from tests.team_authorization.test_team_worker import ANSWER, TeamCase, case

__all__ = [
    "api_capture",
    "case",
    "client",
    "compiled_feedback_graph",
    "directory",
    "preparer",
    "signer",
    "storage_dir",
    "team_harness",
]


@dataclass
class Readers:
    run_id: str
    attempt_id: str
    http: httpx.AsyncClient
    sdk: KoraClient
    mcp: StdioSession
    env: dict[str, str] = field(repr=False)

    async def read(
        self,
        view: TraceView,
        *,
        cursor: str | None = None,
        tool_cursor: str | None = None,
        status: int = 200,
        limit: int | None = None,
    ) -> tuple[JsonObject, JsonObject]:
        path = RouteName.ATTEMPT_TRACE.format(
            ns="default", run=self.run_id, attempt=self.attempt_id
        )
        params = {"view": view, "max_bytes": "1024"}
        args = [
            "trace",
            self.run_id,
            "--attempt",
            self.attempt_id,
            "--json",
            "--view",
            view,
            "--max-bytes",
            "1024",
        ]
        tool: JsonObject = {
            "namespace": "default",
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "view": view,
            "max_bytes": 1024,
        }
        if limit is not None:
            params["limit"] = str(limit)
            args.extend(["--limit", str(limit)])
            tool["limit"] = limit
        if cursor is not None:
            params["cursor"] = cursor
            args.extend(["--cursor", cursor])
            tool["cursor"] = tool_cursor

        wire = await self.http.get(path, params=params)
        try:
            saved = await self.sdk.attempt_trace(
                "default",
                self.run_id,
                self.attempt_id,
                view=view,
                cursor=cursor,
                limit=limit,
                max_bytes=1024,
            )
        except ApiError as error:
            sdk_status, document = error.status, error.body
        else:
            sdk_status, document = 200, saved.document
        cli = await kora(args, self.env)
        result = await call(self.mcp, tool)

        assert wire.status_code == sdk_status == status
        assert wire.headers["cache-control"] == "no-store"
        assert cli.code == int(status != 200)
        assert cli.stderr == b""
        assert result.get("isError", False) is (status != 200)
        expected = parse_json_object(wire.json())
        command = parse_json_object(json.loads(cli.stdout))
        content = child(result, "structuredContent")
        if status != 200:
            for body in (expected, document, command, content):
                assert child(body, "error").pop("request_id")
        assert expected == document == command
        if expected.get("next_cursor") is not None:
            assert content["next_cursor"] != expected["next_cursor"]
            assert expected == {**content, "next_cursor": expected["next_cursor"]}
        else:
            assert expected == content
        return expected, content


@asynccontextmanager
async def connected(
    case: TeamCase, preparer: DeploymentPreparer, client: OidcClient, tmp_path: Path
) -> AsyncGenerator[Readers]:
    async with open_http_worker(case) as harness:
        attempt = harness.claim.attempt_id
        await case.login(harness.browser, "colleague")
        cli, mcp = await pair(harness.browser)
        async with TeamHttpWorkerClient(harness.origin, BEARER) as worker:
            await worker.seal(attempt, harness.seal_request())
            result = await report_http_turn(case, harness)
            completion = await worker.complete(
                attempt, harness.complete_request(result=result)
            )
        run_id = harness.run_id
    assert completion.outcome == "failed"
    tls = write_tls_material(tmp_path)
    async with httpx.AsyncClient(trust_env=False) as transport:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
            team = team_routes(
                origin,
                ConsoleAssets(b"doc", {}),
                case.service.database,
                case.service.clock,
                replace(client, redirect_uri=origin + RouteName.OIDC_CALLBACK),
                transport,
            )
            app = await case.service.application(preparer, team)
            common = {"KORA_URL": origin, "KORA_CA_BUNDLE": str(tls.authority)}
            async with (
                serve(app, listener, tls),
                httpx.AsyncClient(
                    base_url=origin,
                    headers=authorization(cli.token),
                    trust_env=False,
                    verify=ssl.create_default_context(cafile=str(tls.authority)),
                ) as http,
                KoraClient(origin, cli.token, ca_bundle=tls.authority) as sdk,
            ):
                session = await start(
                    common | {"KORA_MCP_TOKEN": mcp.token}, "operating"
                )
                env = common | {"KORA_TOKEN": cli.token, "KORA_NAMESPACE": "default"}
                try:
                    yield Readers(run_id, "att_" + attempt, http, sdk, session, env)
                finally:
                    code, stderr = await session.close()
                assert code == 0
                assert b"private-rejected-candidate" not in stderr
                assert cli.token.encode() not in stderr
                assert mcp.token.encode() not in stderr


@pytest.mark.asyncio
async def test_live_trace_clients_agree_on_evidence_and_access(
    case: TeamCase,
    directory: TeamDirectory,
    preparer: DeploymentPreparer,
    client: OidcClient,
    tmp_path: Path,
) -> None:
    instruction = "x" + "🚀" * 300
    child(case.ir, "graph", "nodes", "triage", "config")["prompt"] = instruction
    case.runner.answer = {**ANSWER, "M1": "private-rejected-candidate"}

    async with connected(case, preparer, client, tmp_path) as readers:
        schema = await readers.http.get(RouteName.SCHEMA.value)
        outline, _ = await readers.read("outline")
        first, tool = await readers.read("prompt")
        cursor, tool_cursor = first["next_cursor"], tool["next_cursor"]
        assert isinstance(cursor, str)
        assert isinstance(tool_cursor, str)
        last, _ = await readers.read("prompt", cursor=cursor, tool_cursor=tool_cursor)
        validation, _ = await readers.read("validation")
        raw, _ = await readers.read("raw_output", status=404)
        turns, _ = await readers.read("turns", status=404)
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == case.colleague)
                .values(transcripts=False)
            )
        denied, _ = await readers.read("outline", status=403)
        blind: list[JsonObject] = []
        for arm in ("A", "B"):
            async with case.service.database.transaction() as writer:
                await writer.execute(
                    update(directory.membership)
                    .where(directory.membership.c.owner_id == case.colleague)
                    .values(transcripts=True)
                )
                await writer.execute(
                    update(run)
                    .where(run.c.id == readers.run_id[4:])
                    .values(idempotency_key="experiment " + arm)
                )
            hidden, _ = await readers.read("outline", status=404)
            blind.append(hidden)

    assert schema.status_code == 200
    paths = schema.json()["paths"]
    assert RouteName.CONSOLE_ATTEMPT_TRACE not in paths
    operation = paths[RouteName.ATTEMPT_TRACE]["get"]
    assert operation["operationId"] == "get_attempt_trace"
    assert operation["security"] == [{"BearerAuth": []}]
    assert {p["name"] for p in operation["parameters"] if p["in"] == "query"} == {
        "view",
        "cursor",
        "limit",
        "max_bytes",
    }
    assert (
        uncovered_operations(
            {RouteName.ATTEMPT_TRACE: paths[RouteName.ATTEMPT_TRACE]}, SOURCE_ROOT
        )
        == []
    )
    assert outline["status"] == "failed"
    assert validation["diagnosis"] == outline["validation_diagnosis"]
    assert child(validation, "diagnosis")["instance_path"] == "/M1"
    assert child(validation, "diagnosis")["rule"] == "enum"
    assert first["offset_bytes"] == 0
    assert first["truncated"] is True
    assert last["offset_bytes"] == len(str(first["prompt_chunk"]).encode()) == 1021
    assert last["next_cursor"] is None
    assert last["truncated"] is False
    prompt = str(first["prompt_chunk"]) + str(last["prompt_chunk"])
    assert prompt.startswith(instruction)
    assert (
        sha256(prompt.encode()).hexdigest()
        == child(outline, "sections", "prompt")["digest"]
    )
    for body in (raw, turns, *blind):
        assert child(body, "error")["code"] == "API001"
    for body in (raw, turns):
        assert child(body, "error", "details") == {"reason": "trace_unavailable"}
    assert child(denied, "error")["code"] == "API005"
    assert all(child(body, "error", "details") == {} for body in (denied, *blind))
