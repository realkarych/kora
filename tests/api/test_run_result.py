import asyncio
import json
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import select

from kora.api.application import create_application
from kora.api.run_result_route import RunResultRoute, RunResultUnavailable
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import run
from kora.db.tokens import revoke_token
from kora.ir.json import JsonObject, parse_json_object
from kora.models.graphs import OpaqueObject
from kora.models.run_result import RESULT_BYTES, RunResult
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from tests.api.run_read_support import (
    SOURCE_ROOT,
    VIEWER_CREDENTIAL,
    authorization,
    token,
)
from tests.api.support import RequestIds, api_capture, client_for
from tests.cli.test_deploy_command import kora
from tests.client.support import running_app
from tests.db.test_run_event_reads import EventScope, seed_run
from tests.engine.test_usage_acceptance import coverage, usage
from tests.mcp.test_stdio_deploy import start
from tests.plugins.authentication.support import AuthorityClock
from tests.support.parity import uncovered_operations

__all__ = ["api_capture"]

PATH = "/api/v1/namespaces/{ns}/runs/{run}/result"
CANARY = "private-result-content"
ABSENT = "run_" + "0" * 26


async def saved_result(database: Database) -> tuple[EventScope, RunResult]:
    async with database.transaction() as writer:
        scope = await seed_run(writer)
        version = await writer.scalar(
            select(run.c.graph_version_id).where(run.c.id == scope.run_id)
        )
    await token(database, scope.namespace_id, transcripts=True)
    return scope, RunResult(
        run_id="run_" + scope.run_id,
        graph_version_id=f"gv_{version}",
        node_path="triage",
        attempt_id=scope.attempt_id,
        status="succeeded",
        output=OpaqueObject({"M1": "delivery", "note": CANARY}),
        usage=(usage(billing_class="subscription", input_tokens=13),),
        usage_coverage=coverage(),
    )


@pytest.mark.asyncio
async def test_run_result_parity(database: Database, api_capture: Capture) -> None:
    scope, saved = await saved_result(database)
    reads: list[tuple[str, str]] = []

    async def read(namespace_id: str, run_id: str) -> RunResult:
        reads.append((namespace_id, run_id))
        return saved

    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_result=RunResultRoute(database, read),
    )
    framework = app.application
    assert isinstance(framework, FastAPI)

    async with (
        running_app(app) as origin,
        KoraClient("http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app) as local,
        httpx.AsyncClient(base_url=origin, trust_env=False) as client,
    ):
        remote = await client.get(
            PATH.format(ns="default", run=saved.run_id), headers=authorization()
        )
        result = await local.get_run_result("default", saved.run_id)
        env = {
            "KORA_URL": origin,
            "KORA_TOKEN": VIEWER_CREDENTIAL,
            "KORA_NAMESPACE": "default",
        }
        cli = await kora(["result", saved.run_id, "--json"], env)
        missing = await kora(["result", ABSENT, "--json"], env)
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        mcp = await session.request(
            "tools/call",
            {
                "name": "kora_result",
                "arguments": {"namespace": "default", "run_id": saved.run_id},
            },
        )
        refused = await session.request(
            "tools/call",
            {
                "name": "kora_result",
                "arguments": {"namespace": "default", "run_id": ABSENT},
            },
        )
        code, stderr = await session.close()

    paths = cast("dict[str, object]", parse_json_object(framework.openapi())["paths"])
    assert PATH in paths
    assert uncovered_operations(paths, SOURCE_ROOT) == []
    assert remote.status_code == 200
    assert remote.headers["cache-control"] == "no-store"
    assert code == cli.code == 0
    assert reads == [(scope.namespace_id, scope.run_id)] * 4
    assert saved == result.response
    assert json.loads(remote.content)["usage"][0]["source"] == {}
    assert (
        saved.model_dump(mode="json")
        == result.document
        == json.loads(remote.content)
        == json.loads(cli.stdout)
        == cast("JsonObject", mcp["result"])["structuredContent"]
    )
    assert missing.code == 1
    error = cast("JsonObject", refused["result"])
    assert error["isError"] is True
    assert json.loads(missing.stdout)["error"]["code"] == "API001"
    assert (
        cast("JsonObject", cast("JsonObject", error["structuredContent"])["error"])[
            "code"
        ]
        == "API001"
    )
    assert CANARY.encode() not in stderr + cli.stderr + missing.stdout
    records = api_capture.finish()
    assert any(
        record["event"] == "api.run_result.finished" and record["rows"] == 1
        for record in records
    )
    assert CANARY not in str(records)


@pytest.mark.asyncio
async def test_result_requires_current_personal_grant_and_scoped_run(
    database: Database, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        scope = await seed_run(writer)
        other = await seed_run(writer, "other")
    owner = await token(database, scope.namespace_id, transcripts=True)
    await token(database, scope.namespace_id, "metadata")
    await token(database, scope.namespace_id, "worker", "service")
    calls: list[str] = []

    async def read(namespace_id: str, run_id: str) -> None:
        calls.append(run_id)

    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_result=RunResultRoute(database, read),
    )
    path = PATH.format(ns="default", run="run_" + scope.run_id)
    foreign = PATH.format(ns="default", run="run_" + other.run_id)

    async with client_for(app) as client:
        anonymous = await client.get(path)
        metadata = await client.get(path, headers=authorization("metadata"))
        service = await client.get(path, headers=authorization("worker"))
        denied = await client.get(
            path.replace("default", "other"), headers=authorization()
        )
        outside = await client.get(foreign, headers=authorization())
        extra = await client.get(path + "?source=true", headers=authorization())
        pending = await client.get(path, headers=authorization())
        async with database.transaction() as writer:
            await revoke_token(writer, owner)
        revoked = await client.get(path, headers=authorization())

    assert anonymous.status_code == revoked.status_code == 401
    assert denied.status_code == service.status_code == metadata.status_code == 403
    assert outside.status_code == pending.status_code == 404
    assert extra.status_code == 422
    assert calls == [scope.run_id]


@pytest.mark.asyncio
async def test_result_is_not_installed_by_default(
    database: Database, api_capture: Capture
) -> None:
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
    )
    framework = app.application
    assert isinstance(framework, FastAPI)

    async with client_for(app) as client:
        result = await client.get(PATH.format(ns="default", run=ABSENT))

    assert result.status_code == 404
    assert PATH not in framework.openapi()["paths"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "status"),
    [
        ("mismatch", 500),
        ("source", 500),
        ("storage", 503),
        ("oversized", 409),
        ("timeout", 409),
    ],
)
async def test_reader_failures_hide_content(
    database: Database, api_capture: Capture, failure: str, status: int
) -> None:
    _, saved = await saved_result(database)

    async def read(namespace_id: str, run_id: str) -> RunResult:
        if failure == "storage":
            raise RunResultUnavailable(CANARY)
        if failure == "source":
            private = usage(source={"diagnostic": CANARY})
            return saved.model_copy(update={"usage": (private,)})
        if failure == "timeout":
            raise TimeoutError(CANARY)
        if failure == "oversized":
            saved.output["padding"] = "x" * (RESULT_BYTES - 100)
            return saved
        return saved.model_copy(update={"run_id": ABSENT})

    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_result=RunResultRoute(database, read),
    )
    path = PATH.format(ns="default", run=saved.run_id)

    async with client_for(app) as client:
        response = await client.get(path, headers=authorization())

    assert response.status_code == status
    assert CANARY not in response.text
    assert CANARY not in str(api_capture.finish())


@pytest.mark.asyncio
async def test_cancellation_drains_the_result_reader(
    database: Database, api_capture: Capture
) -> None:
    _, saved = await saved_result(database)
    started = asyncio.Event()
    released = asyncio.Event()

    async def read(namespace_id: str, run_id: str) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_result=RunResultRoute(database, read),
    )
    path = PATH.format(ns="default", run=saved.run_id)

    async with client_for(app) as client, asyncio.TaskGroup() as tasks:
        request = tasks.create_task(client.get(path, headers=authorization()))
        await asyncio.wait_for(started.wait(), 5)
        request.cancel()

    assert request.cancelled()
    assert released.is_set()


@pytest.mark.asyncio
async def test_usage_diagnostics_cannot_enter_saved_results(database: Database) -> None:
    _, saved = await saved_result(database)
    payload = saved.model_dump()
    payload["usage"] = [usage(source={"private": CANARY})]

    with pytest.raises(ValidationError) as caught:
        RunResult.model_validate(payload)

    assert CANARY not in str(caught.value)
