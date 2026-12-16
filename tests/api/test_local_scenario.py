import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import func, select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import artifact_version, attempt, usage_record
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn
from kora.plugins.harness.codex.personal import PersonalClosure, run_gated_chatgpt_turn
from kora.protocols.harness import EventSink
from kora.protocols.time import SystemClock
from kora.runner.identity import IdentityObservation
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_exchange import PersonalClient
from kora.standalone.personal_service import PersonalService
from kora.standalone.personal_worker import PersonalWorker
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.cli.test_compile_command import compile_json
from tests.plugins.harness.codex.test_personal import server

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
async def test_personal_worker_publishes_only_complete_schema_valid_turns(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    database = Database(settings, observe_sqlite_serving=True)
    compiled = await compile_json(Path("examples/feedback/graph.py").resolve())
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    deploy = DeployRequest(graph="feedback", ir=OpaqueObject(ir), resources=())
    delivered = asyncio.Event()
    observed: list[JsonObject] = []
    valid = {"M1": "delivery", "M2": "billing", "M3": "delivery", "M4": "billing"}
    inverse = {
        key: "delivery" if value == "billing" else "billing"
        for key, value in valid.items()
    }
    answers = [valid, inverse, {**valid, "M4": "unrecognized"}, valid]
    inputs = [
        {"M1": f"order {i} {{% raw %}}", "M2": "refund", "M3": "late", "M4": "fee"}
        for i in range(4)
    ]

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
        index = len(observed)
        data = ObjectReader(
            prompt.split("Input data (JSON)\n")[1], allow_whitespace=True
        ).object()
        observed.append(data)
        root = storage_dir / f"turn-{index}"
        root.mkdir(mode=0o700)
        home, workspace = root / "home", root / "workspace"
        home.mkdir()
        gate = server(
            root,
            home,
            workspace,
            "interrupted" if index == 3 else "complete",
            prompt=prompt,
            schema=output_schema,
            answer=json.dumps(answers[index]),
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
            delivered.set()

    class RecordedService(PersonalService):
        worker_type = RecordedWorker

        def process_identity(self) -> IdentityObservation:
            actual = super().process_identity()
            assert actual.process is not None
            leader = actual.process.identity.model_copy(update={"leads_group": True})
            return replace(actual, process=replace(actual.process, identity=leader))

    service = RecordedService(
        database,
        storage_dir / "unused",
        clock,
        api_capture.diagnostics,
    )
    app = service.application(preparer)
    runs: list[str] = []
    results: list[JsonObject] = []
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            await service.recover()
            version = (
                await operator.deploy("default", deploy)
            ).response.graph_version_id
            unsupported = deepcopy(ir)
            graph = unsupported["graph"]
            assert isinstance(graph, dict)
            nodes = graph["nodes"]
            assert isinstance(nodes, dict)
            triage = nodes["triage"]
            assert isinstance(triage, dict)
            config = triage["config"]
            assert isinstance(config, dict)
            invalid_configs: tuple[JsonObject, ...] = (
                {"output_schema": {"type": "number"}},
                {"prompt": "{{ data }}"},
                {"model": "unsupported"},
            )
            for invalid_config in invalid_configs:
                triage["config"] = {**config, **invalid_config}
                with pytest.raises(ApiError) as invalid:
                    await operator.deploy(
                        "default",
                        DeployRequest(
                            graph="feedback", ir=OpaqueObject(unsupported), resources=()
                        ),
                    )
                assert invalid.value.status == 422
            triage["config"] = config
            triage["limits"] = {"timeout": "1s"}
            with pytest.raises(ApiError) as deadline:
                await operator.deploy(
                    "default",
                    DeployRequest(
                        graph="feedback", ir=OpaqueObject(unsupported), resources=()
                    ),
                )
            assert deadline.value.status == 422
            with pytest.raises(ApiError) as too_large:
                await operator.trigger(
                    "default",
                    "feedback",
                    TriggerRequest(
                        params=OpaqueObject({"M1": "x" * 65536}), graph_version=version
                    ),
                    "over-limit",
                )
            assert too_large.value.status == 422
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    for i, params in enumerate(inputs):
                        delivered.clear()
                        start = await operator.trigger(
                            "default",
                            "feedback",
                            TriggerRequest(
                                params=OpaqueObject(params), graph_version=version
                            ),
                            f"run-{i}",
                        )
                        accepted = start.response
                        assert isinstance(accepted, AcceptedRun)
                        runs.append(accepted.run_id)
                        await asyncio.wait_for(delivered.wait(), 40)
                finally:
                    service.stop()
            for run in runs[:2]:
                results.append((await operator.get_run_result("default", run)).document)
            for run in runs[2:]:
                with pytest.raises(ApiError) as failed:
                    await operator.get_run_result("default", run)
                assert failed.value.status == 404
            async with database.read_transaction() as connection:
                statuses = (
                    (
                        await connection.execute(
                            select(attempt.c.status).order_by(attempt.c.id)
                        )
                    )
                    .scalars()
                    .all()
                )
                outputs = await connection.scalar(
                    select(func.count()).select_from(artifact_version)
                )
                usage = await connection.scalar(
                    select(func.count()).select_from(usage_record)
                )
    finally:
        await database.close_sqlite_serving()

    assert observed == inputs
    assert statuses == ["succeeded", "succeeded", "failed", "failed"]
    assert outputs == 4
    assert usage == 4
    assert [result["run_id"] for result in results] == runs[:2]
    assert [result["output"] for result in results] == [valid, inverse]
    assert all(result["graph_version_id"] == version for result in results)
