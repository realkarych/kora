import asyncio
import json
import sys
from pathlib import Path
from time import perf_counter

import pytest

from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import captured
from kora.db.connection import Database
from kora.models.errors import ApiErrorEnvelope, BacklogDetails
from kora.models.graphs import OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.observability import Level, LoggingSettings
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_exchange import PersonalClient
from kora.standalone.personal_worker import PersonalWorker
from tests.api.deployment_cases import preparer
from tests.api.support import lifespan, storage_dir
from tests.api.target_slots import TargetReplies, TargetService, target_graph
from tests.db.closing import ConnectionLedger
from tests.measurements.independent_run_history import (
    check_history,
    check_new_mark,
    rescan,
)
from tests.measurements.test_metadata_database_lifetime import StatementCounter

__all__ = ["preparer", "storage_dir"]


def report(size: int, phase: str, start: float, **values: int | float) -> None:
    row = dict(
        size=size, phase=phase, seconds=round(perf_counter() - start, 3), **values
    )
    sys.stdout.write(json.dumps(row) + "\n")
    sys.stdout.flush()


async def submit(
    operator: KoraClient, version: str, size: int, slots: int
) -> dict[str, str]:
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
    report(size, "submitted", start, slots=slots, accepted=len(targets))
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
    deploy = await target_graph(storage_dir)
    attempts: dict[str, str] = {}
    completed: asyncio.Queue[float] = asyncio.Queue()
    bad_target = f"target-{size // 2}"
    replies = TargetReplies(storage_dir, slots, bad_target)
    channels: dict[asyncio.Task[object], int] = {}

    class RecordedWorker(PersonalWorker):
        capacity = slots
        turn = staticmethod(replies.turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            run_id = "run_" + claim.run_id
            assert run_id not in attempts
            assert claim.params == {"target": targets[run_id]}
            assert "gv_" + claim.execution_context.graph_version_id == version
            attempts[run_id] = claim.attempt_id
            owner = asyncio.current_task()
            assert owner is not None
            assert channels.setdefault(owner, id(self.channel)) == id(self.channel)
            assert len(channels) <= slots
            start = perf_counter()
            await super().execute(client, claim)
            assert self.channel.delivery is None
            assert self.channel.report is None
            completed.put_nowait(perf_counter() - start)

    class RecordedService(TargetService):
        worker_type = RecordedWorker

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
                targets = await submit(operator, version, size, slots)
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
                                    slots=slots,
                                    count=count,
                                    worker_seconds=round(worker_seconds, 3),
                                    statements=counter.statements - statements,
                                    turn_seconds=round(replies.seconds, 3),
                                    checkouts=ledger.checkouts - before,
                                )
                    finally:
                        service.stop()

                assert len(channels) == len(set(channels.values())) == slots
                assert all(task.done() for task in channels)
                assert len(list(replies.barrier.iterdir())) == slots
                assert replies.started == set(targets.values())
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
                        slots=slots,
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
                        assert unavailable.value.status == 409
                        continue
                    result = (await operator.get_run_result("default", run_id)).document
                    assert result["run_id"] == run_id
                    assert result["graph_version_id"] == version
                    assert result["attempt_id"] == "att_" + attempts[run_id]
                    assert result["status"] == "succeeded"
                    assert result["output"] == {"checked": target}
                    successes.add(target)
                assert len(successes) == size - 1
                waits, peak = await check_history(database, attempts, failure, slots)
                report(
                    size,
                    "verified",
                    start,
                    slots=slots,
                    successes=len(successes),
                    failures=1,
                    capacity_waits=waits,
                    peak_slots=peak,
                    concurrent_peers=len(list(replies.barrier.iterdir())),
                )
        finally:
            await database.close_sqlite_serving()
    assert ledger.outstanding == database.units_in_flight() == 0
    assert ledger.opened == ledger.closed
    assert completed.empty()
