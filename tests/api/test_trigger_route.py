import asyncio
import json
from collections import Counter
from hashlib import sha256

import httpx
import pytest
from sqlalchemy import event, insert, update
from sqlalchemy.util import await_

from kora.api.application import create_application
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.cel_eval.thread import Evaluator
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.known_run_observation import read_known_run_usage
from kora.db.tables import api_token, graph_version, namespace
from kora.ir.agent_secrets import NamespaceSecretPolicy
from kora.ir.json import JsonObject, parse_json_object
from kora.models.errors import ApiErrorEnvelope, ValidationDetails
from kora.models.graphs import OpaqueObject
from kora.models.runs import AcceptedRun, SkippedRun, TriggerRequest
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.authentication import Principal
from tests.api.deployment_cases import (
    ALLOW_AGENT_SECRETS,
    DEFAULT_POLICY,
    GRAPH,
    HARNESS,
    NAMESPACE,
    evaluator,
    preparer,
    publish,
    save_secret_policy,
    skeleton_ir,
    with_agent_secret,
)
from tests.api.support import (
    RequestIds,
    api_capture,
    application,
    client_for,
    deployment_services,
)
from tests.api.test_errors import INPUT_POISON, KEY_POISON, POISON
from tests.api.test_run_cancellation import routes as cancellation_routes
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.closing import CONDITION_DEADLINE_SECONDS
from tests.db.seed import Seeder
from tests.db.test_graph_physical_work import snapshot
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import prepare_legacy_approval, prepared_once, start_rows
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock, seed_case

__all__ = ["api_capture", "evaluator", "preparer"]

VERSIONS = f"/api/v1/namespaces/{NAMESPACE}/graphs/{GRAPH}/versions"
RUNS = f"/api/v1/namespaces/{NAMESPACE}/graphs/{GRAPH}/runs"
SERVICE_CREDENTIAL = "private-trigger-service-credential"


def error_of(response: httpx.Response) -> ApiErrorEnvelope:
    return ApiErrorEnvelope.model_validate(response.json())


def keyed(headers: dict[str, str], key: str) -> dict[str, str]:
    return headers | {"Idempotency-Key": key}


async def user(database: Database) -> tuple[dict[str, str], str]:
    case = await seed_case(database, NAMESPACE)
    return (
        {"Authorization": str(case.request.authorization)},
        case.principal.namespaces[0].namespace_id,
    )


async def service_headers(database: Database, namespace_id: str) -> dict[str, str]:
    async with database.transaction() as connection:
        seed = Seeder(connection)
        principal = Principal.model_validate(
            {
                "token_id": seed.new_id(),
                "kind": "service",
                "owner": "private-trigger-service-owner",
                "namespaces": [{"namespace_id": namespace_id, "transcripts": False}],
                "approve": False,
                "platform": False,
                "runtime": "local",
            }
        )
        await connection.execute(
            insert(api_token).values(
                id=principal.token_id,
                digest=sha256(SERVICE_CREDENTIAL.encode()).hexdigest(),
                expires_at=None,
                **{
                    key: value
                    for key, value in principal.model_dump(mode="json").items()
                    if key != "token_id"
                },
                **seed.stamps(),
            )
        )
    return {"Authorization": "Bearer " + SERVICE_CREDENTIAL}


async def deployed(
    database: Database,
    evaluator: Evaluator,
    namespace_id: str,
    ir: JsonObject | None = None,
    policy: NamespaceSecretPolicy = DEFAULT_POLICY,
) -> str:
    published = await publish(
        database,
        await prepared_once(evaluator, ir, policy),
        namespace_id,
        IdentifierGenerator(AuthorityClock().now).new(),
    )
    return "gv_" + published.graph_version_id


def with_overlap(overlap: str) -> JsonObject:
    ir = skeleton_ir()
    child(ir, "graph")["overlap"] = overlap
    return ir


async def empty(database: Database) -> bool:
    return all(not table for table in (await start_rows(database)).values())


@pytest.mark.asyncio
async def test_trigger_openapi_describes_optional_replay_key(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    headers, _ = await user(database)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    path = "/api/v1/namespaces/{ns}/graphs/{graph}/runs"

    async with client_for(app) as client:
        response = await client.get("/api/v1/openapi.json", headers=headers)

    assert response.status_code == 200
    document = parse_json_object(response.json())
    assert child(document, "components", "securitySchemes", "BearerAuth") == {
        "type": "http",
        "scheme": "bearer",
    }
    paths = child(document, "paths")
    assert "security" not in child(paths, "/healthz", "get")
    assert "HTTPValidationError" not in child(document, "components", "schemas")
    for route, verbs in paths.items():
        if not route.startswith("/api/v1/"):
            continue
        assert isinstance(verbs, dict)
        for action in verbs.values():
            assert isinstance(action, dict)
            assert action["security"] == [{"BearerAuth": []}]
            assert child(
                action, "responses", "422", "content", "application/json", "schema"
            ) == {"$ref": "#/components/schemas/ApiErrorEnvelope"}
    operation = child(paths, path, "post")
    for status in ("409", "503"):
        assert child(
            operation, "responses", status, "content", "application/json", "schema"
        ) == {"$ref": "#/components/schemas/ApiErrorEnvelope"}
    parameters = operation["parameters"]
    assert isinstance(parameters, list)
    [key] = [
        item
        for item in parameters
        if isinstance(item, dict) and item.get("name") == "Idempotency-Key"
    ]
    assert key["in"] == "header"
    assert key["required"] is False
    assert key["schema"] == {
        "type": "string",
        "minLength": 1,
        "maxLength": 255,
        "pattern": "^[!-~]+$",
    }
    assert "replay" in str(key["description"]).lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [False, True])
async def test_concurrent_triggers_share_one_receipt(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    mismatch: bool,
) -> None:
    headers, namespace_id = await user(database)
    await deployed(database, evaluator, namespace_id)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    together = asyncio.Barrier(2)

    async def post(client: httpx.AsyncClient, allow: bool) -> httpx.Response:
        await together.wait()
        return await client.post(
            RUNS,
            json={"params": {}, "allow_unenforced_secrets": allow},
            headers=keyed(headers, "shared"),
        )

    async with client_for(app) as client:
        pair = await asyncio.gather(post(client, False), post(client, mismatch))
    rows = await start_rows(database)

    assert sorted(response.status_code for response in pair) == (
        [201, 409] if mismatch else [200, 201]
    )
    created, duplicate = sorted(pair, key=lambda response: response.status_code != 201)
    assert len(rows["run"]) == len(rows["receipt"]) == 1
    if mismatch:
        assert error_of(duplicate).error.code == "API004"
    else:
        assert duplicate.json() == created.json()
        assert created.json()["run_id"] == f"run_{rows['run'][0]['id']}"
    assert not preparer.busy


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["replay", "mismatch", "retired_fixture"])
async def test_concurrent_trigger_rechecks_receipt_after_default_change(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    scenario: str,
) -> None:
    headers, namespace_id = await user(database)
    target = await deployed(database, evaluator, namespace_id)
    strict = skeleton_ir()
    child(strict, "graph")["params"] = {"type": "object", "required": ["title"]}
    old = await deployed(database, evaluator, namespace_id, strict)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    shared = keyed(headers, "shared")
    reading, resume = asyncio.Event(), asyncio.Event()
    engine = database.reader_engine.sync_engine

    def pause_first_read(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if not reading.is_set() and statement.startswith(
            "SELECT inbound_event.start_outcome"
        ):
            reading.set()
            await_(resume.wait())

    event.listen(engine, "after_cursor_execute", pause_first_read)
    try:
        async with client_for(app) as client, asyncio.TaskGroup() as tasks:
            delayed = tasks.create_task(
                client.post(RUNS, json={"params": {}}, headers=shared)
            )
            await asyncio.wait_for(reading.wait(), CONDITION_DEADLINE_SECONDS)
            switched = await client.put(
                f"/api/v1/namespaces/{NAMESPACE}/graphs/{GRAPH}/default-version",
                json={"graph_version": target, "expected_graph_version": old},
                headers=headers,
            )
            if scenario == "retired_fixture":
                async with database.transaction() as writer:
                    await writer.execute(
                        update(graph_version)
                        .where(graph_version.c.id == old.removeprefix("gv_"))
                        .values(status="retired")
                    )
            winner = await client.post(
                RUNS,
                json={"params": {}, "allow_unenforced_secrets": scenario == "mismatch"},
                headers=shared,
            )
            resume.set()
    finally:
        event.remove(engine, "after_cursor_execute", pause_first_read)
    replay = delayed.result()
    rows = await start_rows(database)

    assert switched.status_code == 200
    assert winner.status_code == 201
    assert AcceptedRun.model_validate(winner.json()).graph_version_id == target
    if scenario == "mismatch":
        assert (replay.status_code, error_of(replay).error.code) == (409, "API004")
    else:
        assert replay.status_code == 200
        assert replay.content == winner.content
    assert len(rows["run"]) == len(rows["receipt"]) == 1
    assert not preparer.busy


@pytest.mark.asyncio
async def test_trigger_route_accepts_and_replays(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )

    async with client_for(app) as client:
        version = await deployed(database, evaluator, namespace_id)
        first = await client.post(
            RUNS, json={"params": {}}, headers=keyed(headers, "k1")
        )
        again = await client.post(
            RUNS, json={"params": {}}, headers=keyed(headers, "k1")
        )
        changed = await client.post(
            RUNS,
            json={"params": {}, "allow_unenforced_secrets": True},
            headers=keyed(headers, "k1"),
        )
        unkeyed = await client.post(RUNS, json={"params": {}}, headers=headers)

    accepted = AcceptedRun.model_validate(first.json())
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    assert accepted.graph_version_id == version
    assert (changed.status_code, error_of(changed).error.code) == (409, "API004")
    assert unkeyed.status_code == 201
    assert AcceptedRun.model_validate(unkeyed.json()).run_id != accepted.run_id
    records = [
        record
        for record in api_capture.finish()
        if record["event"] == "api.request.completed"
        and record["route"] == "/api/v1/namespaces/{ns}/graphs/{graph}/runs"
    ]
    assert len(records) == 4
    rendered = json.dumps(records)
    assert all(
        private not in rendered
        for private in (NAMESPACE, accepted.run_id, "k1", headers["Authorization"])
    )


@pytest.mark.asyncio
async def test_trigger_route_replays_before_cli_approval_installation_check(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    version = await deployed(database, evaluator, namespace_id)
    legacy = await prepare_legacy_approval(evaluator, {"config": {"binds": {}}})
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    body: JsonObject = {"params": {}}
    saved_key = keyed(headers, "saved")
    async with (
        running_app(app) as origin,
        httpx.AsyncClient(base_url=origin, trust_env=False) as client,
    ):
        original = await client.post(RUNS, json=body, headers=saved_key)
        newer = await publish(
            database,
            legacy,
            namespace_id,
            IdentifierGenerator(AuthorityClock().now).new(),
        )
        before = await start_rows(database)

        refused = await client.post(RUNS, json=body, headers=keyed(headers, "fresh"))
        after_refusal = await start_rows(database)
        replayed = await client.post(RUNS, json=body, headers=saved_key)
        after_replay = await start_rows(database)
        mismatch = await client.post(
            RUNS,
            json=body | {"allow_unenforced_secrets": True},
            headers=saved_key,
        )
        after_mismatch = await start_rows(database)

    assert original.status_code == 201
    assert AcceptedRun.model_validate(original.json()).graph_version_id == version
    assert "gv_" + newer.graph_version_id != version
    assert all(len(rows) == 1 for rows in before.values())
    refusal = error_of(refused).error
    assert (refused.status_code, refusal.code) == (422, "API003")
    assert isinstance(refusal.details, ValidationDetails)
    assert refusal.details.errors_omitted == 0
    assert [(finding.code, finding.path) for finding in refusal.details.errors] == [
        ("IR028", ("graph", "nodes", "approve", "config", "binds"))
    ]
    assert replayed.status_code == 200
    assert replayed.json() == original.json()
    assert (mismatch.status_code, error_of(mismatch).error.code) == (409, "API004")
    assert before == after_refusal == after_replay == after_mismatch


@pytest.mark.asyncio
async def test_trigger_route_skips_on_overlap(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    await deployed(database, evaluator, namespace_id, with_overlap("skip"))
    token = headers["Authorization"].removeprefix("Bearer ")
    request = TriggerRequest(params=OpaqueObject())

    async with (
        client_for(app) as client,
        KoraClient("http://127.0.0.1", token, asgi_app=app) as operator,
    ):
        first = await client.post(
            RUNS, json={"params": {}}, headers=keyed(headers, "k1")
        )
        skipped = await client.post(
            RUNS, json={"params": {}}, headers=keyed(headers, "k2")
        )
        replay = await operator.trigger(NAMESPACE, GRAPH, request, "k1")
        overlap = await operator.trigger(NAMESPACE, GRAPH, request, "k3")

    assert first.status_code == 201
    assert skipped.status_code == 200
    assert replay.replayed
    assert replay.document == first.json()
    assert not overlap.replayed
    assert overlap.document == skipped.json()
    assert SkippedRun.model_validate(skipped.json()) == SkippedRun(
        outcome="skipped", reason="overlap", run_id=None
    )


@pytest.mark.asyncio
async def test_skipped_trigger_replays_after_cancellation_and_default_change(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    version = await deployed(database, evaluator, namespace_id, with_overlap("skip"))
    updated = with_overlap("skip")
    child(updated, "graph", "nodes", "agent", "config")["prompt"] = "List changes."
    clock = AuthorityClock()
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
        run_cancellation=cancellation_routes(database, clock),
    )

    def keys(rows: list[dict[str, object]]) -> Counter[object]:
        return Counter(row["idempotency_key"] for row in rows)

    async with client_for(app) as client:

        async def trigger(key: str) -> httpx.Response:
            return await client.post(
                RUNS, json={"params": {}}, headers=keyed(headers, key)
            )

        first = await trigger("k1")
        skipped = await trigger("k2")
        pending = await start_rows(database)
        accepted = AcceptedRun.model_validate(first.json())
        cancel = f"/api/v1/namespaces/{NAMESPACE}/runs/{accepted.run_id}/cancel"
        preview = await client.get(cancel + "-preview", headers=headers)
        cancelled = await client.post(
            cancel, json={"revision": preview.json()["revision"]}, headers=headers
        )
        latest = await deployed(database, evaluator, namespace_id, updated)
        before = await start_rows(database)
        replay = await trigger("k2")
        after = await start_rows(database)
        fresh = await trigger("k3")
        repeated = await trigger("k3")
    final = await start_rows(database)

    assert first.status_code == 201
    assert accepted.graph_version_id == version != latest
    assert skipped.status_code == replay.status_code == 200
    assert skipped.json() == {"outcome": "skipped", "reason": "overlap", "run_id": None}
    assert replay.content == skipped.content
    assert keys(pending["run"]) == {"k1": 1}
    assert keys(pending["receipt"]) == {"k1": 1, "k2": 1}
    assert preview.status_code == cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert before == after
    assert (fresh.status_code, repeated.status_code) == (201, 200)
    assert repeated.content == fresh.content
    assert AcceptedRun.model_validate(fresh.json()).graph_version_id == latest
    assert keys(final["run"]) == {"k1": 1, "k3": 1}
    assert keys(final["receipt"]) == {"k1": 1, "k2": 1, "k3": 1}
    assert not preparer.busy


@pytest.mark.asyncio
async def test_trigger_route_refuses_a_full_backlog(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    async with database.transaction() as writer:
        await writer.execute(
            update(namespace)
            .where(namespace.c.id == namespace_id)
            .values(policy={"concurrency": {"max_pending_runs": 2}})
        )
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )

    async with client_for(app) as client:
        await deployed(database, evaluator, namespace_id)
        accepted: list[AcceptedRun] = []
        for key in ("k1", "k2"):
            response = await client.post(
                RUNS, json={"params": {}}, headers=keyed(headers, key)
            )
            assert response.status_code == 201
            accepted.append(AcceptedRun.model_validate(response.json()))
        async with database.transaction() as writer:
            await writer.execute(
                update(namespace)
                .where(namespace.c.id == namespace_id)
                .values(policy={"concurrency": {"max_pending_runs": 1}})
            )
        full = await client.post(
            RUNS, json={"params": {}}, headers=keyed(headers, "k3")
        )

    envelope = error_of(full)
    assert (full.status_code, envelope.error.code, envelope.error.retryable) == (
        409,
        "API002",
        True,
    )
    assert envelope.model_dump(mode="json")["error"]["details"] == {
        "reason": "run_backlog_full",
        "scope": {"kind": "namespace", "id": NAMESPACE},
        "limit_name": "max_pending_runs",
        "limit": 1,
        "used": 2,
        "next_action": "retry_start",
    }
    async with snapshot(database) as (reader, budget):
        usage = await read_known_run_usage(
            reader, namespace_id, accepted[1].run_id.removeprefix("run_"), budget
        )
    assert usage is not None
    assert (
        usage.namespace_outstanding_used
        == envelope.model_dump(mode="json")["error"]["details"]["used"]
    )
    assert usage.graph_execution_runs_used == 0


@pytest.mark.asyncio
async def test_trigger_route_authorizes_before_body(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    service = await service_headers(database, namespace_id)
    await seed_case(database, "other")
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    malformed = b"{not json"

    async with client_for(app) as client:
        anonymous = await client.post(RUNS, content=malformed)
        worker = await client.post(RUNS, content=malformed, headers=service)
        worker_deploy = await client.post(VERSIONS, content=malformed, headers=service)
        outside = await client.post(
            "/api/v1/namespaces/other/graphs/skeleton/runs",
            content=malformed,
            headers=headers,
        )
        absent = await client.post(
            "/api/v1/namespaces/absent/graphs/skeleton/runs",
            content=malformed,
            headers=headers,
        )
        unknown = await client.post(RUNS, json={"params": {}}, headers=headers)
        wrong_method = await client.get(RUNS, headers=headers)

    assert (anonymous.status_code, error_of(anonymous).error.code) == (401, "API009")
    for refused in (worker, worker_deploy, outside, absent):
        assert (refused.status_code, error_of(refused).error.code) == (403, "API005")
    assert (unknown.status_code, error_of(unknown).error.code) == (404, "API001")
    assert (wrong_method.status_code, wrong_method.headers["allow"]) == (405, "POST")
    assert await empty(database)


@pytest.mark.asyncio
async def test_trigger_route_refuses_invalid_starts(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    other = application(
        database, api_capture, deployment_services(database, preparer, "claude")
    )
    content = {"Content-Type": "application/json"}
    requests: tuple[tuple[bytes, dict[str, str]], ...] = (
        (b"{not json", {}),
        (b'{"params": {}, "params": {}}', {}),
        (b'{"params": {"extra": 1}}', {}),
        (b'{"params": [], "graph_version": "gv_1"}', {}),
        (b'{"params": {}}', {"Idempotency-Key": "x" * 256}),
        (b'{"params": {}}', {"Idempotency-Key": "two words"}),
    )
    duplicated = [
        (b"authorization", headers["Authorization"].encode()),
        (b"content-type", b"application/json"),
        (b"idempotency-key", b"first"),
        (b"idempotency-key", b"second"),
    ]

    async with client_for(app) as client, client_for(other) as unconfigured:
        await deployed(database, evaluator, namespace_id)
        responses = [
            await client.post(RUNS, content=body, headers=headers | content | extra)
            for body, extra in requests
        ]
        installation = await unconfigured.post(
            RUNS, json={"params": {}}, headers=headers
        )
        twice = await client.post(
            RUNS, content=b'{"params": {}}', headers=httpx.Headers(duplicated)
        )

    for response in (*responses, twice):
        assert (response.status_code, error_of(response).error.code) == (422, "API003")
    findings = error_of(installation).model_dump(mode="json")["error"]["details"]
    assert error_of(installation).error.code == "API003"
    assert [finding["code"] for finding in findings["errors"]] == ["IR018"]
    assert await empty(database)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "status", "code"),
    [
        ("secrets", 422, "API003"),
        ("parameters", 422, "API003"),
        ("inactive", 500, "API010"),
    ],
)
async def test_trigger_route_refuses_unsupported_versions(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    change: str,
    status: int,
    code: str,
) -> None:
    headers, namespace_id = await user(database)
    await save_secret_policy(database, namespace_id, ALLOW_AGENT_SECRETS)
    ir = with_agent_secret() if change == "secrets" else skeleton_ir()
    if change == "parameters":
        child(ir, "graph")["params"] = {"type": "object", "required": ["required"]}
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )

    async with client_for(app) as client:
        version = await deployed(
            database, evaluator, namespace_id, ir, ALLOW_AGENT_SECRETS
        )
        if change == "inactive":
            async with database.transaction() as writer:
                await writer.execute(
                    update(graph_version)
                    .where(graph_version.c.id == version.removeprefix("gv_"))
                    .values(status="retired")
                )
        response = await client.post(
            RUNS,
            json={"params": {}, "allow_unenforced_secrets": True},
            headers=headers,
        )

    assert (response.status_code, error_of(response).error.code) == (status, code)
    assert await empty(database)


@pytest.mark.asyncio
async def test_trigger_route_refuses_while_preparation_is_busy(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )

    async with client_for(app) as client:
        await deployed(database, evaluator, namespace_id)
        first = await client.post(
            RUNS, json={"params": {}}, headers=keyed(headers, "k1")
        )
        async with preparer.hold():
            busy = await client.post(
                RUNS, json={"params": {}}, headers=keyed(headers, "k2")
            )
            replayed = await client.post(
                RUNS, json={"params": {}}, headers=keyed(headers, "k1")
            )
        admitted = await client.post(
            RUNS, json={"params": {}}, headers=keyed(headers, "k2")
        )

    assert (busy.status_code, error_of(busy).error.code) == (503, "API011")
    assert error_of(busy).error.retryable is True
    assert (replayed.status_code, replayed.json()) == (200, first.json())
    assert admitted.status_code == 201


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "path", "rule", "expected"),
    [
        ({}, "params.messages", "required", "required field"),
        ({"messages": INPUT_POISON}, "params.messages", "type", "array"),
        (
            {"messages": [{"id": 1}, {}]},
            "params.messages[1].id",
            "required",
            "required field",
        ),
        (
            {"messages": [{"id": INPUT_POISON}]},
            "params.messages[0].id",
            "type",
            "integer",
        ),
        (
            {"messages": [{"id": 1, KEY_POISON: INPUT_POISON}]},
            "params.messages[0]",
            "additionalProperties",
            "allowed properties: id",
        ),
        ({"messages": [], KEY_POISON: INPUT_POISON}, "params", "type", "integer"),
        (
            {"messages": [], KEY_POISON: {"id": INPUT_POISON}},
            "params",
            "type",
            "integer",
        ),
    ],
)
async def test_trigger_schema_refusals_only_expose_declared_paths(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    params: JsonObject,
    path: str,
    rule: str,
    expected: str,
) -> None:
    headers, namespace_id = await user(database)
    ir = skeleton_ir()
    item: JsonObject = {
        "type": "object",
        "required": ["id"],
        "properties": {"id": {"type": "integer"}},
        "additionalProperties": False,
    }
    child(ir, "graph")["params"] = {
        "type": "object",
        "required": ["messages"],
        "properties": {"messages": {"type": "array", "items": item}},
        "additionalProperties": {"type": "integer"},
    }
    await deployed(database, evaluator, namespace_id, ir)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )

    async with client_for(app) as client:
        response = await client.post(RUNS, json={"params": params}, headers=headers)

    assert response.status_code == 422
    error = error_of(response).error
    assert error.code == "API003"
    assert error.details.model_dump(mode="json") == {
        "field_path": path,
        "rule": rule,
        "expected": expected,
    }
    rendered = response.text + str(api_capture.finish())
    assert all(marker not in rendered for marker in (INPUT_POISON, KEY_POISON, POISON))
    assert await empty(database)


@pytest.mark.asyncio
async def test_trigger_parameter_details_match_cli_and_mcp(
    database: Database,
    evaluator: Evaluator,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    headers, namespace_id = await user(database)
    token = headers["Authorization"].removeprefix("Bearer ")
    ir = skeleton_ir()
    child(ir, "graph")["params"] = {
        "type": "object",
        "properties": {"amount": {"type": "integer"}},
    }
    await deployed(database, evaluator, namespace_id, ir)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    arguments: JsonObject = {
        "namespace": NAMESPACE,
        "graph": GRAPH,
        "params": {"amount": INPUT_POISON},
        "idempotency_key": "invalid",
    }

    async with running_app(app) as origin:
        cli = await kora(
            [
                "trigger",
                GRAPH,
                "--namespace",
                NAMESPACE,
                "--param",
                "amount=" + json.dumps(INPUT_POISON),
                "--json",
            ],
            {"KORA_URL": origin, "KORA_TOKEN": token},
        )
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": token}, "operating"
        )
        try:
            response = await session.request(
                "tools/call", {"name": "kora_trigger", "arguments": arguments}
            )
        finally:
            code, stderr = await session.close()

    assert code == 0
    assert cli.code == 1
    result = child(response, "result")
    assert result["isError"] is True
    for envelope in (json.loads(cli.stdout), child(result, "structuredContent")):
        error = child(envelope, "error")
        assert error["code"] == "API003"
        assert error["details"] == {
            "field_path": "params.amount",
            "rule": "type",
            "expected": "integer",
        }
    assert INPUT_POISON.encode() not in cli.stdout + cli.stderr + stderr
    assert INPUT_POISON not in str(response) + str(api_capture.finish())
    assert await empty(database)
