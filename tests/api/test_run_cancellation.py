import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import Connection, Update, insert, select, text, update
from sqlalchemy import event as sql_events

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import CSRF, REDEMPTION, SESSION
from kora.api.exchange import ApiExchange
from kora.api.installed_worker import installed_worker_profile
from kora.api.run_cancellation import RunCancellationRoutes
from kora.api.run_event_route import RunEventRoute
from kora.client import ApiError, KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database, Dialect
from kora.db.identifiers import IdentifierGenerator
from kora.db.reads import has_physical_attempt
from kora.db.tables import event, run, wait
from kora.db.team_authentication import TeamDirectory
from kora.engine.claim_context import claim_worker
from kora.engine.locks import Scope, ScopeKind, TransitionLocks
from kora.ir.json import JsonObject
from kora.models.console import LOGIN_LINK_PATH
from kora.models.run_cancellation import CancellationPreview, CancelRunRequest
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.evidence import ClosureEvidence, EvidenceScope, TerminationReceipt
from kora.protocols.worker_heartbeats import WorkerHeartbeat
from kora.standalone.console import InstalledConsole
from kora.standalone.team_authentication import team_routes
from tests.api.claim_support import BEARER, admit_expiry_run, request
from tests.api.deployment_cases import NAMESPACE, evaluator
from tests.api.heartbeat_support import heartbeat_api
from tests.api.run_read_support import VIEWER_CREDENTIAL, authorization, token
from tests.api.support import RequestIds, api_capture, client_for, lifespan
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.closing import until
from tests.db.seed import Seeder
from tests.engine.cancellation_support import pending_cancellation
from tests.engine.claim_support import WORKER_BYTES, ClaimCase
from tests.engine.heartbeat_support import heartbeat_body, self_closure
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.test_team_browser import CALLBACK, mutation, person

__all__ = ["api_capture", "client", "signer", "evaluator", "heartbeat_api"]

BASE = "/api/v1/namespaces/{ns}/runs/{run}/cancel"


def routes(database: Database, clock: AuthorityClock) -> RunCancellationRoutes:
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    return RunCancellationRoutes(
        database, IdentifierGenerator(clock.now), profile.limits
    )


def application(
    database: Database, capture: Capture | ApiExchange, clock: AuthorityClock
) -> ApiExchange:
    authentication = StaticTokenAuthenticator({}, database)
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
    return create_application(
        authentication,
        capture.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
        run_cancellation=routes(database, clock),
        console=console.routes(database, clock, authentication),
    )


@pytest.mark.asyncio
async def test_pending_cancel_cli_mcp_preview_and_duplicate_apply(
    database: Database, api_capture: Capture
) -> None:
    case = await pending_cancellation(database)
    await token(database, case.namespace_id)
    app = application(database, api_capture, AuthorityClock())
    run_id = "run_" + case.run_id
    path = BASE.format(ns="default", run=run_id)
    args: JsonObject = {"namespace": "default", "run_id": run_id}
    async with (
        running_app(app) as origin,
        httpx.AsyncClient(base_url=origin, trust_env=False) as remote,
    ):
        env = {
            "KORA_URL": origin,
            "KORA_TOKEN": VIEWER_CREDENTIAL,
            "KORA_NAMESPACE": "default",
        }
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )

        try:
            page = await remote.get(
                path + "-preview", headers=authorization() | {"Connection": "close"}
            )
            preview = CancellationPreview.model_validate(page.json())
            cli = await kora(["cancel", run_id, "--preview", "--json"], env)
            mcp = await session.request(
                "tools/call", {"name": "kora_cancel", "arguments": args}
            )
            before, _, _ = await case.snapshot()
            missing = await session.request(
                "tools/call",
                {"name": "kora_cancel", "arguments": args | {"preview": False}},
            )
            receipt = await session.request(
                "tools/call",
                {
                    "name": "kora_cancel",
                    "arguments": args
                    | {
                        "preview": False,
                        "revision": preview.revision,
                        "reason": "private note",
                    },
                },
            )
            retry = await kora(["cancel", run_id, "--reason", "second", "--json"], env)
            final = await kora(["cancel", run_id, "--preview"], env)
            repeated = await remote.post(
                path, json={"revision": preview.revision}, headers=authorization()
            )
            history = await remote.get(
                path.removesuffix("/cancel") + "/events", headers=authorization()
            )
        finally:
            code, stderr = await session.close()
    after, events, _ = await case.snapshot()

    assert page.status_code == repeated.status_code == 200
    assert page.headers["connection"] == "close"
    assert (
        page.headers["cache-control"] == repeated.headers["cache-control"] == "no-store"
    )
    assert cli.code == retry.code == code == 0
    assert final.code == 0
    assert b"cancelled (not cancellable)" in final.stdout
    assert b"This run has finished and can no longer be cancelled." in final.stdout
    assert b"--preview" not in final.stdout
    assert (
        page.json()
        == json.loads(cli.stdout)
        == cast("JsonObject", mcp["result"])["structuredContent"]
    )
    assert preview.cancellable
    assert preview.affected_nodes == preview.affected_attempts == 0
    assert before["status"] == "pending"
    assert cast("JsonObject", missing["result"])["isError"] is True
    assert (
        repeated.json()
        == json.loads(retry.stdout)
        == cast("JsonObject", receipt["result"])["structuredContent"]
    )
    assert repeated.json() == {
        "run_id": run_id,
        "status": "cancelled",
        "outstanding_attempts": 0,
    }
    assert after["status"] == "cancelled"
    assert [e["kind"] for e in events] == [
        "run.cancellation_requested",
        "run.cancelled",
    ]
    assert events[0]["payload"] == {
        "revision": preview.revision,
        "reason": "private note",
    }
    assert history.status_code == 200
    assert [item["reason"] for item in history.json()["items"]] == ["cancelled", None]
    assert (
        b"private note"
        not in stderr + retry.stdout + repeated.content + history.content
    )
    assert "private note" not in str(api_capture.finish())


@pytest.mark.asyncio
async def test_cancel_validation_staleness_and_concurrency(
    database: Database, api_capture: Capture
) -> None:
    case = await pending_cancellation(database)
    await token(database, case.namespace_id)
    app = application(database, api_capture, AuthorityClock())
    path = BASE.format(ns="default", run="run_" + case.run_id)
    async with client_for(app) as remote:
        remote.headers.update(authorization())
        page = await remote.get(path + "-preview")
        revision = page.json()["revision"]
        async with database.transaction() as writer:
            await writer.execute(
                update(run).where(run.c.id == case.run_id).values(target_key="changed")
            )
            failed = await Seeder(writer).run(
                case.namespace_id, case.graph_id, case.version_id, status="failed"
            )

        invalid = [
            await remote.post(path, json=body)
            for body in (
                {},
                {"revision": True},
                {"revision": "0" * 63},
                {"revision": revision, "force": True},
                {"revision": revision, "reason": "x" * 2049},
                {"revision": revision, "reason": "\0"},
            )
        ]
        query = await remote.get(path + "-preview?cursor=bad")
        malformed = await remote.request("GET", path + "-preview", content=b"{}")
        outside = await remote.get(path.replace("default", "other") + "-preview")
        stale = await remote.post(path, json={"revision": revision})
        finished = [
            await remote.post(
                BASE.format(ns="default", run="run_" + identity),
                json={"revision": revision},
            )
            for identity in (case.original_id, failed)
        ]
        _, history, _ = await case.snapshot()
        fresh = (await remote.get(path + "-preview")).json()["revision"]
        responses = await asyncio.gather(
            *(remote.post(path, json={"revision": fresh}) for _ in range(2))
        )
    _, events, _ = await case.snapshot()

    assert all(r.status_code == 422 for r in (*invalid, query, malformed))
    assert outside.status_code == 403
    for refused in (stale, *finished):
        assert refused.status_code == 409
        error = refused.json()["error"]
        assert error["code"] == "API006"
        assert error["details"] == {}
        assert error["retryable"] is False
    assert (
        stale.json()["error"]["message"] == "Preview the run again before cancelling."
    )
    assert all(
        response.json()["error"]["message"]
        == "The run has finished and can no longer be cancelled."
        for response in finished
    )
    assert history == []
    assert fresh != revision
    assert [r.status_code for r in responses] == [200, 200]
    assert responses[0].json() == responses[1].json()
    assert len(events) == 2


@pytest.mark.asyncio
async def test_active_cancel_paging_and_verified_worker_release(
    database: Database,
    heartbeat_api: tuple[ClaimCase, AuthorityClock, ApiExchange],
) -> None:
    case, clock, worker_app = heartbeat_api
    await admit_expiry_run(database, case, "1h")
    await token(database, case.binding.run.namespace_id)
    app = application(database, worker_app, clock)
    run_id = "run_" + case.binding.run.run_id
    async with (
        KoraClient("http://127.0.0.1", BEARER, asgi_app=worker_app) as worker,
        KoraClient("http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app) as operator,
    ):
        grant = (await worker.claim_worker(case.query.worker_id, request(case))).claim
        assert grant is not None
        async with database.transaction() as writer:
            seed = Seeder(writer)
            ids = await seed.nodes(
                case.binding.run.run_id,
                [f"next{i}" for i in range(51)],
                "pending",
                True,
            )
            await seed.node(case.binding.run.run_id, "done", "succeeded")
        closure = self_closure(grant)
        closure = closure.model_copy(
            update={
                "quiescence": closure.quiescence.model_copy(
                    update={"closed_at": clock.now()}
                )
            }
        )
        proof = TerminationReceipt(
            kind="termination",
            attempt_id=grant.attempt_id,
            execution_domain_id=grant.execution_domain_id,
            evidence_ref="registry:result",
            retirement_id="retired",
            stopped_at=clock.now(),
            scope=EvidenceScope.NO_RUNNER_STARTED,
        )
        body = WorkerHeartbeat(
            dispatcher_id=grant.current_grant.dispatcher_id,
            lease_epoch=grant.lease_epoch,
            grant_history_complete=grant.grant_history,
            evidence=ClosureEvidence(
                runtime=None, dispatchers=(closure,), publication=None
            ),
        )
        pulse = heartbeat_body(grant)

        first = (await operator.preview_run_cancellation(NAMESPACE, run_id)).response
        clock.moment += timedelta(seconds=1)
        renewed = await worker.heartbeat_attempt(grant.attempt_id, pulse)
        second = (
            await operator.preview_run_cancellation(
                NAMESPACE, run_id, cursor=first.next_cursor
            )
        ).response
        clock.moment += timedelta(seconds=1)
        latest = await worker.heartbeat_attempt(grant.attempt_id, pulse)
        command = CancelRunRequest(revision=first.revision)
        receipt = await operator.cancel_run(NAMESPACE, run_id, command)
        draining = (await operator.preview_run_cancellation(NAMESPACE, run_id)).response
        with pytest.raises(ApiError) as stale:
            await operator.preview_run_cancellation(
                NAMESPACE, run_id, cursor=first.next_cursor
            )
        partial = await worker.heartbeat_attempt(grant.attempt_id, body)
        with pytest.raises(ApiError) as unbound:
            await worker.heartbeat_attempt(
                grant.attempt_id,
                body.model_copy(
                    update={
                        "evidence": ClosureEvidence(
                            runtime=proof.model_copy(
                                update={"attempt_id": case.binding.node_id}
                            ),
                            dispatchers=(),
                            publication=None,
                        )
                    }
                ),
            )
        async with database.read_transaction() as reader:
            held = await has_physical_attempt(reader, case.binding.run.run_id)
        closed = await worker.heartbeat_attempt(
            grant.attempt_id,
            body.model_copy(
                update={
                    "evidence": ClosureEvidence(
                        runtime=proof, dispatchers=(closure,), publication=None
                    )
                }
            ),
        )
        repeated = await operator.cancel_run(NAMESPACE, run_id, command)
        final = (await operator.preview_run_cancellation(NAMESPACE, run_id)).response

    assert latest.lease_until > renewed.lease_until
    assert first.revision == second.revision
    assert first.affected_nodes == second.affected_nodes == 52
    assert first.affected_attempts == second.affected_attempts == 1
    assert first.node_ids + second.node_ids == tuple(
        "node_" + key for key in sorted([case.binding.node_id, *ids])
    )
    assert second.attempt_ids == ("att_" + grant.attempt_id,)
    assert second.next_cursor is None
    assert receipt.response.status == "cancellation_requested"
    assert receipt.response.outstanding_attempts == 1
    assert draining.affected_attempts == 0
    assert draining.outstanding_attempts == 1
    assert partial.desired_state == closed.desired_state == "cancel"
    assert (stale.value.status, stale.value.code) == (409, "API006")
    cursor_error = stale.value.body["error"]
    assert isinstance(cursor_error, dict)
    assert (
        cursor_error["message"]
        == "The run has finished and can no longer be cancelled."
    )
    assert (unbound.value.status, unbound.value.code) == (422, "API003")
    assert held
    assert repeated.response.status == "cancelled"
    assert final.run_status == "cancelled"
    assert not final.cancellable
    assert final.outstanding_attempts == 0


@pytest.mark.asyncio
async def test_console_signal_withholds_receipt_when_session_revoked_at_commit(
    database: Database,
    heartbeat_api: tuple[ClaimCase, AuthorityClock, ApiExchange],
) -> None:
    case, clock, worker_app = heartbeat_api
    parent = case.binding.run
    await admit_expiry_run(database, case, "1h")
    await token(database, parent.namespace_id)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        node = await seed.node(parent.run_id, "release", "waiting")
        wait_id = seed.new_id()
        await writer.execute(
            insert(wait).values(
                id=wait_id,
                node_instance_id=node,
                kind="admission",
                status="open",
                wake_at=clock.now() + timedelta(minutes=1),
                subscription={
                    "kind": "wait",
                    "event": "confirmed",
                    "timeout_seconds": 60,
                    "output_schema": {"type": "object"},
                },
                **seed.stamps(),
            )
        )
    authentication = StaticTokenAuthenticator({}, database)
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {})).routes(
        database, clock, authentication
    )
    app = create_application(
        authentication,
        worker_app.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
        run_cancellation=replace(routes(database, clock), personal_codex=True),
        console=console,
    )
    run_id = "run_" + parent.run_id
    path = f"/console/api/v1/namespaces/{NAMESPACE}/runs/{run_id}/signal"
    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):
        link = await browser.post(
            LOGIN_LINK_PATH,
            json={"namespace": NAMESPACE, "run_id": run_id},
            headers=authorization(),
        )
        await browser.get(link.json()["url"], headers=REDEMPTION)
        key = browser.cookies[SESSION]

        def revoke(connection: Connection) -> None:
            console.sessions.sessions.pop(key)

        def on_write(connection: Connection, statement: object, *args: object) -> None:
            if isinstance(statement, Update) and statement.table is wait:
                sql_events.listen(connection, "commit", revoke)

        engine = database.writer_engine.sync_engine
        sql_events.listen(engine, "after_execute", on_write)

        try:
            response = await browser.post(
                path,
                json={"node": "release", "event": "confirmed", "payload": {}},
                headers=mutation(browser),
            )
        finally:
            sql_events.remove(engine, "after_execute", on_write)
    async with database.read_transaction() as reader:
        observed = await reader.scalar(
            select(wait.c.observation).where(wait.c.id == wait_id)
        )

    assert observed == {"event": {}}
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "API009"
    assert wait_id not in response.text


@pytest.mark.asyncio
async def test_session_mirrors_require_same_origin_and_live_csrf(
    database: Database, api_capture: Capture
) -> None:
    case = await pending_cancellation(database)
    await token(database, case.namespace_id)
    app = application(database, api_capture, AuthorityClock())
    framework = app.application
    assert isinstance(framework, FastAPI)
    run_id = "run_" + case.run_id
    path = "/console" + BASE.format(ns="default", run=run_id)
    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):
        link = await browser.post(
            LOGIN_LINK_PATH,
            json={"namespace": "default", "run_id": run_id},
            headers=authorization(),
        )
        await browser.get(link.json()["url"], headers=REDEMPTION)
        valid = mutation(browser)

        page = await browser.get(path + "-preview", headers=SAME_ORIGIN)
        body = {"revision": page.json()["revision"]}
        mixed = await browser.get(
            path + "-preview", headers=SAME_ORIGIN | authorization()
        )
        refused = [
            await browser.post(path, json=body, headers=h)
            for h in (
                SAME_ORIGIN,
                valid | authorization(),
                valid | {"origin": "https://example.org"},
                valid | {"x-csrf-token": "0" * 64},
                valid | {"sec-fetch-site": "cross-site"},
            )
        ]
        accepted = await browser.post(path, json=body, headers=valid)
        browser.cookies.clear()
        expired = await browser.post(path, json=body, headers=valid)
        paths = framework.openapi()["paths"]

    assert all(r.status_code == 403 for r in (*refused, mixed))
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "cancelled"
    assert expired.status_code == 401
    assert not any(path.startswith("/console/") for path in paths)


@pytest.mark.asyncio
async def test_team_revocation_between_preview_and_apply(
    database: Database, api_capture: Capture, client: OidcClient
) -> None:
    case = await pending_cancellation(database)
    directory = TeamDirectory()
    owner = await person(database, directory)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await writer.execute(
            insert(directory.membership).values(
                owner_id=owner,
                namespace_id=case.namespace_id,
                viewer=True,
                operator=True,
                editor=False,
                admin=False,
                transcripts=False,
                approve=False,
                **seed.stamps(),
            )
        )
    clock = AuthorityClock()
    async with httpx.AsyncClient(trust_env=False) as transport:
        team = team_routes(
            ORIGIN,
            ConsoleAssets(b"doc", {}),
            database,
            clock,
            replace(client, redirect_uri=ORIGIN + CALLBACK),
            transport,
        )
        app = create_application(
            team.authenticator,
            api_capture.diagnostics,
            clock,
            RequestIds(),
            team=team,
            run_cancellation=routes(database, clock),
        )
        session = team.console.sessions.start_team(owner)
        assert session is not None
        key, current = session
        path = "/console" + BASE.format(ns="default", run="run_" + case.run_id)
        async with (
            lifespan(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=ORIGIN,
                trust_env=False,
                cookies={SESSION: key, CSRF: current.csrf},
            ) as browser,
        ):
            valid = mutation(browser)
            page = await browser.get(path + "-preview", headers=SAME_ORIGIN)
            body = {"revision": page.json()["revision"]}

            async with database.transaction() as writer:
                await writer.execute(
                    update(directory.membership).values(operator=False)
                )
            denied = await browser.post(path, headers=valid, json=body)
            async with database.transaction() as writer:
                await writer.execute(
                    update(directory.membership).values(operator=True, viewer=False)
                )
            hidden = await browser.get(path + "-preview", headers=SAME_ORIGIN)
            async with database.transaction() as writer:
                await writer.execute(update(directory.membership).values(viewer=True))
            accepted = await browser.post(path, headers=valid, json=body)
    async with database.read_transaction() as reader:
        actors = list(
            await reader.scalars(
                select(event.c.actor).where(
                    event.c.kind == "run.cancellation_requested"
                )
            )
        )

    assert denied.status_code == hidden.status_code == 403
    assert accepted.status_code == 200
    assert actors == [
        {"kind": "user", "owner": owner, "token_id": current.credential.token_id}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("heartbeat_api", [10000], indirect=True)
async def test_cancelled_heartbeat_waits_for_capacity_before_locking_worker(
    database: Database, heartbeat_api: tuple[ClaimCase, AuthorityClock, ApiExchange]
) -> None:
    case, clock, worker_app = heartbeat_api
    await admit_expiry_run(database, case, "1h")
    await token(database, case.binding.run.namespace_id)
    app = application(database, worker_app, clock)
    run_id = "run_" + case.binding.run.run_id
    async with (
        KoraClient("http://127.0.0.1", BEARER, asgi_app=worker_app) as worker,
        KoraClient("http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app) as operator,
    ):
        grant = (await worker.claim_worker(case.query.worker_id, request(case))).claim
        assert grant is not None
        page = await operator.preview_run_cancellation(NAMESPACE, run_id)
        await operator.cancel_run(
            NAMESPACE, run_id, CancelRunRequest(revision=page.response.revision)
        )
        closure = self_closure(grant)
        closure = closure.model_copy(
            update={
                "quiescence": closure.quiescence.model_copy(
                    update={"closed_at": clock.now()}
                )
            }
        )
        body = WorkerHeartbeat(
            dispatcher_id=grant.dispatcher_id,
            lease_epoch=grant.lease_epoch,
            grant_history_complete=grant.grant_history,
            evidence=ClosureEvidence(
                runtime=TerminationReceipt(
                    kind="termination",
                    attempt_id=grant.attempt_id,
                    execution_domain_id=grant.execution_domain_id,
                    evidence_ref="registry:result",
                    retirement_id="retired",
                    stopped_at=clock.now(),
                    scope=EvidenceScope.NO_RUNNER_STARTED,
                ),
                dispatchers=(closure,),
                publication=None,
            ),
        )

        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            async with database.transaction() as writer:
                locks = TransitionLocks(writer)
                await locks.acquire_run(case.identifiers.new())
                await locks.acquire_scopes((Scope(ScopeKind.GLOBAL),))
                close = tasks.create_task(
                    worker.heartbeat_attempt(grant.attempt_id, body)
                )
                if database.dialect is Dialect.POSTGRESQL:
                    while not await writer.scalar(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
                            "AND locktype = 'advisory' AND pg_backend_pid() "
                            "= ANY(pg_blocking_pids(pid)))"
                        )
                    ):
                        pass
                else:
                    await until(lambda: database.units_in_flight() == 2)
                await claim_worker(
                    writer, case.query, case.principal, WORKER_BYTES, lock=True
                )
        async with database.read_transaction() as reader:
            held = await has_physical_attempt(reader, case.binding.run.run_id)

    assert close.result().desired_state == "cancel"
    assert not held
