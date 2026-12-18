import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import pytest

from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import captured
from kora.db.connection import Database
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.models.errors import ApiErrorEnvelope, BacklogDetails
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.observability import Level, LoggingSettings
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
from tests.api.support import lifespan, storage_dir
from tests.cli.test_compile_command import compile_json
from tests.db.closing import ConnectionLedger
from tests.measurements.independent_run_history import (
    check_history,
    check_new_mark,
    rescan,
)
from tests.measurements.test_metadata_database_lifetime import StatementCounter
from tests.plugins.harness.codex.test_personal import server

__all__ = ["preparer", "storage_dir"]

GRAPH = """
from kora.artifacts import StructuredOutput
from kora import graph, node

@graph(namespace="default", runtime="local")
def targets() -> None:
    _check = node.agent(
        "check",
        harness="codex",
        prompt="Return the supplied target as the checked field.",
        inputs={"data": "$params"},
        output={"summary": StructuredOutput},
        output_schema={
            "type": "object",
            "properties": {"checked": {"type": "string"}},
            "required": ["checked"],
            "additionalProperties": False,
        },
    )
"""


def report(size: int, phase: str, start: float, **values: int | float) -> None:
    row = dict(
        size=size, phase=phase, seconds=round(perf_counter() - start, 3), **values
    )
    sys.stdout.write(json.dumps(row) + "\n")
    sys.stdout.flush()


async def submit(operator: KoraClient, version: str, size: int) -> dict[str, str]:
    targets: dict[str, str] = {}
    start = perf_counter()
    for i in range(size):
        target = f"target-{i}"
        request = TriggerRequest(
            params=OpaqueObject({"target": target}), graph_version=version
        )
        accepted = (
            await operator.trigger("default", "targets", request, target)
        ).response
        assert isinstance(accepted, AcceptedRun)
        assert accepted.graph_version_id == version
        assert accepted.run_id not in targets
        targets[accepted.run_id] = target
        if i == size - 1:
            replay = await operator.trigger("default", "targets", request, target)
            assert replay.response == accepted
    if size == 1000:
        overflow = TriggerRequest(
            params=OpaqueObject({"target": "overflow"}), graph_version=version
        )
        with pytest.raises(ApiError) as refused:
            await operator.trigger("default", "targets", overflow, "overflow")
        assert refused.value.status == 409
        error = ApiErrorEnvelope.model_validate(refused.value.body).error
        assert isinstance(error.details, BacklogDetails)
        assert error.details.used == error.details.limit == size
    report(size, "submitted", start, accepted=len(targets))
    return targets


@pytest.mark.measurement
@pytest.mark.asyncio
@pytest.mark.parametrize("size", [10, 100, 1000])
@pytest.mark.parametrize("slots", [1, 4])
async def test_independent_runs(
    slots: int, size: int, storage_dir: Path, preparer: DeploymentPreparer
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    source = storage_dir / "graph.py"
    source.write_text(GRAPH)
    compiled = await compile_json(source)
    assert compiled.code == 0
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    deploy = DeployRequest(graph="targets", ir=OpaqueObject(ir), resources=())
    attempts: dict[str, str] = {}
    completed: asyncio.Queue[float] = asyncio.Queue()
    bad_target = f"target-{size // 2}"
    turn_seconds = 0.0
    barrier = storage_dir / "started"
    barrier.mkdir()
    started: set[str] = set()
    channels: set[int] = set()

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
        nonlocal turn_seconds
        start = perf_counter()
        assert closure is not None
        params = ObjectReader(
            prompt.split("Input data (JSON)\n")[1], allow_whitespace=True
        ).object()
        target = params["target"]
        assert isinstance(target, str)
        assert target not in started
        started.add(target)
        answer = {"checked": None if target == bad_target else target}
        with TemporaryDirectory(dir=storage_dir) as directory:
            root = Path(directory)
            home, workspace = root / "home", root / "workspace"
            home.mkdir()
            gate = server(
                root,
                home,
                workspace,
                "complete",
                prompt=prompt,
                schema=output_schema,
                answer=json.dumps(answer),
                barrier=(str(barrier), slots) if len(started) <= slots else None,
            )
            result = await run_gated_chatgpt_turn(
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
        assert gate.closed
        assert gate.returncode == 0
        assert closure.evidence is not None
        assert not root.exists()
        turn_seconds += perf_counter() - start
        return result

    class RecordedWorker(PersonalWorker):
        capacity = slots
        turn = staticmethod(recorded_turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            run_id = "run_" + claim.run_id
            assert run_id not in attempts
            assert claim.params == {"target": targets[run_id]}
            assert "gv_" + claim.execution_context.graph_version_id == version
            attempts[run_id] = claim.attempt_id
            channels.add(id(self.channel))
            start = perf_counter()
            await super().execute(client, claim)
            completed.put_nowait(perf_counter() - start)

    class RecordedService(PersonalService):
        worker_type = RecordedWorker

        def process_identity(self) -> IdentityObservation:
            actual = super().process_identity()
            assert actual.process is not None
            leader = actual.process.identity.model_copy(update={"leads_group": True})
            return replace(actual, process=replace(actual.process, identity=leader))

    with captured(
        COMPONENT, LoggingSettings(level=Level.WARNING), "scale", clock.now
    ) as logs:
        database = Database(settings, observe_sqlite_serving=True)
        ledger = ConnectionLedger(database)
        counter = StatementCounter(database)
        try:
            service = RecordedService(
                database, storage_dir / "unused", clock, logs.diagnostics
            )
            app = service.application(preparer)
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
                targets = await submit(operator, version, size)
                start = perf_counter()
                before = ledger.checkouts
                statements = counter.statements
                worker_seconds = 0.0
                async with asyncio.TaskGroup() as group:
                    group.create_task(service.run())
                    try:
                        for count in range(1, size + 1):
                            worker_seconds += await asyncio.wait_for(
                                completed.get(), 180
                            )
                            if count in (1, 2, 5, 10, size) or count % 25 == 0:
                                report(
                                    size,
                                    "completed",
                                    start,
                                    count=count,
                                    worker_seconds=round(worker_seconds, 3),
                                    statements=counter.statements - statements,
                                    turn_seconds=round(turn_seconds, 3),
                                    checkouts=ledger.checkouts - before,
                                )
                    finally:
                        service.stop()

                assert len(channels) == slots
                assert len(list(barrier.iterdir())) == slots
                assert started == set(targets.values())
                assert attempts.keys() == targets.keys()
                assert len(set(attempts.values())) == size
                for sweep in (1, 2):
                    start = perf_counter()
                    before = ledger.checkouts
                    statements = counter.statements
                    marked = await rescan(service)
                    report(
                        size,
                        "rescan",
                        start,
                        sweep=sweep,
                        marked=len(marked),
                        checkouts=ledger.checkouts - before,
                        statements=counter.statements - statements,
                    )
                    if sweep == 2:
                        assert not marked
                failure = next(
                    key for key, value in targets.items() if value == bad_target
                )
                await check_new_mark(service, failure.removeprefix("run_"))
                start = perf_counter()
                successes: set[str] = set()
                for run_id, target in targets.items():
                    if target == bad_target:
                        with pytest.raises(ApiError) as unavailable:
                            await operator.get_run_result("default", run_id)
                        assert unavailable.value.status == 404
                        continue
                    result = (await operator.get_run_result("default", run_id)).document
                    assert result["run_id"] == run_id
                    assert result["graph_version_id"] == version
                    assert result["attempt_id"] == attempts[run_id]
                    assert result["status"] == "succeeded"
                    assert result["output"] == {"checked": target}
                    successes.add(target)
                assert len(successes) == size - 1
                waits, peak = await check_history(database, attempts, failure, slots)
                report(
                    size,
                    "verified",
                    start,
                    successes=len(successes),
                    failures=1,
                    capacity_waits=waits,
                    peak_slots=peak,
                    concurrent_peers=len(list(barrier.iterdir())),
                )
        finally:
            await database.close_sqlite_serving()
    assert ledger.outstanding == database.units_in_flight() == 0
    assert ledger.opened == ledger.closed
    assert completed.empty()
