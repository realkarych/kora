import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, event, insert, update
from starlette.types import Message

from kora.api.application import create_application
from kora.api.exchange import ApiExchange
from kora.api.run_result_route import RunResultRoute, RunResultUnavailable
from kora.client import ApiError, KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.run_input_parent import INPUT_SENTINEL
from kora.db.tables import api_token, run, run_inputs
from kora.db.tokens import revoke_token
from kora.ir.json import JsonObject, JsonValue, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.eval_compare import (
    EXPECTED_BYTES,
    MAX_CASES,
    REQUEST_BYTES,
    EvalCase,
    EvalCompareRequest,
    EvalReport,
)
from kora.models.graphs import OpaqueObject
from kora.models.run_result import RESULT_BYTES, RunResult
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from tests.api.run_read_support import (
    SOURCE_ROOT,
    VIEWER_CREDENTIAL,
    authorization,
    token,
)
from tests.api.support import HttpCall, RequestIds, api_capture, client_for
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.closing import ConnectionLedger
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.engine.test_run_input_reads import is_side_query
from tests.engine.test_usage_acceptance import coverage, usage
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import LocalTeamAuthenticator, membership
from tests.support.parity import uncovered_operations

__all__ = ["api_capture"]

PATH = "/api/v1/namespaces/default/graphs/feedback/evals/compare"
SCHEMA_PATH = "/api/v1/namespaces/{ns}/graphs/{graph}/evals/compare"
HEADERS = {**authorization(), "Content-Type": "application/json"}
EXPECTED_CANARY = "private-expected"
RAW = "private-result"
PARAM = "private-input"
EXPECTED: JsonObject = {
    "label": EXPECTED_CANARY,
    "items": [True, 9007199254740993, None],
}
ABSENT = "run_" + "0" * 26


@dataclass
class Saved:
    database: Database
    namespace: str
    owner: str
    request: EvalCompareRequest
    records: dict[str, RunResult]
    reads: list[str] = field(default_factory=list[str])

    @property
    def document(self) -> JsonObject:
        return self.request.model_dump(mode="json")

    async def read(self, namespace: str, run_id: str) -> RunResult | None:
        assert namespace == self.namespace
        self.reads.append("run_" + run_id)
        return self.records.get("run_" + run_id)

    def app(
        self,
        capture: Capture,
        *,
        reader: Callable[[str, str], Awaitable[RunResult | None]] | None = None,
        auth: StaticTokenAuthenticator | None = None,
    ) -> ApiExchange:
        return create_application(
            auth or StaticTokenAuthenticator({}, self.database),
            capture.diagnostics,
            AuthorityClock(),
            RequestIds(),
            run_result=RunResultRoute(self.database, reader or self.read),
        )


async def saved_runs(
    database: Database,
    count: int = 1,
    *,
    params: bytes = b'{"data":"private-input"}',
) -> Saved:
    cases: list[EvalCase] = []
    records: dict[str, RunResult] = {}
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ns = await seed.namespace()
        graph = await seed.graph(ns, "feedback")
        baseline = await seed.graph_version(graph)
        candidate = await seed.graph_version(graph, 2, deployment_digest="1" * 64)
        for index in range(count):
            ids: list[str] = []
            for version in (baseline, candidate):
                values = seed.run_values(ns, graph, version, "succeeded")
                values.update(
                    input_encoding_version=1,
                    params=INPUT_SENTINEL,
                    cel_params_projection=INPUT_SENTINEL,
                )
                await writer.execute(insert(run).values(**values))
                run_id = str(values["id"])
                await writer.execute(
                    insert(run_inputs).values(
                        run_id=run_id, params=params, cel_projection=b"{}"
                    )
                )
                identity = "run_" + run_id
                ids.append(identity)
                records[identity] = RunResult(
                    run_id=identity,
                    graph_version_id="gv_" + version,
                    node_path="triage",
                    attempt_id="att_" + seed.new_id(),
                    status="succeeded",
                    output=OpaqueObject(dict(reversed(EXPECTED.items()))),
                    usage=(),
                    usage_coverage=coverage(),
                )
            cases.append(
                EvalCase(
                    id=f"ticket-{index}",
                    baseline_run_id=ids[0],
                    candidate_run_id=ids[1],
                    expected=OpaqueObject(EXPECTED),
                )
            )
    owner = await token(database, ns, transcripts=True)
    request = EvalCompareRequest(
        baseline_version_id="gv_" + baseline,
        candidate_version_id="gv_" + candidate,
        cases=tuple(cases),
    )
    return Saved(database, ns, owner, request, records)


@pytest.mark.asyncio
async def test_exact_outputs_keep_order_types_and_large_integers(
    database: Database, api_capture: Capture
) -> None:
    saved = await saved_runs(database, MAX_CASES)
    changes: list[JsonValue] = [
        [1, 9007199254740993, None],
        [True, 9007199254740992, None],
        [True, 9007199254740992.0, None],
        [None, 9007199254740993, True],
        [True, 9007199254740993],
        {"items": []},
    ]
    for case, change in zip(saved.request.cases, changes, strict=False):
        saved.records[case.candidate_run_id].output["items"] = change
    failed = saved.request.cases[-2]
    for identity in (failed.baseline_run_id, failed.candidate_run_id):
        saved.records[identity].output["extra"] = RAW
    app = saved.app(api_capture)
    ledger = ConnectionLedger(database)
    statements: list[str] = []

    def observe(conn: object, cursor: object, statement: str, *args: object) -> None:
        statements.append(statement)

    engine = database.reader_engine.sync_engine
    event.listen(engine, "before_cursor_execute", observe)
    try:
        async with client_for(app) as client:
            result = await client.post(PATH, json=saved.document, headers=HEADERS)
    finally:
        event.remove(engine, "before_cursor_execute", observe)

    assert result.status_code == 200, result.text
    report = EvalReport.model_validate_json(result.content)
    assert [row.change for row in report.cases] == [
        *(["regressed"] * 6),
        "still_failing",
        "still_passing",
    ]
    assert report.counts.model_dump() == {
        "total": 8,
        "baseline_passed": 7,
        "candidate_passed": 1,
        "fixed": 0,
        "regressed": 6,
        "still_passing": 1,
        "still_failing": 1,
        "incomplete": 0,
    }
    assert saved.reads == list(saved.records)
    assert sum(map(is_side_query, statements)) == 2 * MAX_CASES
    assert len(statements) <= 10 * MAX_CASES + 12
    assert ledger.outstanding == database.units_in_flight() == 0
    assert all(
        private not in result.text + str(api_capture.finish())
        for private in (EXPECTED_CANARY, RAW, PARAM)
    )


@pytest.mark.asyncio
async def test_eval_compare_openapi_and_operating_client_parity(
    database: Database, api_capture: Capture
) -> None:
    saved = await saved_runs(database, 2)
    fixed, regressed = saved.request.cases
    saved.records[fixed.baseline_run_id].output["label"] = RAW
    saved.records[regressed.candidate_run_id].output["label"] = RAW
    app = saved.app(api_capture)
    framework = app.application
    assert isinstance(framework, FastAPI)
    paths = child(parse_json_object(framework.openapi()), "paths")
    operation = child(paths, SCHEMA_PATH, "post")
    request = canonical_bytes(saved.document)
    arguments: JsonObject = {
        "name": "kora_eval_compare",
        "arguments": {
            "namespace": "default",
            "graph": "feedback",
            "comparison": saved.document,
        },
    }
    async with (
        running_app(app) as origin,
        KoraClient(origin, VIEWER_CREDENTIAL) as reader,
        httpx.AsyncClient(base_url=origin, trust_env=False) as client,
    ):
        env = {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL}
        command = ["eval", "compare", "feedback", "--namespace", "default"]
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        try:
            remote = await client.post(PATH, content=request, headers=HEADERS)
            compared = await reader.compare_evals("default", "feedback", saved.request)
            cli = await kora([*command, "--json"], env, stdin=request)
            human = await kora(command, env, stdin=request)
            mcp = await session.request("tools/call", arguments)
            async with database.transaction() as writer:
                await writer.execute(
                    update(api_token)
                    .where(api_token.c.id == saved.owner)
                    .values(
                        namespaces=[
                            {"namespace_id": saved.namespace, "transcripts": False}
                        ]
                    )
                )
            denied = await client.post(PATH, content=request, headers=HEADERS)
            with pytest.raises(ApiError) as caught:
                await reader.compare_evals("default", "feedback", saved.request)
            refused = await kora([*command, "--json"], env, stdin=request)
            error = await session.request("tools/call", arguments)
        finally:
            code, stderr = await session.close()

    assert operation["operationId"] == "compare_evals"
    assert operation["security"] == [{"BearerAuth": []}]
    schema = child(operation, "requestBody", "content", "application/json", "schema")
    cases = child(schema, "properties", "cases")
    assert cases["maxItems"] == MAX_CASES
    assert child(cases, "items", "properties", "expected")["type"] == "object"
    assert uncovered_operations(paths, SOURCE_ROOT) == []
    assert remote.status_code == 200
    assert code == cli.code == human.code == 0
    assert (
        compared.document
        == remote.json()
        == json.loads(cli.stdout)
        == child(mcp, "result", "structuredContent")
    )
    report = compared.response
    assert report.counts.baseline_passed == report.counts.candidate_passed == 1
    assert report.counts.fixed == report.counts.regressed == 1
    assert report.cases[0].change == "fixed"
    assert report.cases[1].change == "regressed"
    assert b"ticket-0  fail -> pass  fixed" in human.stdout
    assert b"ticket-1  pass -> fail  regressed" in human.stdout
    assert denied.status_code == caught.value.status == 403
    assert (
        denied.headers["cache-control"] == remote.headers["cache-control"] == "no-store"
    )
    assert refused.code == 1
    assert child(error, "result")["isError"] is True
    assert (
        denied.json()["error"]["code"]
        == json.loads(refused.stdout)["error"]["code"]
        == child(error, "result", "structuredContent", "error")["code"]
        == "API005"
    )
    assert saved.reads == list(saved.records) * 5
    assert database.units_in_flight() == 0
    logs = str(api_capture.finish()) + str(session.lines) + str(error)
    for private in (EXPECTED_CANARY, RAW, PARAM):
        assert private not in logs + denied.text + remote.text
        assert private.encode() not in (
            stderr + cli.stderr + refused.stdout + refused.stderr + human.stdout
        )


@pytest.mark.asyncio
async def test_incomplete_outcomes_preserve_every_case_and_known_pass(
    database: Database, api_capture: Capture
) -> None:
    saved = await saved_runs(database, 7)
    cases = saved.request.cases
    statuses = ("pending", "running", "cancelled", "failed")
    async with database.transaction() as writer:
        for case, status in zip(cases[:4], statuses, strict=True):
            await writer.execute(
                update(run)
                .where(run.c.id == case.candidate_run_id[4:])
                .values(status=status)
            )
    del saved.records[cases[4].candidate_run_id]
    invalid = cases[5].candidate_run_id
    saved.records[invalid] = saved.records[invalid].model_copy(
        update={"usage": (usage(source={"private": RAW}),)}
    )

    async def read(ns: str, run_id: str) -> RunResult | None:
        if "run_" + run_id == cases[6].baseline_run_id:
            raise RunResultUnavailable(RAW)
        return await saved.read(ns, run_id)

    async with client_for(saved.app(api_capture, reader=read)) as client:
        response = await client.post(PATH, json=saved.document, headers=HEADERS)

    assert response.status_code == 200
    report = EvalReport.model_validate_json(response.content)
    assert report.counts.incomplete == report.counts.total == 7
    assert report.counts.baseline_passed == 6
    assert report.counts.candidate_passed == 1
    assert all(row.change == "incomplete" for row in report.cases)
    assert [row.baseline for row in report.cases] == ["pass"] * 6 + ["unavailable"]
    assert [row.candidate for row in report.cases] == [
        *statuses,
        "missing",
        "unavailable",
        "pass",
    ]
    assert not set(saved.reads).intersection(
        case.candidate_run_id for case in cases[:4]
    )
    assert RAW not in response.text + str(api_capture.finish())
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_all_runs_must_be_visible_before_comparing_any_inputs_or_results(
    database: Database, api_capture: Capture
) -> None:
    saved = await saved_runs(database, 2)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        other = await seed.namespace("other")
        graph = await seed.graph(other, "feedback")
        version = await seed.graph_version(graph)
        foreign = await seed.run(other, graph, version, "succeeded")
    auth = LocalTeamAuthenticator(database)
    app = saved.app(api_capture, auth=auth)
    visible = membership(saved.namespace, viewer=True, transcripts=True)
    elsewhere = membership(other, viewer=True, transcripts=True)
    first, last = saved.request.cases
    early_error = first.model_copy(update={"candidate_run_id": last.baseline_run_id})
    body = saved.document
    body["cases"] = [
        early_error.model_dump(mode="json"),
        {
            **last.model_dump(mode="json"),
            "baseline_run_id": first.candidate_run_id,
            "candidate_run_id": "run_" + foreign,
        },
    ]
    statements: list[str] = []

    def observe(conn: object, cursor: object, statement: str, *args: object) -> None:
        if is_side_query(statement):
            statements.append(statement)

    engine = database.reader_engine.sync_engine
    event.listen(engine, "before_cursor_execute", observe)
    try:
        async with client_for(app) as client:
            anonymous = await client.post(PATH, json=saved.document)
            auth.memberships["saved-actor"] = (
                membership(saved.namespace, operator=True, transcripts=True),
            )
            hidden = await client.post(PATH, json=saved.document, headers=HEADERS)
            auth.memberships["saved-actor"] = (
                membership(saved.namespace, viewer=True),
                elsewhere,
            )
            denied = await client.post(PATH, json=saved.document, headers=HEADERS)
            auth.memberships["saved-actor"] = (visible, elsewhere)
            crossed = await client.post(PATH, json=body, headers=HEADERS)
            unknown = await client.post(
                PATH.replace("default", "absent"), json=saved.document, headers=HEADERS
            )
            async with database.transaction() as writer:
                await revoke_token(writer, saved.owner)
            revoked = await client.post(PATH, json=saved.document, headers=HEADERS)
    finally:
        event.remove(engine, "before_cursor_execute", observe)

    assert anonymous.status_code == revoked.status_code == 401
    assert hidden.status_code == crossed.status_code == unknown.status_code == 404
    assert denied.status_code == 403
    assert saved.reads == statements == []
    for response in (anonymous, hidden, denied, crossed, unknown, revoked):
        assert response.headers["cache-control"] == "no-store"
        assert saved.request.baseline_version_id not in response.text
        assert "ticket-" not in response.text
        assert EXPECTED_CANARY not in response.text
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_full_inputs_are_bound_and_checked_beyond_the_preview(
    database: Database, api_capture: Capture
) -> None:
    prefix = "a" * 20000
    saved = await saved_runs(
        database, params=canonical_bytes({"padding": prefix, "tail": True})
    )
    app = saved.app(api_capture)
    candidate = saved.request.cases[0].candidate_run_id
    row = update(run_inputs).where(run_inputs.c.run_id == candidate[4:])

    async with client_for(app) as client:
        valid = await client.post(PATH, json=saved.document, headers=HEADERS)
        async with database.transaction() as writer:
            await writer.execute(
                row.values(params=canonical_bytes({"padding": prefix, "tail": 1}))
            )
        mismatch = await client.post(PATH, json=saved.document, headers=HEADERS)
        async with database.transaction() as writer:
            await writer.execute(row.values(params=b'{"x":"private-input","x":1}'))
        corrupt = await client.post(PATH, json=saved.document, headers=HEADERS)

    assert valid.status_code == 200
    assert mismatch.status_code == 422
    assert "identical saved parameters" in mismatch.text
    assert corrupt.status_code == 500
    assert saved.reads == list(saved.records)
    assert prefix not in mismatch.text
    assert PARAM not in corrupt.text + str(api_capture.finish())


@pytest.mark.asyncio
async def test_pin_pair_and_request_bounds_fail_without_results(
    database: Database, api_capture: Capture
) -> None:
    saved = await saved_runs(database, 2)
    first, second = (case.model_dump(mode="json") for case in saved.request.cases)
    base = saved.document
    invalid: list[JsonObject] = [
        {**base, "candidate_version_id": base["baseline_version_id"]},
        {**base, "candidate_version_id": "gv_" + "0" * 26},
        {**base, "baseline_version_id": "latest"},
        {**base, "cases": []},
        {**base, "cases": [first for _ in range(MAX_CASES + 1)]},
        {**base, "cases": [first, {**second, "id": first["id"]}]},
        {**base, "cases": [first, {**first, "id": "new"}]},
        {**base, "cases": [{**first, "candidate_run_id": first["baseline_run_id"]}]},
        {**base, "cases": [{**first, "id": "bad\ncase"}]},
        {**base, "cases": [{**first, "expected": None}]},
        {**base, "cases": [{**first, "expected": {"x": "x" * EXPECTED_BYTES}}]},
        {**base, "path": "/private/path"},
    ]
    payload = canonical_bytes(base)
    malformed = [
        payload + b" " * (REQUEST_BYTES + 1 - len(payload)),
        payload.replace(b'"items":', b'"items":false,"items":'),
        payload.replace(b"9007199254740993", b"9007199254740993.0"),
        payload.replace(b"9007199254740993", b"NaN"),
        payload.replace(b"null", b"[" * 17 + b"]" * 17),
        b'{"secret":"private-expected"\xff',
    ]

    async with client_for(saved.app(api_capture)) as client:
        responses = [
            await client.post(PATH, json=document, headers=HEADERS)
            for document in invalid
        ]
        responses.extend(
            [
                await client.post(PATH, content=data, headers=HEADERS)
                for data in malformed
            ]
        )
        responses.append(await client.post(PATH + "?raw=1", json=base, headers=HEADERS))
        responses.append(
            await client.post(PATH, content=payload, headers=authorization())
        )
        missing = await client.post(
            PATH.replace("/feedback/", "/other/"), json=base, headers=HEADERS
        )
        absent = await client.post(
            PATH,
            json={**base, "cases": [{**first, "candidate_run_id": ABSENT}]},
            headers=HEADERS,
        )

    assert missing.status_code == absent.status_code == 404
    assert saved.reads == []
    for response in responses:
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "API003"
        assert response.headers["cache-control"] == "no-store"
        assert EXPECTED_CANARY not in response.text
    assert EXPECTED_CANARY not in str(api_capture.finish())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("problem", "status"),
    [("version", 500), ("run", 500), ("oversized", 409), ("deadline", 409)],
)
async def test_wrong_result_identity_and_read_budgets_discard_the_entire_report(
    database: Database, api_capture: Capture, problem: str, status: int
) -> None:
    saved = await saved_runs(database)
    ledger = ConnectionLedger(database)
    baseline = saved.request.cases[0].baseline_run_id

    async def read(ns: str, run_id: str) -> RunResult:
        assert ledger.outstanding == database.units_in_flight() == 0
        record = saved.records["run_" + run_id]
        if record.run_id == baseline:
            return record
        if problem == "deadline":
            raise TimeoutError(RAW)
        if problem == "oversized":
            record.output["large"] = "x" * (RESULT_BYTES - 200)
            return record
        if problem == "run":
            return record.model_copy(update={"run_id": baseline})
        return record.model_copy(
            update={"graph_version_id": saved.request.baseline_version_id}
        )

    async with client_for(saved.app(api_capture, reader=read)) as client:
        response = await client.post(PATH, json=saved.document, headers=HEADERS)

    assert response.status_code == status
    if status == 409:
        error = response.json()["error"]
        assert error["details"] == {"reason": "read_budget_exceeded"}
        assert error["retryable"] is False
        assert "time or size limit" in error["message"]
        assert "compare the same saved runs later" in error["message"]
    assert "ticket-" not in response.text
    assert EXPECTED_CANARY not in response.text
    assert RAW not in str(api_capture.finish())
    assert ledger.outstanding == database.units_in_flight() == 0


@dataclass
class ComparisonCall(HttpCall):
    payload: bytes = b""
    dropped: asyncio.Event = field(default_factory=asyncio.Event)

    async def receive(self) -> Message:
        self.receives += 1
        if self.receives <= 2:
            return {
                "type": "http.request",
                "body": self.payload[:10] if self.receives == 1 else self.payload[10:],
                "more_body": self.receives == 1,
            }
        await self.dropped.wait()
        return {"type": "http.disconnect"}


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [True, False])
async def test_comparison_drains_the_active_reader_on_disconnect_or_cancellation(
    database: Database, api_capture: Capture, disconnect: bool
) -> None:
    saved = await saved_runs(database)
    ledger = ConnectionLedger(database)
    started = asyncio.Event()
    released = asyncio.Event()
    call = ComparisonCall(
        PATH,
        "POST",
        [(key.lower().encode(), value.encode()) for key, value in HEADERS.items()],
        payload=canonical_bytes(saved.document),
    )

    async def read(ns: str, run_id: str) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        request = tasks.create_task(call.run(saved.app(api_capture, reader=read)))
        await started.wait()
        if disconnect:
            call.dropped.set()
        else:
            request.cancel()

    assert released.is_set()
    if disconnect:
        assert call.status == 503
        assert EXPECTED_CANARY.encode() not in call.body
    else:
        assert request.cancelled()
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("viewer", "status"), [(True, 403), (False, 404)])
async def test_revocation_during_verified_reads_withholds_report(
    database: Database, api_capture: Capture, viewer: bool, status: int
) -> None:
    saved = await saved_runs(database)
    auth = LocalTeamAuthenticator(database)
    auth.memberships["saved-actor"] = (
        membership(saved.namespace, viewer=True, transcripts=True),
    )

    async def read(ns: str, run_id: str) -> RunResult | None:
        record = await saved.read(ns, run_id)
        if len(saved.reads) == 2:
            auth.memberships["saved-actor"] = (membership(ns, viewer=viewer),)
        return record

    async with client_for(saved.app(api_capture, reader=read, auth=auth)) as client:
        response = await client.post(PATH, json=saved.document, headers=HEADERS)

    assert saved.reads == list(saved.records)
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert all(
        word not in response.text for word in ("ticket-", EXPECTED_CANARY, "pass")
    )
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("problem", "status"),
    [("overflow", 409), ("missing", 500), ("invalid", 500), ("parent", 500)],
)
async def test_aggregate_input_budget_stops_before_artifact_storage(
    database: Database, api_capture: Capture, problem: str, status: int
) -> None:
    params = canonical_bytes({"data": PARAM, "padding": "x" * (2 * 1024 * 1024)})
    assert 4 * 1024 * 1024 < 2 * len(params) < 8 * 1024 * 1024
    saved = await saved_runs(database, 2, params=params)
    later_run = saved.request.cases[1].baseline_run_id[4:]
    if problem != "overflow":
        async with database.transaction() as writer:
            if problem == "missing":
                await writer.execute(
                    delete(run_inputs).where(run_inputs.c.run_id == later_run)
                )
            elif problem == "invalid":
                await writer.execute(
                    update(run_inputs)
                    .where(run_inputs.c.run_id == later_run)
                    .values(params=b"x")
                )
            else:
                await writer.execute(
                    update(run)
                    .where(run.c.id == later_run)
                    .values(input_encoding_version=2)
                )
    ledger = ConnectionLedger(database)

    async with client_for(saved.app(api_capture)) as client:
        response = await client.post(PATH, json=saved.document, headers=HEADERS)

    assert response.status_code == status
    error = response.json()["error"]
    if status == 409:
        assert error["code"] == "API002"
        assert error["details"] == {"reason": "read_budget_exceeded"}
    else:
        assert error["code"] == "API010"
        assert error["details"] == {}
    observed = response.text + str(api_capture.finish())
    assert all(
        value not in observed for value in ("ticket-", PARAM, EXPECTED_CANARY, RAW)
    )
    assert saved.reads == []
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_comparison_drops_a_match_that_expires_while_reading_its_peer(
    database: Database, api_capture: Capture
) -> None:
    saved = await saved_runs(database)
    pair = saved.request.cases[0]
    clock = AuthorityClock()
    async with database.transaction() as writer:
        await writer.execute(
            update(run)
            .where(run.c.id == pair.baseline_run_id[4:])
            .values(
                finished_at=clock.now(),
                retention_version=1,
                retention={"transcripts": "forever", "artifact_payloads": "1d"},
            )
        )
    cutoff = clock.now() + timedelta(days=1)

    async def read(namespace: str, run_id: str) -> RunResult | None:
        if run_id == pair.candidate_run_id[4:]:
            clock.moment = cutoff
        return await saved.read(namespace, run_id)

    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_result=RunResultRoute(database, read),
    )

    async with client_for(app) as client:
        crossing = await client.post(PATH, json=saved.document, headers=HEADERS)
        late = await client.post(PATH, json=saved.document, headers=HEADERS)

    assert crossing.status_code == late.status_code == 200
    assert crossing.json() == late.json()
    report = EvalReport.model_validate_json(late.content)
    assert report.cases[0].baseline == "missing"
    assert report.cases[0].candidate == "pass"
    assert report.counts.incomplete == 1
    assert saved.reads == [
        pair.baseline_run_id,
        pair.candidate_run_id,
        pair.candidate_run_id,
    ]
