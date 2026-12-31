import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from sqlalchemy import Update, event, func, insert, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from kora.api.application import create_application
from kora.api.benchmark_provider import (
    BenchmarkProvider,
    Inference,
    InferenceReply,
    configured_benchmark,
)
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.run_result_route import RunResultRoute, RunResultUnavailable
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.run_input_parent import INPUT_SENTINEL
from kora.db.tables import (
    approval_request,
    artifact_version,
    attempt,
    graph,
    notification_delivery,
    run,
    run_inputs,
    run_review,
    trigger_binding,
    wait,
)
from kora.db.tokens import revoke_token
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.live_benchmark import MatrixProfile, MatrixRequest, MatrixVariant
from kora.models.run_result import RunResult
from kora.models.run_review import ReviewReceipt
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.authentication import AuthenticationContext, Principal
from kora.protocols.eval_cases import ReviewedCase
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.run_read_support import VIEWER_CREDENTIAL, token
from tests.api.support import (
    RequestIds,
    api_capture,
    application,
    client_for,
    deployment_services,
)
from tests.api.test_eval_compare import Saved
from tests.api.test_improvement_routes import REVIEW_HEADERS, add_reviewer
from tests.api.test_run_review import DRAFT, HEADERS, PATH, recorded
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.seed import START, Seeder
from tests.engine.graph_output_cases import child
from tests.mcp.session import StdioSession, start
from tests.plugins.authentication.support import AuthorityClock
from tests.support.databases import copy_sqlite_template
from tests.support.observability import ProcessResult

__all__ = ["api_capture", "preparer"]


@dataclass
class Harness:
    profiles: tuple[MatrixProfile, ...] = (
        MatrixProfile(
            name="first", harness="codex", model="alpha", estimated_usd="0.03"
        ),
        MatrixProfile(
            name="second",
            harness="pi",
            model="beta",
            effort="low",
            estimated_usd="0.01",
        ),
        MatrixProfile(
            name="third",
            harness="claude",
            model="gamma",
            subscription=True,
            skills=("quotes.v1",),
            instructions="short.v1",
        ),
    )
    identity: str = "offline"
    calls: list[Inference] = field(default_factory=list[Inference])
    blocked: asyncio.Event | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    failure: type[OSError | RunResultUnavailable] | None = None

    async def infer(self, request: Inference) -> InferenceReply:
        self.calls.append(request)
        if request.profile.name == "second":
            self.started.set()
            if self.blocked:
                await self.blocked.wait()
            if self.failure:
                raise self.failure()
        correct = (request.profile.name == "first") == (request.data["job"] == "one")
        return InferenceReply(
            request_digest=request.digest,
            model=request.profile.model,
            harness=request.profile.harness,
            output=OpaqueObject(
                {
                    "next_action": "inspect_test" if correct else "inspect_runner",
                    "quote": "AssertionError",
                }
            ),
            input_tokens=25,
            output_tokens=8,
            usd_estimate=request.profile.estimated_usd,
        )


async def no_recording(namespace: str, identity: str) -> RunResult | None:
    raise AssertionError("live trials must never read recorded outputs")


def live_app(
    db: Database, capture: Capture, provider: BenchmarkProvider
) -> ApiExchange:
    return create_application(
        StaticTokenAuthenticator({}, db),
        capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_result=RunResultRoute(db, no_recording),
        benchmark_provider=provider,
    )


async def deploy(
    database: Database, capture: Capture, worker: DeploymentPreparer
) -> tuple[str, ...]:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    await token(database, ns, transcripts=True)
    app = application(database, capture, deployment_services(database, worker, HARNESS))
    compiled = compile_graph(Path("examples/ci-decision/graph.py"))
    assert isinstance(compiled, CompiledGraph)
    ir = OpaqueObject(compiled.document)
    child(ir, "graph", "nodes", "triage", "config")["harness"] = HARNESS
    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as client:
        result = await client.deploy(
            "default", DeployRequest(graph="ci_decision", ir=ir, resources=())
        )
    return await seed_cases(
        database,
        ns,
        "ci_decision",
        result.response.graph_version_id,
        (
            {"job": "one", "log": "AssertionError"},
            {"job": "two", "log": "AssertionError"},
        ),
    )


async def seed_cases(
    database: Database, ns: str, name: str, version: str, inputs: tuple[JsonObject, ...]
) -> tuple[str, ...]:
    ids: list[str] = []
    async with database.transaction() as writer:
        seed = Seeder(writer)
        graph_id = (
            await writer.execute(
                select(graph.c.id).where(
                    graph.c.namespace_id == ns, graph.c.name == name
                )
            )
        ).scalar_one()
        for params in inputs:
            values = seed.run_values(ns, graph_id, version[3:], "succeeded")
            values.update(
                input_encoding_version=1,
                params=INPUT_SENTINEL,
                cel_params_projection=INPUT_SENTINEL,
                retention_version=1,
                retention={"transcripts": "1d", "artifact_payloads": "30d"},
                finished_at=START,
            )
            await writer.execute(insert(run).values(**values))
            identity = str(values["id"])
            await writer.execute(
                insert(run_inputs).values(
                    run_id=identity,
                    params=canonical_bytes(params),
                    cel_projection=b"{}",
                )
            )
            ids.append("run_" + identity)
    return tuple(ids)


async def examples(
    client: httpx.AsyncClient, ids: tuple[str, ...], *, labels: tuple[str, ...] = ()
) -> tuple[ReviewedCase, ...]:
    cases: list[ReviewedCase] = []
    for index, identity in enumerate(ids):
        response = await client.post(
            PATH.format(run=identity), json=DRAFT, headers=HEADERS
        )
        assert response.status_code == 200, response.text
        draft = ReviewReceipt.model_validate_json(response.content).draft
        assert draft
        expected = labels[index] if labels else "inspect_test"
        cases.append(
            ReviewedCase.model_validate(
                draft.model_dump()
                | {
                    "task_id": f"task-{index}",
                    "case_id": f"case-{index}",
                    "partition": "training",
                    "label_revision": 1,
                    "expected": expected,
                    "source": "correct_refusal"
                    if draft.review and expected in draft.review.refusals
                    else draft.source,
                    "reviewer_id": "curator",
                    "reproducible": True,
                    "sanitization": "reviewed_clean",
                }
            )
        )
    return tuple(cases)


def live(cases: tuple[ReviewedCase, ...], provider: Harness) -> JsonObject:
    return MatrixRequest(
        action="matrix_preview",
        mode="live",
        cases=cases,
        plain=True,
        repeats=2,
        variants=tuple(
            MatrixVariant(
                variant_id=p.name, version_id=cases[0].version_id, profile=p.name
            )
            for p in provider.profiles
        ),
    ).model_dump(mode="json")


def recorded_matrix(saved: Saved, case: ReviewedCase) -> JsonObject:
    return MatrixRequest(
        action="matrix_preview",
        mode="recorded",
        cases=(case,),
        variants=(
            MatrixVariant(
                variant_id="current",
                version_id=case.version_id,
                recordings=(case.run_id,),
                human_minutes=(3,),
            ),
            MatrixVariant(
                variant_id="candidate",
                version_id=saved.request.candidate_version_id,
                recordings=(saved.request.cases[0].candidate_run_id,),
            ),
        ),
    ).model_dump(mode="json", exclude={"limits"})


async def send(
    client: httpx.AsyncClient, path: str, key: str, operation: JsonObject
) -> httpx.Response:
    return await client.post(
        path, json={"key": key, "operation": operation}, headers=HEADERS
    )


async def recorded_operation(
    client: httpx.AsyncClient, path: str, saved: Saved, *, parallel: int = 1
) -> JsonObject:
    identity = saved.request.cases[0].baseline_run_id
    (case,) = await examples(client, (identity,), labels=("get_upstream_log",))
    matrix = recorded_matrix(saved, case)
    matrix["limits"] = {"max_parallel": parallel}
    preview = await send(client, path, "plan", matrix)
    assert preview.status_code == 200, preview.text
    return {
        **matrix,
        "action": "matrix_run",
        "plan_digest": preview.json()["entry"]["matrix"]["plan_digest"],
        "accept_unknown_or_over": True,
    }


async def paired_operation(
    client: httpx.AsyncClient, path: str, saved: Saved
) -> JsonObject:
    pairs = saved.request.cases
    cases = await examples(
        client,
        tuple(pair.baseline_run_id for pair in pairs),
        labels=("get_upstream_log",) * len(pairs),
    )
    plan: JsonObject = {
        "action": "preview",
        "cases": [
            {
                "example": case.model_dump(mode="json"),
                "candidate_run_id": pair.candidate_run_id,
            }
            for case, pair in zip(cases, pairs, strict=True)
        ],
    }
    preview = await send(client, path, "plan", plan)
    assert preview.status_code == 200, preview.text
    return {
        **plan,
        "action": "benchmark",
        "plan_digest": preview.json()["entry"]["comparison"]["plan_digest"],
        "accept_unknown_or_over": True,
    }


@dataclass
class UnavailableRecording:
    saved: Saved
    run_id: str
    blocked: asyncio.Event | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    tasks: list[asyncio.Task[object]] = field(
        default_factory=list[asyncio.Task[object]]
    )

    async def read(self, namespace: str, identity: str) -> RunResult | None:
        task = asyncio.current_task()
        assert task is not None
        self.tasks.append(task)
        result = await self.saved.read(namespace, identity)
        if "run_" + identity == self.run_id:
            self.started.set()
            if self.blocked:
                await self.blocked.wait()
            raise RunResultUnavailable()
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parallel", "unavailable", "outcomes"),
    [
        pytest.param(1, 0, ["incomplete", "incomplete"], id="first"),
        pytest.param(1, 1, ["pass", "incomplete"], id="partial"),
        pytest.param(2, 0, ["incomplete", "fail"], id="parallel-first"),
        pytest.param(2, 1, ["pass", "incomplete"], id="parallel-second"),
    ],
)
async def test_unavailable_recording_closes_matrix_and_replays_checkpoint(
    database: Database,
    api_capture: Capture,
    parallel: int,
    unavailable: int,
    outcomes: list[str],
) -> None:
    saved = await recorded(database)
    pair = saved.request.cases[0]
    path = PATH.format(run=pair.baseline_run_id)
    recordings = [pair.baseline_run_id, pair.candidate_run_id]
    completed = len(outcomes) - outcomes.count("incomplete")
    reader = UnavailableRecording(saved, recordings[unavailable])
    async with client_for(saved.app(api_capture, reader=reader.read)) as client:
        operation = await recorded_operation(client, path, saved, parallel=parallel)

        response = await send(client, path, "job", operation)
        history = await client.get(path, headers=HEADERS)
    async with client_for(saved.app(api_capture)) as reopened:
        replay = await send(reopened, path, "job", operation)
        changed = await send(reopened, path, "job", {**operation, "soft_usd": "1"})

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "API011"
    assert saved.reads == recordings[: completed + 1]
    assert all(task.done() for task in reader.tasks)
    assert history.status_code == replay.status_code == 200
    assert history.json()["entries"] == [replay.json()["entry"]]
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "API004"
    report = replay.json()["entry"]["matrix"]
    assert report["state"] == "failed"
    assert report["completed"] == completed
    assert [row["outcome"] for row in report["rows"]] == outcomes
    assert report["scores"][0]["passed"] == outcomes.count("pass")


@pytest.mark.asyncio
async def test_unavailable_recording_closes_paired_comparison(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database, 2)
    first, second = saved.request.cases
    path = PATH.format(run=first.baseline_run_id)
    reader = UnavailableRecording(saved, second.baseline_run_id)
    async with client_for(saved.app(api_capture, reader=reader.read)) as client:
        operation = await paired_operation(client, path, saved)

        response = await send(client, path, "job", operation)
        replay = await send(client, path, "job", operation)

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "API011"
    assert saved.reads == [
        first.baseline_run_id,
        first.candidate_run_id,
        second.baseline_run_id,
    ]
    report = replay.json()["entry"]["comparison"]
    assert report["state"] == "cancelled"
    assert report["reason"] == "result_unavailable"
    assert report["recommendation"] is None
    assert [row["change"] for row in report["cases"]] == ["regressed", "unpaired"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["matrix", "comparison"])
async def test_stop_on_another_instance_wins_over_unavailable_recording(
    database: Database, api_capture: Capture, kind: str
) -> None:
    saved = await recorded(database)
    pair = saved.request.cases[0]
    path = PATH.format(run=pair.baseline_run_id)
    release = asyncio.Event()
    reader = UnavailableRecording(saved, pair.candidate_run_id, blocked=release)
    async with (
        client_for(saved.app(api_capture, reader=reader.read)) as client,
        client_for(saved.app(api_capture)) as other,
    ):
        operation = (
            await recorded_operation(client, path, saved)
            if kind == "matrix"
            else await paired_operation(client, path, saved)
        )

        pending = asyncio.create_task(send(client, path, "job", operation))
        try:
            await asyncio.wait_for(reader.started.wait(), 3)
            stopped = await send(
                other, path, "stop", {"action": "stop", "benchmark_key": "job"}
            )
        finally:
            release.set()
        response = await pending
        replay = await send(other, path, "job", operation)

    assert stopped.status_code == 200, stopped.text
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "API011"
    assert saved.reads == [pair.baseline_run_id, pair.candidate_run_id]
    report = replay.json()["entry"][kind]
    assert report == stopped.json()["entry"][kind]
    assert report["state"] == "cancelled"
    if kind == "matrix":
        assert report["completed"] == 1
    else:
        assert report["reason"] == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["stop", "writer", "timeout", "forbidden"])
async def test_parallel_recording_fails_during_progress_checkpoint(
    database: Database, api_capture: Capture, race: str
) -> None:
    saved = await recorded(database)
    pair = saved.request.cases[0]
    path = PATH.format(run=pair.baseline_run_id)
    checkpoint = asyncio.Event()
    release = asyncio.Event()
    reader = UnavailableRecording(saved, pair.candidate_run_id)
    engine = database.writer_engine.sync_engine
    writes = 0

    class ProgressAuthority(StaticTokenAuthenticator):
        async def authenticate_digest(
            self, digest: str, ctx: AuthenticationContext
        ) -> Principal:
            user = await super().authenticate_digest(digest, ctx)
            if saved.reads and not checkpoint.is_set():
                checkpoint.set()
                await release.wait()
                if race == "forbidden":
                    return user.model_copy(update={"namespaces": ()})
            return user

    async def read(namespace: str, identity: str) -> RunResult | None:
        if "run_" + identity == pair.candidate_run_id:
            await checkpoint.wait()
        return await reader.read(namespace, identity)

    def reject_progress(connection: object, statement: object, *args: object) -> None:
        nonlocal writes
        if isinstance(statement, Update) and statement.table is run_review:
            writes += 1
            if race == "writer" and writes == 1:
                raise IntegrityError(None, None, ValueError("progress refused"))
            if race == "timeout" and writes == 1:
                raise TimeoutError

    auth = ProgressAuthority({}, database)
    stopped = None
    async with (
        client_for(saved.app(api_capture, auth=auth, reader=read)) as client,
        client_for(saved.app(api_capture)) as other,
    ):
        operation = await recorded_operation(client, path, saved, parallel=2)
        event.listen(engine, "after_execute", reject_progress)

        try:
            pending = asyncio.create_task(send(client, path, "job", operation))
            try:
                await asyncio.wait_for(reader.started.wait(), 3)
                if race == "stop":
                    stopped = await send(
                        other, path, "stop", {"action": "stop", "benchmark_key": "job"}
                    )
            finally:
                release.set()
            response = await pending
        finally:
            event.remove(engine, "after_execute", reject_progress)
        replay = await send(other, path, "job", operation)

    assert saved.reads == [pair.baseline_run_id, pair.candidate_run_id]
    assert all(task.done() for task in reader.tasks)
    assert replay.status_code == 200, replay.text
    report = replay.json()["entry"]["matrix"]
    if race == "forbidden":
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "API005"
        assert writes == 0
        assert report["state"] == "running"
        return
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "API011"
    if race == "stop":
        assert stopped is not None
        assert stopped.status_code == 200
        assert report == stopped.json()["entry"]["matrix"]
        assert report["state"] == "cancelled"
        assert report["completed"] == 0
    else:
        assert writes == 2
        assert report["state"] == "failed"
        assert report["completed"] == 1
        assert [row["outcome"] for row in report["rows"]] == ["pass", "incomplete"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["matrix", "comparison"])
async def test_failure_checkpoint_respects_revoked_authority(
    database: Database, api_capture: Capture, kind: str
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=identity)
    release = asyncio.Event()
    reader = UnavailableRecording(saved, identity, blocked=release)
    async with client_for(saved.app(api_capture, reader=reader.read)) as client:
        operation = (
            await recorded_operation(client, path, saved)
            if kind == "matrix"
            else await paired_operation(client, path, saved)
        )

        pending = asyncio.create_task(send(client, path, "job", operation))
        try:
            await asyncio.wait_for(reader.started.wait(), 3)
            async with database.transaction() as writer:
                await revoke_token(writer, saved.owner)
        finally:
            release.set()
        response = await pending
        async with database.read_snapshot() as snapshot:
            document = await snapshot.scalar(select(run_review.c.document))

    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "API009"
    assert isinstance(document, str)
    assert json.loads(document)[kind]["state"] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["matrix", "comparison"])
async def test_blocked_failure_checkpoint_leaves_stoppable_sqlite_report(
    sqlite_template: Path, tmp_path: Path, api_capture: Capture, kind: str
) -> None:
    database = Database(copy_sqlite_template(sqlite_template, tmp_path / "review.db"))
    try:
        saved = await recorded(database)
        identity = saved.request.cases[0].baseline_run_id
        path = PATH.format(run=identity)
        release = asyncio.Event()
        reader = UnavailableRecording(saved, identity, blocked=release)
        async with client_for(saved.app(api_capture, reader=reader.read)) as client:
            operation = (
                await recorded_operation(client, path, saved)
                if kind == "matrix"
                else await paired_operation(client, path, saved)
            )

            pending = asyncio.create_task(send(client, path, "job", operation))
            await asyncio.wait_for(reader.started.wait(), 3)
            async with database.transaction():
                started = asyncio.get_running_loop().time()
                release.set()
                response = await pending
                elapsed = asyncio.get_running_loop().time() - started
            replay = await send(client, path, "job", operation)
            stopped = await send(
                client, path, "stop", {"action": "stop", "benchmark_key": "job"}
            )

        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "API011"
        assert elapsed < 3
        assert saved.reads == [identity]
        assert replay.json()["entry"][kind]["state"] == "running"
        assert stopped.json()["entry"][kind]["state"] == "cancelled"
        assert database.units_in_flight() == 0
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_failed_checkpoint_write_preserves_unavailable_error(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=identity)
    reader = UnavailableRecording(saved, identity)
    engine = database.writer_engine.sync_engine
    writes = 0

    def reject(connection: object, statement: object, *args: object) -> None:
        nonlocal writes
        if isinstance(statement, Update) and statement.table is run_review:
            writes += 1
            raise SQLAlchemyError("checkpoint write refused")

    async with client_for(saved.app(api_capture, reader=reader.read)) as client:
        operation = await recorded_operation(client, path, saved)
        event.listen(engine, "after_execute", reject)

        try:
            response = await send(client, path, "job", operation)
        finally:
            event.remove(engine, "after_execute", reject)
        stopped = await send(
            client, path, "stop", {"action": "stop", "benchmark_key": "job"}
        )

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "API011"
    assert saved.reads == [identity]
    assert writes == 1
    assert stopped.status_code == 200, stopped.text
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_unavailable_matrix_cli_and_mcp_errors(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=identity)
    reader = UnavailableRecording(saved, identity)
    command = ["eval", "review", identity, "--namespace", "default"]
    async with (
        running_app(saved.app(api_capture, reader=reader.read)) as origin,
        httpx.AsyncClient(base_url=origin, trust_env=False) as client,
    ):
        operation = await recorded_operation(client, path, saved)
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )

        try:
            cli = await kora(
                [*command, "--action", "--json"],
                {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL},
                stdin=canonical_bytes({"key": "cli", "operation": operation}),
            )
            mcp = await session.request(
                "tools/call",
                {
                    "name": "kora_run_review",
                    "arguments": {
                        "namespace": "default",
                        "run_id": identity,
                        "command": {"key": "mcp", "operation": operation},
                    },
                },
            )
        finally:
            code, stderr = await session.close()
        history = await client.get(path, headers=HEADERS)

    assert code == 0, stderr
    assert cli.code == 1
    assert child(mcp, "result")["isError"] is True
    assert (
        json.loads(cli.stdout)["error"]["code"]
        == child(mcp, "result", "structuredContent", "error")["code"]
        == "API011"
    )
    assert saved.reads == [identity, identity]
    assert {e["key"]: e["matrix"]["state"] for e in history.json()["entries"]} == {
        "cli": "failed",
        "mcp": "failed",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attempts_per_step", "events", "allowed"),
    [
        pytest.param((1,) * 8, 35, True, id="eight-steps"),
        pytest.param((2,) * 32, 400, True, id="64-attempts-400-events"),
        pytest.param((2,) * 31 + (3,), 400, False, id="65-attempts"),
        pytest.param((2,) * 32, 401, False, id="401-events"),
    ],
)
async def test_per_recording_limits(
    database: Database,
    api_capture: Capture,
    attempts_per_step: tuple[int, ...],
    events: int,
    allowed: bool,
) -> None:
    saved = await recorded(database, attempts_per_step=attempts_per_step, events=events)
    pair = saved.request.cases[0]
    path = PATH.format(run=pair.baseline_run_id)
    async with client_for(saved.app(api_capture)) as client:
        (case,) = await examples(
            client, (pair.baseline_run_id,), labels=("get_upstream_log",)
        )
        paired: JsonObject = {
            "action": "preview",
            "cases": [
                {
                    "example": case.model_dump(mode="json"),
                    "candidate_run_id": pair.candidate_run_id,
                }
            ],
        }
        matrix = recorded_matrix(saved, case)

        preview = await send(client, path, "paired", paired)
        plan = await send(client, path, "matrix", matrix)
        assert plan.status_code == 200, plan.text
        info = plan.json()["entry"]["matrix"]
        result = await send(
            client,
            path,
            "execute",
            {
                **matrix,
                "action": "matrix_run",
                "limits": {"max_attempts": 64},
                "plan_digest": info["plan_digest"],
                "accept_unknown_or_over": True,
            },
        )
        comparison = None
        if allowed:
            assert preview.status_code == 200, preview.text
            comparison = await send(
                client,
                path,
                "compare",
                {
                    **paired,
                    "action": "benchmark",
                    "plan_digest": preview.json()["entry"]["comparison"]["plan_digest"],
                    "accept_unknown_or_over": True,
                },
            )

    assert info["limits"]["max_attempts"] == 64
    assert info["limits"]["max_events"] == 400
    assert [c["issue"] for c in info["preflight"]] == [
        None if allowed else "recording_limit"
    ] * 2
    if not allowed:
        assert preview.status_code == 422
        assert result.status_code == 409
        assert not saved.reads
        return
    assert comparison is not None
    assert comparison.status_code == 200, comparison.text
    assert result.status_code == 200, result.text
    report = result.json()["entry"]["matrix"]
    scores = comparison.json()["entry"]["comparison"]
    assert scores["state"] == report["state"] == "finished"
    assert scores["plan_digest"] == preview.json()["entry"]["comparison"]["plan_digest"]
    assert report["plan_digest"] == info["plan_digest"]
    assert report["limits"] == info["limits"]
    assert scores["cases"][0]["change"] == report["rows"][1]["change"] == "regressed"
    assert scores["live_calls"] == 0


@pytest.mark.asyncio
async def test_recorded_matrix_respects_requested_limits(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database, attempts_per_step=(1,) * 8)
    identity = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=identity)
    async with client_for(saved.app(api_capture)) as client:
        (case,) = await examples(client, (identity,))
        matrix = recorded_matrix(saved, case)

        async def preview(limits: JsonObject) -> httpx.Response:
            return await send(client, path, "preview", {**matrix, "limits": limits})

        requested: JsonObject = {"max_attempts": 8, "max_events": 35}

        partial = await preview({"max_parallel": 2})
        smaller = await preview({"max_attempts": 4})
        exact = await preview(requested)
        too_many = await preview({"max_attempts": 65})
        too_long = await preview({"max_events": 401})
        assert exact.status_code == 200, exact.text
        operation: JsonObject = {
            **matrix,
            "action": "matrix_run",
            "plan_digest": exact.json()["entry"]["matrix"]["plan_digest"],
            "accept_unknown_or_over": True,
        }
        changed = await send(client, path, "changed", operation)
        result = await send(client, path, "execute", {**operation, "limits": requested})

    assert partial.json()["entry"]["matrix"]["limits"]["max_attempts"] == 64
    blocked = smaller.json()["entry"]["matrix"]
    assert blocked["limits"]["max_attempts"] == 4
    assert [c["issue"] for c in blocked["preflight"]] == ["recording_limit"] * 2
    assert too_many.status_code == too_long.status_code == 422
    assert changed.status_code == 409
    assert result.status_code == 200, result.text
    limits = result.json()["entry"]["matrix"]["limits"]
    assert limits == exact.json()["entry"]["matrix"]["limits"]
    assert limits["max_attempts"] == 8
    assert limits["max_events"] == 35


@pytest.mark.asyncio
async def test_same_pinned_version_live_matrix(
    database: Database, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    ids = await deploy(database, api_capture, preparer)
    provider = Harness()
    path = PATH.format(run=ids[0])
    async with client_for(live_app(database, api_capture, provider)) as client:
        cases = await examples(client, ids)
        preview = live(cases, provider)
        preview["limits"] = {"max_parallel": 3}
        plan = await send(client, path, "preview", preview)
        assert plan.status_code == 200, plan.text
        info = plan.json()["entry"]["matrix"]
        assert not any(row["issue"] for row in info["preflight"]), info["preflight"]
        operation: JsonObject = {
            **preview,
            "action": "matrix_run",
            "plan_digest": info["plan_digest"],
            "authorize_spend": True,
            "accept_unknown_or_over": True,
        }

        denied = await send(
            client, path, "deny", operation | {"authorize_spend": False}
        )
        budget = await send(
            client, path, "budget", operation | {"accept_unknown_or_over": False}
        )
        stale = await send(client, path, "stale", operation | {"repeats": 1})
        result = await send(client, path, "execute", operation)
        replay = await send(client, path, "execute", operation)

    assert denied.status_code == budget.status_code == stale.status_code == 409
    assert result.status_code == 200, result.text
    assert replay.content == result.content
    assert info["limits"]["max_attempts"] == 4
    assert info["usd_estimate"] is None
    assert info["known_usd"] == "0.16"
    assert (info["trials"], info["with_model"], info["without_model"]) == (16, 12, 4)
    assert len(provider.calls) == 12
    assert {call.version_id for call in provider.calls} == {cases[0].version_id}
    assert len({call.digest for call in provider.calls}) == 12
    assert len({call.prompt for call in provider.calls}) == 1
    assert all(set(call.data) == {"job", "log"} for call in provider.calls)
    assert [call.data["job"] for call in provider.calls].count("one") == 6
    assert "AssertionError" not in result.text
    report = result.json()["entry"]["matrix"]
    assert report["state"] == "finished"
    assert [score["pass_rate"] for score in report["scores"]] == [1, 0.5, 0.5, 0.5]
    assert report["scores"][0]["pareto"]
    assert report["scores"][1]["tokens"] == 132
    assert report["scores"][3]["usd_estimate"] is None
    assert [
        row["change"] for row in report["rows"] if row["variant_id"] == "second"
    ] == ["regressed", "regressed", "fixed", "fixed"]


@pytest.mark.asyncio
async def test_preflight_and_mode_refusals(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=identity)
    provider = Harness()
    async with client_for(live_app(database, api_capture, provider)) as client:
        cases = await examples(client, (identity,))
        request = live(cases, provider)
        provider.profiles = provider.profiles[:1]

        preview = await send(client, path, "preview", request)
        report = preview.json()["entry"]["matrix"]
        denied = await send(
            client,
            path,
            "run",
            request
            | {
                "action": "matrix_run",
                "authorize_spend": True,
                "accept_unknown_or_over": True,
                "plan_digest": report["plan_digest"],
            },
        )
        mixed = await send(client, path, "mix", request | {"mode": "recorded"})
        oversized = await send(
            client, path, "limits", {**request, "limits": {"max_trials": 1}}
        )
        attempts = await send(
            client, path, "attempts", {**request, "limits": {"max_attempts": 5}}
        )

    assert {cell["issue"] for cell in report["preflight"]} == {
        None,
        "unsupported_graph",
        "profile_unavailable",
    }
    assert denied.status_code == 409
    assert mixed.status_code == oversized.status_code == attempts.status_code == 422
    assert provider.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "status"), [(None, 409), (OSError, 200), (RunResultUnavailable, 503)]
)
async def test_partial_results_do_not_restart_or_publish(
    database: Database,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    failure: type[OSError | RunResultUnavailable] | None,
    status: int,
) -> None:
    ids = await deploy(database, api_capture, preparer)
    stop = failure is None
    provider = Harness(blocked=asyncio.Event() if stop else None, failure=failure)
    path = PATH.format(run=ids[0])
    async with client_for(live_app(database, api_capture, provider)) as client:
        request = live(await examples(client, ids), provider)
        preview = await send(client, path, "plan", request)
        digest = preview.json()["entry"]["matrix"]["plan_digest"]
        operation: JsonObject = request | {
            "action": "matrix_run",
            "authorize_spend": True,
            "accept_unknown_or_over": True,
            "plan_digest": digest,
        }

        pending = asyncio.create_task(send(client, path, "job", operation))
        await asyncio.wait_for(provider.started.wait(), 5)
        if provider.blocked:
            try:
                cancelled = await send(
                    client, path, "stop", {"action": "stop", "benchmark_key": "job"}
                )
                assert cancelled.status_code == 200, cancelled.text
                await asyncio.wait_for(asyncio.shield(pending), 3)
            finally:
                provider.blocked.set()
        initial = await pending
    async with client_for(live_app(database, api_capture, provider)) as restarted:
        replay = await send(restarted, path, "job", operation)
        report = replay.json()["entry"]["matrix"]
    async with database.read_snapshot() as reader:
        runs = tuple(await reader.scalars(select(run.c.id)))
        effects = [
            await reader.scalar(select(func.count()).select_from(table))
            for table in (
                approval_request,
                artifact_version,
                attempt,
                notification_delivery,
                trigger_binding,
                wait,
            )
        ]

    assert effects == [0] * 6
    assert initial.status_code == status
    if failure is RunResultUnavailable:
        assert initial.json()["error"]["code"] == "API011"
    assert report["state"] == ("cancelled" if stop else "failed")
    assert report["completed"] == 2
    assert all(
        row["change"] == "unpaired"
        for row in report["rows"]
        if row["variant_id"] == "second"
    )
    assert len(provider.calls) == 2
    assert {identity[4:] for identity in ids} == set(runs)
    assert not any(
        report[key]
        for key in (
            "publication",
            "production_triggers",
            "external_writes",
            "inbox_waits",
        )
    )


async def matrix_clients(
    origin: str, session: StdioSession, identity: str, command: JsonObject
) -> tuple[ProcessResult, JsonObject]:
    review = ["eval", "review", identity, "--namespace", "default"]
    cli = await kora(
        [*review, "--action", "--json"],
        {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL},
        stdin=canonical_bytes(command),
    )
    mcp = await session.request(
        "tools/call",
        {
            "name": "kora_run_review",
            "arguments": {
                "namespace": "default",
                "run_id": identity,
                "command": command,
            },
        },
    )
    return cli, mcp


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True], ids=["omitted", "partial"])
async def test_four_attempt_recorded_matrix_replay(
    database: Database, api_capture: Capture, partial: bool
) -> None:
    saved = await recorded(database)
    await add_reviewer(saved)
    identity = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=identity)
    limits: JsonObject = {"max_parallel": 2} if partial else {}
    async with client_for(saved.app(api_capture)) as client:
        (case,) = await examples(client, (identity,))
        matrix = recorded_matrix(saved, case)
        original: JsonObject = {**limits, "max_attempts": 4}
        preview = await send(client, path, "plan", {**matrix, "limits": original})
        assert preview.status_code == 200, preview.text
        operation: JsonObject = {
            **matrix,
            "action": "matrix_run",
            "plan_digest": preview.json()["entry"]["matrix"]["plan_digest"],
            "accept_unknown_or_over": True,
        }
        created = await send(client, path, "run", {**operation, "limits": original})
        assert created.status_code == 200, created.text
    reads = saved.reads.copy()
    if partial:
        operation["limits"] = limits
    retry: JsonObject = {"key": "run", "operation": operation}

    def explicit(attempts: int) -> JsonObject:
        return {
            "key": "run",
            "operation": {**operation, "limits": {**limits, "max_attempts": attempts}},
        }

    mismatches: list[tuple[httpx.Response, ProcessResult, JsonObject]] = []
    async with (
        running_app(saved.app(api_capture)) as origin,
        httpx.AsyncClient(base_url=origin, trust_env=False) as client,
    ):
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )

        try:
            replay = await client.post(path, json=retry, headers=HEADERS)
            cli, mcp = await matrix_clients(origin, session, identity, retry)
            same = await client.post(path, json=explicit(4), headers=HEADERS)
            for attempts in (64, 8):
                changed = explicit(attempts)
                http = await client.post(path, json=changed, headers=HEADERS)
                errors = await matrix_clients(origin, session, identity, changed)
                mismatches.append((http, *errors))
            actor = await client.post(path, json=retry, headers=REVIEW_HEADERS)
            tampered = await send(
                client, path, "run", {**operation, "plan_digest": "f" * 64}
            )
            other = await send(
                client, path, "run", {**operation, "limits": {"max_parallel": 3}}
            )
        finally:
            code, stderr = await session.close()

    assert replay.status_code == same.status_code == 200, replay.text
    assert code == cli.code == 0, stderr
    assert (
        created.json()
        == replay.json()
        == same.json()
        == json.loads(cli.stdout)
        == child(mcp, "result", "structuredContent")
    )
    report = replay.json()["entry"]["matrix"]
    assert report["state"] == "finished"
    assert report["limits"]["max_attempts"] == 4
    assert report["limits"]["max_parallel"] == (2 if partial else 1)
    for refused in (actor, tampered, other):
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["code"] == "API004"
    for http, cli_error, mcp_error in mismatches:
        assert http.status_code == 409, http.text
        assert cli_error.code == 1
        assert child(mcp_error, "result")["isError"] is True
        assert (
            http.json()["error"]["code"]
            == json.loads(cli_error.stdout)["error"]["code"]
            == child(mcp_error, "result", "structuredContent", "error")["code"]
            == "API004"
        )
    assert saved.reads == reads
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh", [False, True])
async def test_matrix_http_cli_mcp(
    database: Database, api_capture: Capture, preparer: DeploymentPreparer, fresh: bool
) -> None:
    provider = Harness()
    if fresh:
        identity = (await deploy(database, api_capture, preparer))[0]
        app = live_app(database, api_capture, provider)
        saved = None
    else:
        saved = await recorded(database, attempts_per_step=(1,) * 8)
        identity = saved.request.cases[0].baseline_run_id
        app = create_application(
            StaticTokenAuthenticator({}, database),
            api_capture.diagnostics,
            AuthorityClock(),
            RequestIds(),
            run_result=RunResultRoute(database, saved.read),
            benchmark_provider=provider,
        )
    path = PATH.format(run=identity)
    async with (
        running_app(app) as origin,
        httpx.AsyncClient(base_url=origin, trust_env=False) as client,
    ):
        cases = await examples(client, (identity,))
        if saved is None:
            operation = live(cases, provider)
            operation.pop("limits")
        else:
            operation = recorded_matrix(saved, cases[0])
        preview = await send(client, path, "preview", operation)
        assert preview.status_code == 200, preview.text
        digest = preview.json()["entry"]["matrix"]["plan_digest"]
        command: JsonObject = {
            "key": "run",
            "operation": operation
            | {
                "action": "matrix_run",
                "plan_digest": digest,
                "accept_unknown_or_over": True,
                "authorize_spend": fresh,
            },
        }

        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        try:
            response = await client.post(path, json=command, headers=HEADERS)
            cli, mcp = await matrix_clients(origin, session, identity, command)
        finally:
            code, stderr = await session.close()

    assert response.status_code == 200, response.text
    assert code == cli.code == 0, stderr
    assert (
        response.json()
        == json.loads(cli.stdout)
        == child(mcp, "result", "structuredContent")
    )
    report = response.json()["entry"]["matrix"]
    assert report["state"] == "finished"
    assert report["limits"]["max_attempts"] == (4 if fresh else 64)
    if fresh:
        assert report["mode"] == "live"
        assert len(provider.calls) == 6
    else:
        assert report["mode"] == "recorded"
        assert report["without_model"] == 0
        assert report["scores"][0]["human_minutes"] == "3"
        assert not provider.calls


def test_provider_requires_an_explicit_profile_catalog_and_public_endpoint() -> None:
    settings = {
        "KORA_BENCHMARK_URL": "https://inference.example/benchmark",
        "KORA_BENCHMARK_TOKEN": "private-canary",
        "KORA_BENCHMARK_PROFILES": (
            '[{"name":"lean","model":"small","harness":"pi",'
            '"effort":"low","subscription":true}]'
        ),
    }

    configured = configured_benchmark(settings)

    assert configured
    assert configured.profiles[0].estimated_usd is None
    assert "private-canary" not in repr(configured)
    assert configured_benchmark({}) is None
    for invalid in (
        {"KORA_BENCHMARK_TOKEN": ""},
        {"KORA_BENCHMARK_URL": "https://127.0.0.1/"},
        {"KORA_BENCHMARK_PROFILES": "[]"},
        {
            "KORA_BENCHMARK_PROFILES": settings["KORA_BENCHMARK_PROFILES"].replace(
                "true", 'true,"estimated_usd":"0"'
            )
        },
    ):
        with pytest.raises(ValueError, match="invalid benchmark configuration"):
            configured_benchmark(settings | invalid)
