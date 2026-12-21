import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import event, select, update
from sqlalchemy.util import await_

from kora.api.application import create_application
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.weekly import WeeklyRunner
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import namespace, trigger_binding
from kora.db.tokens import revoke_token
from kora.ir.json import JsonObject, parse_json_object
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.run_read_support import authorization, token
from tests.api.support import RequestIds, api_capture, client_for, deployment_services
from tests.api.test_launchable_graphs import publish
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.closing import ConnectionLedger
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import start_rows
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock, seed_case

__all__ = ["api_capture", "preparer"]
PATH = "/api/v1/namespaces/default/graphs/report/triggers"
SET = PATH + "/weekly"
DUE = datetime(2026, 12, 18, 6, tzinfo=UTC)
PRIVATE = "private-weekly-input"
CREDENTIAL = "private-authentication-credential-default"


def schedule(version: str) -> JsonObject:
    return {
        "graph_version": version,
        "params": {"name": PRIVATE},
        "day": "fri",
        "time": "09:00",
        "timezone": "Europe/Moscow",
    }


@pytest.mark.asyncio
async def test_schedule_help_lists_required_set_options() -> None:
    arguments = ["schedule", "--help"]

    result = await kora(arguments, {})

    assert result.code == 0
    assert b"set requires --graph-version, --day, --time and --timezone" in b" ".join(
        result.stdout.split()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "missing"),
    [
        ([], "--graph-version, --day, --time, --timezone"),
        (["--day", "fri", "--timezone", PRIVATE], "--graph-version, --time"),
        (["--graph-version", PRIVATE, "--day", "fri", "--time", "09:00"], "--timezone"),
    ],
)
async def test_schedule_set_names_only_missing_options(
    options: list[str], missing: str
) -> None:
    arguments = ["schedule", "set", PRIVATE, "--json", *options]

    result = await kora(arguments, {})

    assert result.code == 2
    assert result.stdout == b""
    assert result.stderr == f"kora: schedule set requires {missing}\n".encode()


@pytest.mark.asyncio
async def test_lossy_parameters_cannot_create_or_replace_weekly_inputs(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    await seed_case(database, "default")
    clock = AuthorityClock(DUE - timedelta(minutes=1))
    services = deployment_services(database, preparer, HARNESS)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        services,
    )
    async with KoraClient("http://127.0.0.1", CREDENTIAL, asgi_app=app) as client:
        version = await publish(client)
    headers = authorization(CREDENTIAL)
    settings = schedule(version)
    settings["params"] = {"name": PRIVATE, "count": 9007199254740993}
    lossy = json.dumps(settings).replace("9007199254740993", "9007199254740992.5")

    async with client_for(app) as http:
        refused = await http.put(SET, headers=headers, content=lossy)
        empty = await http.get(PATH, headers=headers)
        accepted = await http.put(SET, headers=headers, json=settings)
        replacement = await http.put(SET, headers=headers, content=lossy)
        clock.moment = DUE
        fired = await WeeklyRunner(services, clock).tick()
        rows = await start_rows(database)

    for response in (refused, replacement):
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "API003"
        assert response.json()["error"]["details"] == {
            "field_path": "params.count",
            "rule": "number_precision",
            "expected": "number preserving integer precision",
        }
        assert "9007199254740992.5" not in response.text
    assert empty.json() == {"items": []}
    assert accepted.status_code == 200
    assert fired
    [inputs] = rows["run_inputs"]
    assert (
        inputs["params"] == b'{"count":9007199254740993,"name":"private-weekly-input"}'
    )


@pytest.mark.asyncio
async def test_editing_a_paused_schedule_waits_for_resume_to_use_new_settings(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    await seed_case(database, "default")
    clock = AuthorityClock(DUE - timedelta(minutes=1))
    services = deployment_services(database, preparer, HARNESS)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        services,
    )
    async with KoraClient("http://127.0.0.1", CREDENTIAL, asgi_app=app) as client:
        original = await publish(client)
        updated = await publish(client, revision=2)
    settings = {
        "graph_version": updated,
        "day": "sat",
        "time": "09:15",
        "timezone": "Europe/Paris",
    }
    replacement = {**settings, "params": {"name": "revised"}}
    runner = WeeklyRunner(services, clock)
    async with client_for(app) as http:
        http.headers.update(authorization(CREDENTIAL))

        created = await http.put(SET, json=schedule(original))
        paused = await http.post(SET + "/pause")
        edited = await http.put(SET, json=replacement)
        async with database.read_transaction() as reader:
            revision = await reader.scalar(select(trigger_binding.c.binding_revision))
        clock.moment = datetime(2026, 12, 19, 8, 15, tzinfo=UTC)
        fired_while_paused = await runner.tick()
        shown = await http.get(PATH)
        before = await start_rows(database)
        resumed = await http.post(SET + "/resume")
        clock.moment += timedelta(weeks=1)
        fired = await runner.tick()
        after = await start_rows(database)

    for response in (created, paused, edited, shown, resumed):
        assert response.status_code == 200, response.text
    [active] = created.json()["items"]
    assert active["paused"] is False
    assert active["next_fire_at"] == "2026-12-18T06:00:00.000000Z"
    [stopped] = paused.json()["items"]
    assert stopped["paused"] is True
    assert stopped["next_fire_at"] is None
    assert revision == 3
    assert edited.json() == shown.json() == {"items": [{**stopped, **settings}]}
    assert not fired_while_paused
    assert before["run"] == []
    [active_again] = resumed.json()["items"]
    assert active_again["paused"] is False
    assert active_again["next_fire_at"] == "2026-12-26T08:15:00.000000Z"
    assert fired
    [saved] = after["run"]
    [inputs] = after["run_inputs"]
    assert saved["graph_version_id"] == updated[3:]
    assert inputs["params"] == b'{"name":"revised"}'


@pytest.mark.asyncio
async def test_schedule_pins_input_and_version_and_restarts_once(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    await seed_case(database, "default")
    clock = AuthorityClock(DUE - timedelta(minutes=1))
    services = deployment_services(database, preparer, HARNESS)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        services,
    )
    async with KoraClient("http://127.0.0.1", CREDENTIAL, asgi_app=app) as client:
        version = await publish(client)
        await publish(client, revision=2)
    headers = authorization(CREDENTIAL)
    runner = WeeklyRunner(services, clock)
    async with client_for(app) as http:
        configured = await http.put(SET, headers=headers, json=schedule(version))
        assert configured.status_code == 200, configured.text

        early = await runner.tick()
        clock.moment = DUE
        fired = await asyncio.gather(
            runner.tick(), WeeklyRunner(services, clock).tick()
        )
        replay = await WeeklyRunner(services, clock).tick()
        shown = await http.get(PATH, headers=headers)
        rows = await start_rows(database)

    assert not early
    assert sum(fired) == 1
    assert not replay
    assert (
        configured.json()["items"][0]["next_fire_at"] == "2026-12-18T06:00:00.000000Z"
    )
    [saved] = rows["run"]
    [receipt] = rows["receipt"]
    [inputs] = rows["run_inputs"]
    assert inputs["params"] == b'{"name":"private-weekly-input"}'
    assert saved["graph_version_id"] == version[3:]
    assert (
        parse_json_object(saved["trigger"])["kind"]
        == parse_json_object(receipt["start_outcome"])["kind"]
        == "cron"
    )
    assert saved["idempotency_key"] == receipt["idempotency_key"]
    assert shown.status_code == 200, shown.text
    [view] = shown.json()["items"]
    assert view["last"]["run_id"] == "run_" + str(saved["id"])
    assert view["last"]["outcome"] == "accepted"
    assert view["next_fire_at"] == "2026-12-25T06:00:00.000000Z"
    assert PRIVATE not in configured.text + shown.text + str(api_capture.finish())
    assert database.units_in_flight() == 0
    assert not preparer.busy


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["deadline", "forbidden", "run_backlog_full"])
async def test_schedule_consumes_rejections_once(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture, reason: str
) -> None:
    identity = await seed_case(database, "default")
    namespace_id = identity.principal.namespaces[0].namespace_id
    await token(database, namespace_id)
    clock = AuthorityClock(DUE - timedelta(minutes=1))
    services = deployment_services(database, preparer, HARNESS)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        services,
    )
    async with KoraClient("http://127.0.0.1", CREDENTIAL, asgi_app=app) as client:
        version = await publish(client)
    headers = authorization(CREDENTIAL)
    async with client_for(app) as http:
        response = await http.put(SET, headers=headers, json=schedule(version))
        assert response.status_code == 200
        if reason == "run_backlog_full":
            manual = await http.post(
                PATH.removesuffix("/triggers") + "/runs",
                headers=headers,
                json={"params": {"name": "occupied"}},
            )
            assert manual.status_code == 201
            async with database.transaction() as writer:
                await writer.execute(
                    update(namespace).values(
                        policy={"concurrency": {"max_pending_runs": 1}}
                    )
                )
        if reason == "forbidden":
            async with database.transaction() as writer:
                await revoke_token(writer, identity.principal.token_id)
        before = await start_rows(database)

        clock.moment = DUE + (
            timedelta(minutes=5) if reason == "deadline" else timedelta()
        )
        fired = await WeeklyRunner(services, clock).tick()
        replay = await WeeklyRunner(services, clock).tick()
        shown = await http.get(PATH, headers=authorization())
        denied = await http.post(SET + "/pause", headers=authorization())
        after = await start_rows(database)

    assert fired
    assert not replay
    assert shown.status_code == 200
    assert denied.status_code == 403
    assert before["run"] == after["run"]
    assert before["receipt"] == after["receipt"]
    last = shown.json()["items"][0]["last"]
    assert (last["outcome"], last["reason"], last["run_id"]) == (
        "rejected",
        reason,
        None,
    )
    if reason == "run_backlog_full":
        assert last["limit"] == last["used"] == 1
    assert PRIVATE not in shown.text


@pytest.mark.asyncio
async def test_schedule_operations_match_over_http_cli_and_operating_mcp(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    await seed_case(database, "default")
    clock = AuthorityClock(DUE - timedelta(minutes=1))
    services = deployment_services(database, preparer, HARNESS)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        services,
    )
    async with KoraClient("http://127.0.0.1", CREDENTIAL, asgi_app=app) as client:
        version = await publish(client)
    async with (
        running_app(app) as origin,
        httpx.AsyncClient(
            base_url=origin, headers=authorization(CREDENTIAL), trust_env=False
        ) as http,
    ):
        env = {
            "KORA_URL": origin,
            "KORA_TOKEN": CREDENTIAL,
            "KORA_NAMESPACE": "default",
        }
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": CREDENTIAL}, "operating"
        )
        arguments = [
            "--day",
            "fri",
            "--time",
            "09:00",
            "--timezone",
            "Europe/Moscow",
            "--graph-version",
            version,
            "--param",
            f"name={json.dumps(PRIVATE)}",
        ]
        records: list[tuple[object, object, object]] = []

        try:
            for action, method, path in (
                ("set", "PUT", SET),
                ("show", "GET", PATH),
                ("pause", "POST", SET + "/pause"),
                ("resume", "POST", SET + "/resume"),
            ):
                body = schedule(version) if action == "set" else {}
                reply = await http.request(method, path, json=body or None)
                cli = await kora(
                    [
                        "schedule",
                        action,
                        "report",
                        "--json",
                        *(arguments if body else []),
                    ],
                    env,
                )
                mcp = await session.request(
                    "tools/call",
                    {
                        "name": "kora_schedule",
                        "arguments": {
                            "namespace": "default",
                            "graph": "report",
                            "action": action,
                            **body,
                        },
                    },
                )
                assert reply.status_code == 200, reply.text
                assert cli.code == 0, cli.stderr
                assert reply.headers["cache-control"] == "no-store"
                records.append(
                    (
                        reply.json(),
                        json.loads(cli.stdout),
                        child(mcp, "result", "structuredContent"),
                    )
                )
                if action == "pause":
                    clock.moment = DUE
                    assert not await WeeklyRunner(services, clock).tick()
            invalid = [
                await http.put(SET, json={**schedule(version), "timezone": zone})
                for zone in ("../etc", "Unknown/Zone", "", "z" * 129)
            ]
            bad_input = await http.put(SET, json={**schedule(version), "params": {}})
            shown = await http.get(PATH)
        finally:
            code, stderr = await session.close()

    assert code == 0
    assert PRIVATE.encode() not in stderr
    assert all(api == cli == tool for api, cli, tool in records)
    assert bad_input.status_code == 422
    for response in invalid:
        assert response.status_code == 422
        assert response.json()["error"]["details"] == {
            "field_path": "timezone",
            "rule": "invalid_timezone",
            "expected": "valid IANA timezone",
        }
        assert "../etc" not in response.text
        assert "Unknown/Zone" not in response.text
    assert shown.json()["items"][0]["next_fire_at"] == "2026-12-25T06:00:00.000000Z"
    assert PRIVATE not in str(records)
    assert not (await start_rows(database))["run"]


@pytest.mark.asyncio
async def test_schedule_deadline_at_commit_rolls_back_the_whole_occurrence(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    await seed_case(database, "default")
    clock = AuthorityClock(DUE - timedelta(minutes=1))
    services = deployment_services(database, preparer, HARNESS)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        services,
    )

    def expire(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.startswith("INSERT INTO event "):
            clock.moment = DUE + timedelta(minutes=5)

    headers = authorization(CREDENTIAL)
    async with KoraClient("http://127.0.0.1", CREDENTIAL, asgi_app=app) as client:
        version = await publish(client)
    async with client_for(app) as http:
        configured = await http.put(SET, headers=headers, json=schedule(version))
        before = await start_rows(database)
        clock.moment = DUE
        engine = database.writer_engine.sync_engine
        event.listen(engine, "after_cursor_execute", expire)

        try:
            committed = await WeeklyRunner(services, clock).tick()
        finally:
            event.remove(engine, "after_cursor_execute", expire)
        after = await start_rows(database)
        unchanged = await http.get(PATH, headers=headers)
        rejected = await WeeklyRunner(services, clock).tick()
        shown = await http.get(PATH, headers=headers)

    assert not committed
    assert after == before
    assert unchanged.json() == configured.json()
    assert rejected
    assert shown.json()["items"][0]["last"]["reason"] == "deadline"
    assert not (await start_rows(database))["receipt"]
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_interrupted_sweep_releases_reader_and_preserves_the_occurrence(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    await seed_case(database, "default")
    clock = AuthorityClock(DUE - timedelta(minutes=1))
    services = deployment_services(database, preparer, HARNESS)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        services,
    )
    async with KoraClient("http://127.0.0.1", CREDENTIAL, asgi_app=app) as client:
        version = await publish(client)
    headers = authorization(CREDENTIAL)
    async with client_for(app) as http:
        configured = await http.put(SET, headers=headers, json=schedule(version))
        assert configured.status_code == 200
    ledger = ConnectionLedger(database)
    engine = database.reader_engine.sync_engine
    entered, release = asyncio.Event(), asyncio.Event()

    def hold(connection: object, cursor: object, statement: str, *args: object) -> None:
        if preparer.busy and "graph_version_read_admission" in statement:
            entered.set()
            await_(release.wait())

    clock.moment = DUE
    before = await start_rows(database)
    event.listen(engine, "before_cursor_execute", hold)
    try:
        task = asyncio.create_task(WeeklyRunner(services, clock).tick())
        await asyncio.wait_for(entered.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", hold)
    after = await start_rows(database)
    recovered = await WeeklyRunner(services, clock).tick()

    assert after == before
    assert recovered
    assert len((await start_rows(database))["run"]) == 1
    assert ledger.outstanding == database.units_in_flight() == 0
    assert not preparer.busy


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_delayed_request_rechecks_access_before_reading_private_state(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture, method: str
) -> None:
    identity = await seed_case(database, "default")
    clock = AuthorityClock(DUE - timedelta(minutes=1))
    services = deployment_services(database, preparer, HARNESS)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        services,
    )
    async with KoraClient("http://127.0.0.1", CREDENTIAL, asgi_app=app) as client:
        version = await publish(client)
    headers = authorization(CREDENTIAL)

    async def delayed_body() -> AsyncIterator[bytes]:
        async with database.transaction() as writer:
            await revoke_token(writer, identity.principal.token_id)
        clock.moment = DUE
        assert await WeeklyRunner(services, clock).tick()
        if method == "PUT":
            yield json.dumps({**schedule(version), "params": {}}).encode()
        else:
            yield b""

    async with client_for(app) as http:
        configured = await http.put(SET, headers=headers, json=schedule(version))

        delayed = await http.request(
            method,
            SET if method == "PUT" else PATH,
            headers=headers,
            content=delayed_body(),
        )

    assert configured.status_code == 200
    assert delayed.status_code == 401
    assert "items" not in delayed.json()
    assert version not in delayed.text
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_manual_and_scheduled_starts_share_receipt_read_capacity(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    await seed_case(database, "default")
    clock = AuthorityClock(DUE - timedelta(minutes=1))
    services = deployment_services(database, preparer, HARNESS)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        services,
    )
    async with KoraClient("http://127.0.0.1", CREDENTIAL, asgi_app=app) as client:
        version = await publish(client)
    headers = authorization(CREDENTIAL)
    async with client_for(app) as http:
        configured = await http.put(SET, headers=headers, json=schedule(version))
        assert configured.status_code == 200
        clock.moment = DUE

        with ExitStack() as held:
            for _ in range(database.snapshot_capacity):
                assert held.enter_context(
                    services.reads.reserve(database.snapshot_capacity)
                )
            setting = await http.put(SET, headers=headers, json=schedule(version))
            manual = await http.post(
                PATH.removesuffix("/triggers") + "/runs",
                headers=headers,
                json={"params": {"name": PRIVATE}},
            )
            deferred = await WeeklyRunner(services, clock).tick()
            shown = await http.get(PATH, headers=headers)
        retried = await WeeklyRunner(services, clock).tick()

    assert setting.status_code == manual.status_code == 503
    assert not deferred
    assert configured.json() == shown.json()
    assert retried
    assert len((await start_rows(database))["run"]) == 1
    assert database.units_in_flight() == 0
