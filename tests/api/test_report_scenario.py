import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import artifact_version, attempt, node_instance, run, run_inputs
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.schedules import ScheduleCommand
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn
from kora.plugins.harness.codex.personal import PersonalClosure, run_gated_chatgpt_turn
from kora.plugins.storage.content_files import content_path
from kora.protocols.harness import EventSink
from kora.protocols.storage_models import ContentRef
from kora.runner.identity import IdentityObservation
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_exchange import PersonalClient
from kora.standalone.personal_service import PersonalService
from kora.standalone.personal_worker import PersonalWorker
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.cli.test_compile_command import compile_json
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.harness.codex.test_personal import server

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
async def test_weekly_report_runs_the_command_and_returns_only_final_results(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    friday = datetime(2026, 12, 18, 6, tzinfo=UTC)
    clock = AuthorityClock(friday - timedelta(minutes=1))
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    compiled = await compile_json(Path("examples/weekly-report/graph.py").resolve())
    assert compiled.code == 0
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    deploy = DeployRequest(graph="weekly_report", ir=OpaqueObject(ir), resources=())

    def batch(customer: str) -> OpaqueObject:
        return OpaqueObject(
            {
                "messages": [
                    {"id": "M1", "customer_id": "C1", "text": "Late delivery"},
                    {"id": "M2", "customer_id": customer, "text": "Missing parcel"},
                    {"id": "M3", "customer_id": "C1", "text": "Wrong price"},
                    {"id": "M4", "customer_id": "C1", "text": "Refund overdue"},
                ]
            }
        )

    params = batch("C2")
    answers = [
        [
            {"topic": "billing", "message_ids": ["M4", "M3"]},
            {"topic": "delivery", "message_ids": ["M2", "M1"]},
        ],
        [{"topic": "billing", "message_ids": ["M4", "M3", "M2", "M1"]}],
        [
            {"topic": "billing", "message_ids": ["M3", "M4"]},
            {"topic": "delivery", "message_ids": ["M1", "M5"]},
        ],
        [{"topic": "delivery", "message_ids": ["M1", "M2", "M3", "M4"]}],
        [{"topic": "delivery", "message_ids": ["M1", "M2", "M3", "M4"]}],
        [{"topic": "unknown", "message_ids": ["M1", "M2", "M3", "M4"]}],
    ]
    expected = [
        {
            "topics": [
                {"topic": "delivery", "customers": 2, "message_ids": ["M1", "M2"]},
                {"topic": "billing", "customers": 1, "message_ids": ["M3", "M4"]},
            ]
        },
        {
            "topics": [
                {
                    "topic": "billing",
                    "customers": 1,
                    "message_ids": ["M1", "M2", "M3", "M4"],
                }
            ]
        },
    ]
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []

    async def recorded_turn(
        *,
        executable: Path,
        prompt: str,
        output_schema: JsonObject,
        sink: EventSink,
        deadline: float,
        stop: asyncio.Event,
        closure: PersonalClosure | None = None,
    ) -> ChatGPTTurn:
        index = len(turns)
        turns.append(prompt)
        root = storage_dir / f"turn-{index}"
        root.mkdir(mode=0o700)
        home, workspace = root / "home", root / "workspace"
        home.mkdir()
        gate = server(
            root,
            home,
            workspace,
            "complete",
            prompt=prompt,
            schema=output_schema,
            answer=json.dumps({"groups": answers[index]}),
        )
        return await run_gated_chatgpt_turn(
            gate,
            home=home,
            workspace=workspace,
            prompt=prompt,
            output_schema=output_schema,
            sink=sink,
            deadline=deadline,
            stop=stop,
            closure=closure,
        )

    class RecordedWorker(PersonalWorker):
        turn = staticmethod(recorded_turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            await super().execute(client, claim)
            if claim.execution_context.kind == "agent" and len(turns) == 4:
                async with database.transaction() as writer:
                    await writer.execute(
                        update(run_inputs)
                        .where(run_inputs.c.run_id == claim.run_id)
                        .values(params=canonical_bytes(batch("C1")))
                    )
            if claim.execution_context.kind == "agent" and len(turns) == 5:
                async with database.read_transaction() as reader:
                    stored = await reader.scalar(
                        select(artifact_version.c.storage_ref).where(
                            artifact_version.c.attempt_id == claim.attempt_id,
                            artifact_version.c.output_name == "summary",
                        )
                    )
                assert isinstance(stored, str)
                ref = ContentRef.model_validate_json(stored)
                (service.root / "artifacts").joinpath(
                    *content_path(ref.address)
                ).unlink()
            delivered.put_nowait(claim)

    class RecordedService(PersonalService):
        worker_type = RecordedWorker

        def process_identity(self) -> IdentityObservation:
            actual = super().process_identity()
            assert actual.process is not None
            leader = actual.process.identity.model_copy(update={"leads_group": True})
            return replace(actual, process=replace(actual.process, identity=leader))

    database = Database(settings, observe_sqlite_serving=True)
    service = RecordedService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = service.application(preparer)
    runs: list[str] = []
    ranks: list[str] = []
    statuses: list[dict[str, str]] = []
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            await service.recover()
            published = await operator.deploy("default", deploy)
            [entry] = (await operator.list_launchable_graphs("default")).response.items
            card = (
                await operator.get_launchable_graph("default", entry.graph)
            ).response
            version = card.graph_version_id
            assert (
                version == entry.graph_version_id == published.response.graph_version_id
            )
            assert card.params_schema["required"] == ["messages"]
            duplicate: JsonObject = {
                "id": "M1",
                "customer_id": "C1",
                "text": "delivery",
            }
            for pos, invalid in enumerate(
                (
                    OpaqueObject({}),
                    OpaqueObject({"messages": [duplicate, duplicate]}),
                    OpaqueObject({**params, "private": "not permitted"}),
                )
            ):
                with pytest.raises(ApiError) as refused:
                    await operator.trigger(
                        "default",
                        "weekly_report",
                        TriggerRequest(params=invalid, graph_version=version),
                        f"bad-params-{pos}",
                    )
                assert refused.value.status == 422
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    for index in range(len(answers)):
                        start = await operator.trigger(
                            "default",
                            "weekly_report",
                            TriggerRequest(
                                params=batch("C1") if index == 1 else params,
                                graph_version=version,
                            ),
                            f"report-{index}",
                        )
                        accepted = start.response
                        assert isinstance(accepted, AcceptedRun)
                        runs.append(accepted.run_id)
                        agent = await asyncio.wait_for(delivered.get(), 40)
                        assert agent.node_path == "triage"
                        assert "run_" + agent.run_id == accepted.run_id
                        if index < len(answers) - 1:
                            command = await asyncio.wait_for(delivered.get(), 40)
                            assert command.node_path == "rank"
                            assert command.run_id == agent.run_id
                            ranks.append(command.attempt_id)
                    weekly = ScheduleCommand(
                        action="set",
                        namespace="default",
                        graph="weekly_report",
                        graph_version=version,
                        day="fri",
                        time="09:00",
                        timezone="Europe/Moscow",
                        params=params,
                    )
                    scheduled = await operator.schedule(weekly)
                    assert scheduled.response.items[0].next_fire_at == friday
                    answers.append(answers[0])
                    clock.moment = friday
                    triage = await asyncio.wait_for(delivered.get(), 40)
                    rank = await asyncio.wait_for(delivered.get(), 40)
                    shown = await operator.schedule(
                        ScheduleCommand(
                            action="show", namespace="default", graph="weekly_report"
                        )
                    )
                    last = shown.response.items[0].last
                    assert last is not None
                    assert last.run_id is not None
                    assert triage.run_id == rank.run_id == last.run_id[4:]
                    report = await operator.get_run_result("default", last.run_id)
                    assert report.response.output == expected[0]
                    assert report.response.graph_version_id == version
                finally:
                    service.stop()

            for index, run_id in enumerate(runs):
                async with database.read_transaction() as connection:
                    statuses.append(
                        {
                            row.node_path: row.status
                            for row in await connection.execute(
                                select(
                                    node_instance.c.node_path, node_instance.c.status
                                ).where(node_instance.c.run_id == run_id[4:])
                            )
                        }
                    )
                    status = await connection.scalar(
                        select(run.c.status).where(run.c.id == run_id[4:])
                    )
                if index >= len(expected):
                    assert status == "failed"
                    with pytest.raises(ApiError) as failure:
                        await operator.get_run_result("default", run_id)
                    assert failure.value.status == 404
                    continue
                assert status == "succeeded"
                result = (await operator.get_run_result("default", run_id)).response
                assert result.run_id == run_id
                assert result.graph_version_id == version
                assert result.node_path == "rank"
                assert result.attempt_id == ranks[index]
                assert result.output == expected[index]
                (usage,) = result.usage
                assert usage.billing_class == "subscription"
                assert usage.model == "fixture"
                assert (
                    usage.input_tokens,
                    usage.cached_input_tokens,
                    usage.cache_creation_tokens,
                    usage.output_tokens,
                    usage.reasoning_tokens,
                ) == (50, 20, 30, 10, 4)
                assert result.usage_coverage.completeness == "partial"
                assert not usage.source

            async with database.transaction() as writer:
                other = await writer.scalar(
                    select(attempt.c.input_bindings).where(attempt.c.id == ranks[1])
                )
                assert isinstance(other, str)
                await writer.execute(
                    update(attempt)
                    .where(attempt.c.id == ranks[0])
                    .values(input_bindings=other)
                )

            with pytest.raises(ApiError) as mixed:
                await operator.get_run_result("default", runs[0])
            intact = await operator.get_run_result("default", runs[1])

            assert mixed.value.status == 503
            assert intact.response.output == expected[1]
    finally:
        await database.close_sqlite_serving()

    assert delivered.empty()
    assert len(turns) == len(answers)
    assert statuses == [
        {"triage": "succeeded", "rank": "succeeded"},
        {"triage": "succeeded", "rank": "succeeded"},
        {"triage": "succeeded", "rank": "failed"},
        {"triage": "succeeded", "rank": "failed"},
        {"triage": "succeeded", "rank": "failed"},
        {"triage": "failed", "rank": "upstream_failed"},
    ]
