import json
from datetime import timedelta
from decimal import Decimal
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event, insert, update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION
from kora.api.exchange import ApiExchange
from kora.api.run_cost_route import RunCostRoute
from kora.api.run_event_route import RunEventRoute
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database, DatabaseSettings
from kora.db.tables import attempt, node_instance, run, usage_record
from kora.db.tokens import revoke_token
from kora.ir.json import JsonObject, parse_json_object
from kora.models.console import LOGIN_LINK_PATH
from kora.models.run_cancellation import CancelRunRequest
from kora.models.run_cost import RunCostTree
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.standalone.console import InstalledConsole
from tests.api.claim_support import admit_expiry_run, claim_api
from tests.api.deployment_cases import NAMESPACE, evaluator
from tests.api.run_read_support import (
    SOURCE_ROOT,
    VIEWER_CREDENTIAL,
    authorization,
    token,
)
from tests.api.support import RequestIds, api_capture, client_for, lifespan
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.api.test_run_cancellation import routes
from tests.api.test_run_events import DisconnectableEventPage
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.closing import ConnectionLedger
from tests.db.seed import START, Seeder
from tests.engine.approval_cost_support import (
    cost_attempt,
    cost_case,
    cost_usage,
    coverage,
    usage_values,
)
from tests.engine.claim_support import ClaimCase
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import LocalTeamAuthenticator, membership
from tests.support.parity import uncovered_operations

__all__ = ["api_capture", "claim_api", "evaluator"]

PATH = "/api/v1/namespaces/{ns}/runs/{run}/cost"


@pytest.mark.asyncio
async def test_cancellation_before_claim_settles_cost_across_restart(
    database: Database,
    claim_api: tuple[ClaimCase, AuthorityClock, ApiExchange],
) -> None:
    case, clock, worker_app = claim_api
    await admit_expiry_run(database, case, "1h")
    await token(database, case.binding.run.namespace_id)
    run_id = "run_" + case.binding.run.run_id

    def operator(store: Database) -> KoraClient:
        app = create_application(
            StaticTokenAuthenticator({}, store),
            worker_app.diagnostics,
            clock,
            RequestIds(),
            run_cancellation=routes(store, clock),
            run_cost=RunCostRoute(store, clock),
        )
        return KoraClient("http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app)

    async with operator(database) as client:
        before = (await client.get_run_cost(NAMESPACE, run_id)).response
        preview = (await client.preview_run_cancellation(NAMESPACE, run_id)).response

        await client.cancel_run(
            NAMESPACE, run_id, CancelRunRequest(revision=preview.revision)
        )
        after = (await client.get_run_cost(NAMESPACE, run_id)).response
    await database.close()
    reopened = Database(database.settings)
    try:
        async with operator(reopened) as client:
            restored = (await client.get_run_cost(NAMESPACE, run_id)).response
    finally:
        await reopened.close()

    (queued,) = before.nodes[0].attempts
    assert queued.status == "created"
    assert queued.unsettled
    assert after == restored
    (cancelled,) = restored.nodes[0].attempts
    assert cancelled.attempt_id == queued.attempt_id
    assert cancelled.status == "cancelled"
    assert not cancelled.unsettled
    assert cancelled.cost.usd_estimate == "0"
    assert cancelled.cost.completeness == "complete"


@pytest.mark.asyncio
async def test_cost_of_retry_and_discarded_alternative_after_restart(
    database_settings: DatabaseSettings, api_capture: Capture
) -> None:
    database = Database(database_settings)
    try:
        case = await cost_case(database, "default")
        foreign = await cost_case(database, "other")
        owner = await token(database, case.namespace_id)
        async with database.transaction() as writer:
            node, failed = await cost_attempt(
                writer, case, "solve[0]", status="failed", saved_coverage=coverage()
            )
            _, retry = await cost_attempt(
                writer,
                case,
                "solve[0]",
                saved_coverage=coverage(),
                number=2,
                node_id=node,
            )
            _, discarded = await cost_attempt(
                writer, case, "solve[1]", status="cancelled", saved_coverage=coverage()
            )
            await writer.execute(
                update(node_instance)
                .where(node_instance.c.id == node)
                .values(current_attempt_id=retry)
            )
            await writer.execute(
                update(attempt)
                .where(attempt.c.id == discarded)
                .values(cancel_cause="supersede")
            )
            await writer.execute(
                update(run).where(run.c.id == case.run_id).values(status="succeeded")
            )
            await cost_usage(writer, failed, "first", amount="0.25")
            await cost_usage(writer, retry, "first", amount="0.75")
            await writer.execute(
                update(usage_record)
                .where(usage_record.c.attempt_id == retry)
                .values(delta_of_session_totals=True)
            )
            await cost_usage(writer, retry, "second", amount="0.0000000001")
            await cost_usage(writer, discarded, "second", amount="0.2")
            _, other = await cost_attempt(
                writer, foreign, "other", saved_coverage=coverage()
            )
            await cost_usage(writer, other, "private-model", amount="99")
        expected = await case.calculate(database)
    finally:
        await database.close()
    restored = Database(database_settings)
    clock = AuthorityClock()
    app = create_application(
        StaticTokenAuthenticator({}, restored),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_cost=RunCostRoute(restored, clock),
    )
    framework = app.application
    assert isinstance(framework, FastAPI)
    run_id = "run_" + case.run_id
    path = PATH.format(ns="default", run=run_id)

    try:
        async with (
            running_app(app) as origin,
            httpx.AsyncClient(base_url=origin, trust_env=False) as client,
        ):
            env = {
                "KORA_URL": origin,
                "KORA_TOKEN": VIEWER_CREDENTIAL,
                "KORA_NAMESPACE": "default",
            }
            session = await start(
                {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
            )
            tool: JsonObject = {
                "name": "kora_cost",
                "arguments": {"namespace": "default", "run_id": run_id},
            }
            remote = await client.get(path, headers=authorization())
            cli = await kora(["cost", run_id, "--json"], env)
            human = await kora(["cost", run_id], env)
            mcp = await session.request("tools/call", tool)
            async with restored.transaction() as writer:
                await revoke_token(writer, owner)
            denied = await client.get(path, headers=authorization())
            refused = await kora(["cost", run_id, "--json"], env)
            error = await session.request("tools/call", tool)
            code, stderr = await session.close()
    finally:
        await restored.close()

    paths = cast("dict[str, object]", parse_json_object(framework.openapi())["paths"])
    assert PATH in paths
    assert uncovered_operations(paths, SOURCE_ROOT) == []
    assert remote.status_code == 200
    assert remote.headers["cache-control"] == "no-store"
    assert cli.code == human.code == code == 0
    assert (
        remote.json()
        == json.loads(cli.stdout)
        == cast("JsonObject", mcp["result"])["structuredContent"]
    )
    tree = RunCostTree.model_validate(remote.json())
    assert tree.cost == expected
    assert tree.cost.usd_estimate == "1.2000000001"
    assert tree.token_totals.model_dump(mode="json") == {
        "input_tokens": 12,
        "cached_input_tokens": 8,
        "cache_creation_tokens": 4,
        "output_tokens": 20,
        "reasoning_tokens": 16,
        "unknown_token_fields": [],
    }
    assert [row.usd_estimate for row in tree.cost.models] == ["1", "0.2000000001"]
    (group,) = tree.nodes
    assert group.node_path == "solve"
    assert group.cost == tree.cost
    assert [item.attempt_id for item in group.attempts] == [
        "att_" + key for key in (failed, retry, discarded)
    ]
    assert [item.status for item in group.attempts] == [
        "failed",
        "succeeded",
        "cancelled",
    ]
    assert [item.cost.usd_estimate for item in group.attempts] == [
        "0.25",
        "0.7500000001",
        "0.2",
    ]
    assert group.attempts[2].cancel_cause == "supersede"
    assert b"USD 1.2000000001" in human.stdout
    assert b"#1 failed" in human.stdout
    assert b"#2 succeeded" in human.stdout
    assert denied.headers["cache-control"] == "no-store"
    assert denied.status_code == 401
    assert refused.code == 1
    failure = cast("JsonObject", error["result"])
    assert failure["isError"] is True
    assert "API009" in str(failure["structuredContent"])
    assert json.loads(refused.stdout)["error"]["code"] == "API009"
    assert "first" not in str(failure["structuredContent"])
    assert "private" not in str(remote.content + stderr + cli.stderr)
    assert "must-not-be-read" not in str(api_capture.finish())


@pytest.mark.asyncio
async def test_cost_distinguishes_zero_subscription_missing_and_partial(
    database: Database, api_capture: Capture
) -> None:
    case = await cost_case(database, "default")
    await token(database, case.namespace_id)
    clock = AuthorityClock(START + timedelta(minutes=2))
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_cost=RunCostRoute(database, clock),
    )
    path = PATH.format(ns="default", run="run_" + case.run_id)

    async with client_for(app) as client:

        async def read() -> RunCostTree:
            response = await client.get(path, headers=authorization())
            assert response.status_code == 200
            return RunCostTree.model_validate(response.json())

        empty = await read()
        async with database.transaction() as writer:
            _, plan = await cost_attempt(
                writer, case, "plan", saved_coverage=coverage()
            )
            await cost_usage(writer, plan, "model", billing="subscription", amount=None)
            await writer.execute(
                update(usage_record).values(reported_usd=Decimal("999"))
            )
        subscription = await read()
        async with database.transaction() as writer:
            _, other = await cost_attempt(
                writer, case, "other", saved_coverage=coverage()
            )
            await cost_usage(writer, other, "unrated", amount=None)
            await writer.execute(
                update(usage_record)
                .where(usage_record.c.attempt_id == other)
                .values(
                    cached_input_tokens=0,
                    known_token_fields=["input_tokens", "output_tokens"],
                )
            )
            _, paid = await cost_attempt(
                writer, case, "paid", saved_coverage=coverage()
            )
            await cost_usage(writer, paid, "model", amount="0.3")
            await writer.execute(
                update(attempt)
                .where(attempt.c.id == paid)
                .values(recovery_required=True)
            )
        partial = await read()
        async with database.transaction() as writer:
            await cost_attempt(writer, case, "missing", status="failed")
        missing = await read()

    assert empty.cost.usd_estimate == "0"
    assert empty.cost.completeness == "complete"
    assert empty.nodes == ()
    assert empty.token_totals.unknown_token_fields == ()
    assert subscription.cost.pricing_status == "not_billable"
    assert (
        subscription.cost.usd_estimate is subscription.cost.known_usd_estimate is None
    )
    assert partial.cost.completeness == "partial"
    assert partial.cost.observed_at == START
    assert partial.cost.known_usd_estimate == "0.3"
    assert partial.cost.usd_estimate is None
    assert partial.cost.models[0].billing_classes == ("api_key", "subscription")
    assert partial.cost.models[1].pricing_status == "unpriced"
    assert partial.token_totals.cached_input_tokens == 4
    assert "cached_input_tokens" in partial.token_totals.unknown_token_fields
    assert missing.cost.completeness == "unavailable"
    assert missing.cost.missing_report_attempts == 1
    assert missing.cost.observed_at is None
    assert missing.cost.pricing_status == "partially_priced"
    assert missing.cost.known_usd_estimate == "0.3"
    assert missing.nodes[0].cost.models == ()
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_cost_checks_current_viewer_and_run_scope_on_both_routes(
    database: Database, api_capture: Capture
) -> None:
    case = await cost_case(database, "default")
    other = await cost_case(database, "other")
    await token(database, case.namespace_id)
    await token(database, case.namespace_id, "worker", kind="service")
    async with database.transaction() as writer:
        _, key = await cost_attempt(writer, case, "model", saved_coverage=coverage())
        await cost_usage(writer, key, "retained-model")
    authentication = LocalTeamAuthenticator(database)
    grants = (membership(other.namespace_id, viewer=True),)
    authentication.memberships["saved-actor"] = (
        *grants,
        membership(case.namespace_id, viewer=True),
    )
    clock = AuthorityClock()
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
    app = create_application(
        authentication,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
        run_cost=RunCostRoute(database, clock),
        console=console.routes(database, clock, authentication),
    )
    run_id = "run_" + case.run_id
    path = PATH.format(ns="default", run=run_id)
    session = "/console" + path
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
        login = await browser.get(link.json()["url"], headers=REDEMPTION)
        assert login.status_code == 303

        saved = await browser.get(path, headers=authorization())
        history = await browser.get(session, headers=SAME_ORIGIN)
        worker = await browser.get(path, headers=authorization("worker"))
        outside = await browser.get(
            PATH.format(ns="other", run=run_id), headers=authorization()
        )
        malformed = await browser.get(path + "?price=0", headers=authorization())
        mixed = await browser.get(session, headers={**SAME_ORIGIN, **authorization()})
        authentication.memberships["saved-actor"] = (
            *grants,
            membership(case.namespace_id, operator=True, transcripts=True),
        )
        denied = await browser.get(path, headers=authorization())
        stale = await browser.get(session, headers=SAME_ORIGIN)

    assert saved.status_code == history.status_code == 200
    assert saved.json() == history.json()
    assert (
        history.headers["cache-control"] == stale.headers["cache-control"] == "no-store"
    )
    assert outside.status_code == 404
    assert malformed.status_code == 422
    assert worker.status_code in (401, 403)
    assert denied.status_code == stale.status_code == 403
    assert mixed.status_code == 403
    assert all(
        "retained-model" not in item.text
        for item in (denied, stale, outside, worker, mixed)
    )
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["legacy", "large", "future"])
async def test_cost_refuses_unrepresentable_history_without_truncating(
    database: Database, api_capture: Capture, failure: str
) -> None:
    case = await cost_case(database, "default")
    await token(database, case.namespace_id)
    async with database.transaction() as writer:
        _, key = await cost_attempt(writer, case, "model", saved_coverage=coverage())
        if failure == "legacy":
            await Seeder(writer).usage(key, "private-legacy", Decimal("4"))
        elif failure == "future":
            await cost_usage(
                writer, key, "private-future", at=START + timedelta(seconds=1)
            )
        else:
            seed = Seeder(writer)
            for i in range(12):
                _, key = await cost_attempt(
                    writer, case, f"step{i}", saved_coverage=coverage()
                )
                rows = [
                    usage_values(seed, key, f"private-{i}-{j}" + "x" * 230)
                    for j in range(64)
                ]
                await writer.execute(insert(usage_record), rows)
    clock = AuthorityClock()
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_cost=RunCostRoute(database, clock),
    )
    path = PATH.format(ns="default", run="run_" + case.run_id)

    async with client_for(app) as client:
        result = await client.get(path, headers=authorization())

    if failure == "large":
        assert result.status_code == 409
        assert (
            result.json()["error"]["details"]["reason"] == "read_projection_too_large"
        )
    else:
        assert result.status_code == 500
    assert result.headers["cache-control"] == "no-store"
    assert set(result.json()) == {"error"}
    assert "private-" not in result.text + str(api_capture.finish())
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_cost_disconnect_releases_snapshot(
    database: Database, api_capture: Capture
) -> None:
    case = await cost_case(database, "default")
    await token(database, case.namespace_id)
    clock = AuthorityClock()
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_cost=RunCostRoute(database, clock),
    )
    call = DisconnectableEventPage(
        PATH.format(ns="default", run="run_" + case.run_id),
        headers=[(b"authorization", authorization()["Authorization"].encode())],
    )
    engine = database.reader_engine.sync_engine
    ledger = ConnectionLedger(database)

    def disconnect(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if "JOIN usage_record" in statement:
            call.dropped.set()

    event.listen(engine, "before_cursor_execute", disconnect)
    try:
        await call.run(app)
    finally:
        event.remove(engine, "before_cursor_execute", disconnect)

    assert call.status == 503
    assert ledger.outstanding == database.units_in_flight() == 0
