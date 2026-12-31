import asyncio
import json
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import select, update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import CSRF, REDEMPTION, SESSION
from kora.api.console_sessions import SESSION_LIFETIME
from kora.api.run_event_route import RunEventRoute
from kora.api.run_result_route import RunResultRoute, RunResultUnavailable
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import api_token, run
from kora.db.tokens import revoke_token
from kora.ir.json import JsonObject, parse_json_object
from kora.models.console import LOGIN_LINK_PATH
from kora.models.graphs import OpaqueObject
from kora.models.run_result import RESULT_BYTES, RunResult
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.standalone.console import InstalledConsole
from tests.api.run_read_support import (
    SOURCE_ROOT,
    VIEWER_CREDENTIAL,
    authorization,
    token,
)
from tests.api.support import RequestIds, api_capture, client_for, lifespan
from tests.api.test_console_sessions import LOGOUT, ORIGIN, SAME_ORIGIN
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.test_run_event_reads import SYSTEM, EventScope, seed_event, seed_run
from tests.engine.test_usage_acceptance import coverage, usage
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock
from tests.support.parity import uncovered_operations

__all__ = ["api_capture"]

PATH = "/api/v1/namespaces/{ns}/runs/{run}/result"
CANARY = "private-result-content"
ABSENT = "run_" + "0" * 26


async def saved_result(database: Database) -> tuple[EventScope, RunResult]:
    async with database.transaction() as writer:
        scope = await seed_run(writer)
        await writer.execute(
            update(run).where(run.c.id == scope.run_id).values(status="succeeded")
        )
        version = await writer.scalar(
            select(run.c.graph_version_id).where(run.c.id == scope.run_id)
        )
    await token(database, scope.namespace_id, transcripts=True)
    return scope, RunResult(
        run_id="run_" + scope.run_id,
        graph_version_id=f"gv_{version}",
        node_path="triage",
        attempt_id="att_" + scope.attempt_id,
        status="succeeded",
        output=OpaqueObject({"M1": "delivery", "note": CANARY}),
        usage=(usage(billing_class="subscription", input_tokens=13),),
        usage_coverage=coverage(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("report", [False, True], ids=["agent", "report"])
async def test_run_result_parity(
    database: Database, api_capture: Capture, report: bool
) -> None:
    scope, saved = await saved_result(database)
    if report:
        saved = saved.model_copy(
            update={
                "node_path": "rank",
                "output": OpaqueObject(
                    {
                        "topics": [
                            {
                                "topic": "delivery",
                                "customers": 1,
                                "message_ids": ["M1", "M2"],
                            }
                        ]
                    }
                ),
            }
        )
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
    assert service.status_code == 403
    assert outside.status_code == denied.status_code == 404
    assert denied.json()["error"]["code"] == outside.json()["error"]["code"] == "API001"
    assert metadata.status_code == pending.status_code == 409
    assert (
        metadata.json()["error"]["details"]
        == pending.json()["error"]["details"]
        == {"reason": "run_in_progress", "next_action": "check_runs_or_events"}
    )
    assert extra.status_code == 422
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "status"),
    [
        ("transcripts", 403),
        ("namespace", 404),
        ("revoked", 401),
        ("logout", 401),
        ("expired", 401),
    ],
)
async def test_console_result_rechecks_session_and_grant(
    database: Database, api_capture: Capture, change: str, status: int
) -> None:
    scope, saved = await saved_result(database)
    async with database.transaction() as writer:
        other = await seed_run(writer, "other")
        owner = (await writer.execute(select(api_token.c.id))).scalar_one()
    clock = AuthorityClock()
    authentication = StaticTokenAuthenticator({}, database)
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
    reads: list[tuple[str, str]] = []

    async def read(namespace_id: str, run_id: str) -> RunResult:
        reads.append((namespace_id, run_id))
        return saved

    app = create_application(
        authentication,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
        run_result=RunResultRoute(database, read),
        console=console.routes(database, clock, authentication),
    )
    canonical = PATH.format(ns="default", run=saved.run_id)
    path = "/console" + canonical
    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):
        link = await browser.post(
            LOGIN_LINK_PATH,
            json={"namespace": "default", "run_id": saved.run_id},
            headers=authorization(),
        )
        login = await browser.get(link.json()["url"], headers=REDEMPTION)
        assert login.status_code == 303
        cookie = {"cookie": f"{SESSION}={browser.cookies[SESSION]}"}
        result = await browser.get(path, headers=SAME_ORIGIN)

        if change == "logout":
            signout = await browser.delete(
                LOGOUT,
                headers={"origin": ORIGIN, "x-csrf-token": browser.cookies[CSRF]},
            )
            assert signout.status_code == 204
        elif change == "expired":
            clock.moment += SESSION_LIFETIME
        else:
            async with database.transaction() as writer:
                if change == "revoked":
                    await revoke_token(writer, owner)
                else:
                    grants = (
                        [{"namespace_id": scope.namespace_id, "transcripts": False}]
                        if change == "transcripts"
                        else [{"namespace_id": other.namespace_id, "transcripts": True}]
                    )
                    await writer.execute(
                        update(api_token)
                        .where(api_token.c.id == owner)
                        .values(namespaces=grants)
                    )
        denied = await browser.get(path, headers={**SAME_ORIGIN, **cookie})
        if change == "transcripts":
            events = await browser.get(
                path.removesuffix("result") + "events", headers=SAME_ORIGIN
            )
            assert events.status_code == 200
        if change == "namespace":
            outside = await browser.get(
                path.replace("/default/", "/other/"), headers=SAME_ORIGIN
            )
            assert outside.status_code == 404

    assert reads == [(scope.namespace_id, scope.run_id)]
    assert result.status_code == 200
    assert result.json() == saved.model_dump(mode="json")
    assert (
        result.headers["cache-control"] == denied.headers["cache-control"] == "no-store"
    )
    assert "set-cookie" not in result.headers
    assert denied.status_code == status
    assert CANARY not in denied.text
    assert CANARY not in str(api_capture.finish())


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("pending", "run_in_progress"),
        ("running", "run_in_progress"),
        ("failed", "run_failed"),
        ("cancelled", "run_cancelled"),
    ],
)
async def test_result_conflict_precedes_storage_and_matches_console(
    database: Database, api_capture: Capture, status: str, reason: str
) -> None:
    scope, saved = await saved_result(database)
    async with database.transaction() as writer:
        await writer.execute(
            update(run).where(run.c.id == scope.run_id).values(status=status)
        )
    clock = AuthorityClock()
    authentication = StaticTokenAuthenticator({}, database)
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))

    async def unexpected_read(namespace_id: str, run_id: str) -> RunResult:
        pytest.fail("Unsuccessful runs cannot serve stored output")

    app = create_application(
        authentication,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
        run_result=RunResultRoute(database, unexpected_read),
        console=console.routes(database, clock, authentication),
    )
    path = PATH.format(ns="default", run=saved.run_id)

    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):
        response = await browser.get(path, headers=authorization())
        link = await browser.post(
            LOGIN_LINK_PATH,
            json={"namespace": "default", "run_id": saved.run_id},
            headers=authorization(),
        )
        login = await browser.get(link.json()["url"], headers=REDEMPTION)
        mirrored = await browser.get("/console" + path, headers=SAME_ORIGIN)

    assert login.status_code == 303
    for refusal in (response, mirrored):
        assert refusal.status_code == 409
        assert refusal.headers["cache-control"] == "no-store"
        error = refusal.json()["error"]
        assert error["code"] == "API002"
        assert error["retryable"] is (reason == "run_in_progress")
        assert error["details"] == {
            "reason": reason,
            "next_action": "check_runs_or_events",
        }
        assert CANARY not in refusal.text


@pytest.mark.asyncio
async def test_failed_result_through_operating_clients(
    database: Database, api_capture: Capture
) -> None:
    scope, saved = await saved_result(database)
    async with database.transaction() as writer:
        await writer.execute(
            update(run).where(run.c.id == scope.run_id).values(status="failed")
        )
        await seed_event(
            writer,
            scope,
            SYSTEM,
            0,
            kind="run.failed",
            payload={"reason": "duplicate_candidate_id", "stderr": CANARY},
        )

    async def unexpected_read(namespace_id: str, run_id: str) -> RunResult:
        pytest.fail("Unsuccessful runs cannot serve stored output")

    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_result=RunResultRoute(database, unexpected_read),
    )

    async with running_app(app) as origin:
        async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
            response = await client.get(
                PATH.format(ns="default", run=saved.run_id), headers=authorization()
            )
        cli = await kora(
            ["result", saved.run_id, "--namespace", "default", "--json"],
            {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL},
        )
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        try:
            reply = await session.request(
                "tools/call",
                {
                    "name": "kora_result",
                    "arguments": {"namespace": "default", "run_id": saved.run_id},
                },
            )
        finally:
            code, stderr = await session.close()

    assert code == 0
    assert cli.code == 1
    result = cast("JsonObject", reply["result"])
    assert result["isError"] is True
    assert response.status_code == 409
    for body in (response.json(), json.loads(cli.stdout), result["structuredContent"]):
        error = parse_json_object(parse_json_object(body)["error"])
        assert error["code"] == "API002"
        assert error["details"] == {
            "reason": "run_failed",
            "failure_reason": "duplicate_candidate_id",
            "next_action": "check_runs_or_events",
        }
    assert CANARY.encode() not in response.content + cli.stdout + cli.stderr + stderr
    assert CANARY not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "payload", "expected"),
    [
        (
            "failed",
            {"reason": "unknown_message_id", "error_class": "artifact_invalid"},
            "unknown_message_id",
        ),
        ("failed", {"reason": "missing_message_id"}, "missing_message_id"),
        ("failed", {"reason": CANARY, "deadline": {"reason": "timeout"}}, "timeout"),
        (
            "failed",
            {"failed_nodes": {"sample": [{"error_class": "artifact_invalid"}]}},
            "artifact_invalid",
        ),
        ("failed", {"reason": CANARY}, None),
        ("failed", {"reason": "concurrency_limit"}, None),
        (
            "failed",
            {"reason": "execution_recovery", "error_class": "timeout"},
            "timeout",
        ),
        ("failed", {"reason": "nonzero_exit", "padding": "x" * 20000}, None),
        ("cancelled", {"reason": CANARY}, "cancelled"),
    ],
)
async def test_only_safe_terminal_event_reasons_reach_result_conflicts(
    database: Database,
    api_capture: Capture,
    status: str,
    payload: JsonObject,
    expected: str | None,
) -> None:
    async with database.transaction() as writer:
        scope = await seed_run(writer)
        await writer.execute(
            update(run).where(run.c.id == scope.run_id).values(status=status)
        )
        await seed_event(
            writer, scope, SYSTEM, 0, kind=f"run.{status}", payload=payload
        )
        await seed_event(
            writer,
            scope,
            SYSTEM,
            0,
            kind="attempt.failed",
            payload={"reason": "nonzero_exit"},
            event_id="7" + "Z" * 25,
        )
    await token(database, scope.namespace_id)

    async def unexpected_read(namespace_id: str, run_id: str) -> RunResult:
        pytest.fail("Unsuccessful runs cannot serve stored output")

    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_result=RunResultRoute(database, unexpected_read),
    )
    path = PATH.format(ns="default", run="run_" + scope.run_id)

    async with client_for(app) as client:
        response = await client.get(path, headers=authorization())

    assert response.status_code == 409
    details = response.json()["error"]["details"]
    assert details["reason"] == "run_" + status
    assert details.get("failure_reason") == expected
    assert CANARY not in response.text
    assert CANARY not in str(api_capture.finish())
    assert database.units_in_flight() == 0
