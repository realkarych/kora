import asyncio
import json
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.serving import ServingFailure
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import attempt, attempt_dispatcher
from kora.models.first_agent import prepare_personal_request
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.run_cancellation import CancelRunRequest
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.protocols.time import SystemClock
from kora.protocols.worker_heartbeats import HeartbeatResponse, WorkerHeartbeat
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_exchange import PersonalChannel, PersonalClient
from kora.standalone.personal_worker import PersonalWorker
from tests.api.deployment_cases import preparer
from tests.api.private_registration_support import registration
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.target_slots import TargetReplies, TargetService, target_graph
from tests.api.worker_cancellation import CancelAtHeartbeat
from tests.db.closing import ConnectionLedger
from tests.scheduler.test_first_claim_scheduler import held_sql

__all__ = ["api_capture", "preparer", "storage_dir"]


async def submit_three(operator: KoraClient, deploy: DeployRequest) -> dict[str, str]:
    version = (await operator.deploy("default", deploy)).response.graph_version_id
    targets: dict[str, str] = {}
    for target in ("a", "b", "c"):
        request = TriggerRequest(
            params=OpaqueObject({"target": target}), graph_version=version
        )
        accepted = (
            await operator.trigger("default", "targets", request, target)
        ).response
        assert isinstance(accepted, AcceptedRun)
        targets[accepted.run_id.removeprefix("run_")] = target
    assert len(targets) == 3
    return targets


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [False, True])
async def test_two_slots_isolate_failed_output_and_refuse_foreign_seal(
    storage_dir: Path,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    refusal: bool,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await target_graph(storage_dir)
    replies = TargetReplies(storage_dir, 1 if refusal else 2)
    received: list[WorkerClaim] = []
    ready = asyncio.Event()
    rejected = asyncio.Event()
    finished = asyncio.Event()
    completed: set[str] = set()
    failures: list[int] = []

    class Pair(PersonalWorker):
        capacity = 2
        turn = staticmethod(replies.turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            received.append(claim)
            if len(received) == 1:
                if refusal:
                    await ready.wait()
                    peer = received[1]
                    request = prepare_personal_request(
                        peer, self.installation, version=CODEX_VERSION
                    )
                    try:
                        await client.transition(
                            peer.attempt_id, "seal", request.payload
                        )
                    except ApiError as error:
                        failures.append(error.status)
                        rejected.set()
                        raise
                    pytest.fail("foreign seal was accepted")
                replies.bad_target = targets[claim.run_id]
            elif len(received) == 2 and refusal:
                ready.set()
                await rejected.wait()
            await super().execute(client, claim)
            completed.add(claim.run_id)
            if completed == targets.keys():
                finished.set()

    class Service(TargetService):
        worker_type = Pair

    database = Database(settings, observe_sqlite_serving=True)
    ledger = ConnectionLedger(database)
    service = Service(database, storage_dir / "unused", clock, api_capture.diagnostics)
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            await service.recover()
            targets = await submit_three(operator, deploy)

            async with asyncio.timeout(60):
                if refusal:
                    with pytest.RaisesGroup(pytest.RaisesGroup(ApiError)):
                        await service.run()
                else:
                    async with asyncio.TaskGroup() as group:
                        group.create_task(service.run())
                        try:
                            await finished.wait()
                        finally:
                            service.stop()
            with pytest.raises(ApiError) as missing:
                await operator.get_run_result("default", "run_" + received[0].run_id)
            served = {
                claim.run_id: (
                    await operator.get_run_result("default", "run_" + claim.run_id)
                ).document
                for claim in received[1:]
            }
            async with database.read_transaction() as reader:
                grants = (
                    await reader.execute(
                        select(
                            attempt.c.id,
                            attempt.c.status,
                            attempt_dispatcher.c.closed_at,
                        ).join(
                            attempt_dispatcher,
                            attempt_dispatcher.c.attempt_id == attempt.c.id,
                        )
                    )
                ).all()
    finally:
        await database.close_sqlite_serving()

    assert missing.value.status == 409
    assert json.loads(missing.value.content)["error"]["details"] == {
        "reason": "run_in_progress" if refusal else "run_failed",
        "next_action": "check_runs_or_events",
    }
    assert failures == ([409] if refusal else [])
    assert len(received) == len(grants) == (2 if refusal else 3)
    assert len({claim.run_id for claim in received}) == len(grants)
    assert set(served) == completed - {received[0].run_id}
    assert len(list(replies.barrier.iterdir())) == replies.slots
    for claim in received[1:]:
        assert served[claim.run_id]["attempt_id"] == "att_" + claim.attempt_id
        assert served[claim.run_id]["output"] == {"checked": targets[claim.run_id]}
    first_status = "claimed" if refusal else "failed"
    for key, status, closed in grants:
        failed = key == received[0].attempt_id
        assert status == (first_status if failed else "succeeded")
        assert (closed is None) == (failed and refusal)
    assert ledger.outstanding == database.units_in_flight() == 0
    assert ledger.opened == ledger.closed


@pytest.mark.asyncio
async def test_stop_interrupts_both_live_turns_and_closes_their_grants(
    storage_dir: Path, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await target_graph(storage_dir)
    replies = TargetReplies(storage_dir, 2, interrupt=True)
    claimed = asyncio.Barrier(2)

    async def wait_for_turns(count: int) -> None:
        while len(list(replies.barrier.iterdir())) < count:
            await asyncio.sleep(0.01)

    class Pair(PersonalWorker):
        capacity = 2
        turn = staticmethod(replies.turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            if await claimed.wait() == 1:
                await wait_for_turns(1)
            await super().execute(client, claim)

    class Service(TargetService):
        worker_type = Pair

    database = Database(settings, observe_sqlite_serving=True)
    ledger = ConnectionLedger(database)
    service = Service(database, storage_dir / "unused", clock, api_capture.diagnostics)
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            await service.recover()
            targets = await submit_three(operator, deploy)

            async with asyncio.timeout(60), asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    await wait_for_turns(2)
                finally:
                    service.stop()
            async with database.read_transaction() as reader:
                grants = (
                    await reader.execute(
                        select(
                            attempt.c.id,
                            attempt.c.status,
                            attempt.c.execution_state,
                            attempt.c.lease_owner,
                            attempt.c.lease_until,
                            attempt_dispatcher.c.closed_at,
                            attempt_dispatcher.c.evidence,
                        ).join(
                            attempt_dispatcher,
                            attempt_dispatcher.c.attempt_id == attempt.c.id,
                        )
                    )
                ).all()
            for run_id, target in targets.items():
                with pytest.raises(ApiError) as missing:
                    await operator.get_run_result("default", "run_" + run_id)
                page = (
                    await operator.list_run_events("default", "run_" + run_id)
                ).response
                failed = [item for item in page.items if item.kind.endswith(".failed")]

                assert missing.value.status == 409
                assert json.loads(missing.value.content)["error"]["details"] == {
                    "reason": "run_failed"
                    if target in replies.started
                    else "run_in_progress",
                    "next_action": "check_runs_or_events",
                }
                if target in replies.started:
                    assert [item.kind for item in failed] == [
                        "run.failed",
                        "node.failed",
                        "attempt.failed",
                    ]
                    assert all(item.reason == "worker_shutdown" for item in failed)
                else:
                    assert failed == []
    finally:
        await database.close_sqlite_serving()

    assert len(replies.started) == len(grants) == 2
    assert replies.interrupted == replies.started
    assert len({row.id for row in grants}) == 2
    for row in grants:
        assert row.status == "failed"
        assert row.execution_state == "stopped"
        assert row.lease_owner is row.lease_until is None
        assert row.closed_at is not None
        assert row.evidence is not None
    assert ledger.outstanding == database.units_in_flight() == 0
    assert ledger.opened == ledger.closed


@pytest.mark.asyncio
async def test_installed_turn_cannot_request_extra_slots(
    storage_dir: Path, api_capture: Capture
) -> None:
    class ExtraSlot(PersonalWorker):
        capacity = 2

    class Service(TargetService):
        worker_type = ExtraSlot

    clock = SystemClock()
    settings, _ = prepare_directory(storage_dir)
    database = Database(settings, observe_sqlite_serving=True)

    try:
        with pytest.raises(ServingFailure):
            Service(database, storage_dir / "unused", clock, api_capture.diagnostics)
    finally:
        await database.close_sqlite_serving()

    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_poll_observes_completion_after_candidate_discovery(
    storage_dir: Path, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await target_graph(storage_dir)
    replies = TargetReplies(storage_dir, 1)
    database = Database(settings, observe_sqlite_serving=True)
    finished = asyncio.Event()
    active = asyncio.Event()

    class Pair(PersonalWorker):
        capacity = 2
        turn = staticmethod(replies.turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            active.set()
            await read.wait()
            await super().execute(client, claim)
            release.set()
            finished.set()

    class Service(TargetService):
        worker_type = Pair

    service = Service(database, storage_dir / "unused", clock, api_capture.diagnostics)
    app = service.application(preparer)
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
            request = TriggerRequest(
                params=OpaqueObject({"target": "only"}), graph_version=version
            )
            accepted = (
                await operator.trigger("default", "targets", request, "only")
            ).response
            assert isinstance(accepted, AcceptedRun)

            async with (
                asyncio.timeout(40),
                held_sql(
                    database.reader_engine,
                    lambda sql, _: (
                        active.is_set()
                        and "INDEXED BY ix_attempt_claim_candidate" in sql
                        and "id >" not in sql
                    ),
                ) as (read, release),
                asyncio.TaskGroup() as tasks,
            ):
                tasks.create_task(service.run())
                try:
                    await finished.wait()
                finally:
                    service.stop()
            result = (
                await operator.get_run_result("default", accepted.run_id)
            ).document
    finally:
        await database.close_sqlite_serving()

    assert result["output"] == {"checked": "only"}
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_personal_worker_reuses_slot_after_unstarted_and_closed_cancellations(
    storage_dir: Path, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await target_graph(storage_dir)
    replies = TargetReplies(storage_dir, 1)
    attempts: list[str] = []
    receipts: list[str] = []

    class Worker(PersonalWorker):
        turn = staticmethod(replies.turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            attempts.append(claim.attempt_id)
            run_id = "run_" + claim.run_id

            async def cancel() -> None:
                page = await operator.preview_run_cancellation("default", run_id)
                receipt = await operator.cancel_run(
                    "default", run_id, CancelRunRequest(revision=page.response.revision)
                )
                receipts.append(receipt.response.status)

            if len(attempts) == 1:
                await cancel()
            elif len(attempts) == 2:
                client = CancelAtHeartbeat(client, cancel)
            await super().execute(client, claim)
            if len(attempts) == 3:
                service.stop()

    class Service(TargetService):
        worker_type = Worker

    database = Database(settings, observe_sqlite_serving=True)
    service = Service(database, storage_dir / "unused", clock, api_capture.diagnostics)
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            await service.recover()
            await submit_three(operator, deploy)

            async with asyncio.timeout(45):
                await service.run()
            async with database.read_transaction() as reader:
                states = dict(
                    (await reader.execute(select(attempt.c.id, attempt.c.status))).all()
                )
    finally:
        await database.close_sqlite_serving()

    assert receipts == ["cancellation_requested", "cancelled"]
    assert len(replies.started) == 2
    assert [states[key] for key in attempts] == ["cancelled", "cancelled", "succeeded"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_attempt_cancellation_takes_precedence_over_monitor_failure(
    storage_dir: Path, api_capture: Capture, cancelled: bool
) -> None:
    class FailedMonitor(PersonalClient):
        async def heartbeat_attempt(
            self, attempt_id: str, heartbeat: WorkerHeartbeat
        ) -> HeartbeatResponse:
            raise RuntimeError("monitor failed")

    class Worker(PersonalWorker):
        async def run_attempt(self, client: PersonalClient) -> None:
            heartbeat = WorkerHeartbeat(lease_epoch=1, dispatcher_id="dispatcher")
            async with (
                asyncio.timeout(5),
                self._attempt_stop(client, "attempt", heartbeat) as stop,
            ):
                await stop.wait()
                if cancelled:
                    raise asyncio.CancelledError("attempt cancelled")

    class Service(TargetService):
        def worker(self, recovery: AsyncExitStack) -> Worker:
            process = self.process_identity().process
            assert process is not None
            return Worker(
                self.executable,
                storage_dir,
                self._installation(),
                registration(process.identity),
                PersonalChannel(),
                self.clock,
                self.stop_requested,
                recovery,
            )

    settings, _ = prepare_directory(storage_dir)
    database = Database(settings)
    failure = asyncio.CancelledError if cancelled else RuntimeError
    async with AsyncExitStack() as recovery:
        recovery.push_async_callback(database.close)
        service = Service(
            database, storage_dir / "unused", SystemClock(), api_capture.diagnostics
        )
        worker = service.worker(recovery)
        client = await recovery.enter_async_context(
            FailedMonitor("http://127.0.0.1", "unused")
        )

        with pytest.raises(failure) as raised:
            await worker.run_attempt(client)

    assert str(raised.value) == ("attempt cancelled" if cancelled else "monitor failed")


@pytest.mark.asyncio
async def test_attempt_stop_waits_for_in_flight_monitor_heartbeat_before_exit(
    storage_dir: Path, api_capture: Capture
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    events: list[str] = []

    class SlowMonitor(PersonalClient):
        async def heartbeat_attempt(
            self, attempt_id: str, heartbeat: WorkerHeartbeat
        ) -> HeartbeatResponse:
            events.append("heartbeat_start")
            started.set()
            await release.wait()
            events.append("heartbeat_end")
            return HeartbeatResponse.model_validate(
                {
                    "lease_until": "2026-12-21T21:00:00Z",
                    "desired_state": "run",
                    "mode": "execute",
                    "permitted_actions": ["report_result"],
                    "grant_history_verified": None,
                }
            )

    class Worker(PersonalWorker):
        async def run_attempt(self, client: PersonalClient) -> None:
            heartbeat = WorkerHeartbeat(lease_epoch=1, dispatcher_id="dispatcher")
            async with self._attempt_stop(client, "attempt", heartbeat):
                await started.wait()
                asyncio.get_running_loop().call_later(0.05, release.set)
            events.append("context_exited")

    class Service(TargetService):
        def worker(self, recovery: AsyncExitStack) -> Worker:
            process = self.process_identity().process
            assert process is not None
            return Worker(
                self.executable,
                storage_dir,
                self._installation(),
                registration(process.identity),
                PersonalChannel(),
                self.clock,
                self.stop_requested,
                recovery,
            )

    settings, _ = prepare_directory(storage_dir)
    database = Database(settings)
    async with AsyncExitStack() as recovery:
        recovery.push_async_callback(database.close)
        service = Service(
            database, storage_dir / "unused", SystemClock(), api_capture.diagnostics
        )
        worker = service.worker(recovery)
        client = await recovery.enter_async_context(
            SlowMonitor("http://127.0.0.1", "unused")
        )

        async with asyncio.timeout(5):
            await worker.run_attempt(client)

    assert events == ["heartbeat_start", "heartbeat_end", "context_exited"]


@pytest.mark.asyncio
async def test_cancel_interrupts_live_personal_turn_and_closes_grant(
    storage_dir: Path, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await target_graph(storage_dir)
    replies = TargetReplies(storage_dir, 1, interrupt=True)
    retired = asyncio.Event()

    class Worker(PersonalWorker):
        turn = staticmethod(replies.turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            await super().execute(client, claim)
            assert self.channel.claim is None
            assert not self.stop.is_set()
            retired.set()

    class Service(TargetService):
        worker_type = Worker

    database = Database(settings, observe_sqlite_serving=True)
    service = Service(database, storage_dir / "unused", clock, api_capture.diagnostics)
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            await service.recover()
            await operator.deploy("default", deploy)
            accepted = (
                await operator.trigger(
                    "default",
                    "targets",
                    TriggerRequest(params=OpaqueObject({"target": "live"})),
                    "live",
                )
            ).response
            assert isinstance(accepted, AcceptedRun)
            run_id = accepted.run_id

            async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    while not any(replies.barrier.iterdir()):
                        await asyncio.sleep(0.01)
                    preview = await operator.preview_run_cancellation("default", run_id)
                    receipt = await operator.cancel_run(
                        "default",
                        run_id,
                        CancelRunRequest(revision=preview.response.revision),
                    )
                    await asyncio.wait_for(retired.wait(), 8)
                finally:
                    service.stop()
            history = (await operator.list_run_events("default", run_id)).response
            cost = (await operator.get_run_cost("default", run_id)).response
            async with database.read_transaction() as reader:
                grant = (
                    await reader.execute(
                        select(
                            attempt.c.status,
                            attempt.c.lease_owner,
                            attempt.c.lease_until,
                            attempt_dispatcher.c.closed_at,
                            attempt_dispatcher.c.evidence,
                        ).join(
                            attempt_dispatcher,
                            attempt_dispatcher.c.attempt_id == attempt.c.id,
                        )
                    )
                ).one()
    finally:
        await database.close_sqlite_serving()

    assert receipt.response.status == "cancellation_requested"
    assert replies.interrupted == replies.started == {"live"}
    assert grant.status == "cancelled"
    assert grant.lease_owner is grant.lease_until is None
    assert grant.closed_at is not None
    assert grant.evidence is not None
    assert cost.token_totals.input_tokens == 50
    assert all(item.reason != "worker_shutdown" for item in history.items)
    assert database.units_in_flight() == 0
