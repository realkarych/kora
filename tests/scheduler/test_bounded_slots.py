import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import attempt, node_instance, run, wait
from kora.engine.attempt_admission import AttemptAdmissionState
from kora.engine.cancellation import CancellationOutcome, cancel_pending_run
from kora.engine.locks import Scope, ScopeKind, TransitionLocks
from kora.engine.run_cancellation import RunCancellation
from kora.models.errors import ApiErrorCode
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.scheduler.loop import bounded_claim_scheduler, first_claim_scheduler
from kora.standalone.worker_dispatch import WorkerDispatch
from tests.api.claim_support import BEARER
from tests.api.claim_support import LIMITS as CLAIM_LIMITS
from tests.api.deployment_cases import GRAPH, NAMESPACE, preparer
from tests.api.scheduler_claim_support import (
    SchedulerClaimSetup,
    scheduler_claim_ir,
    scheduler_claim_setup,
)
from tests.api.support import api_capture
from tests.db.closing import ConnectionLedger
from tests.engine.admission_processing_support import process
from tests.engine.claim_support import state
from tests.engine.graph_output_cases import child
from tests.engine.lock_support import lock_inventory, wait_for_lock_waiter
from tests.scheduler.test_first_claim_scheduler import BOUND, held_sql, stop_on_sql

__all__ = ["api_capture", "preparer"]


async def submit_targets(
    setup: SchedulerClaimSetup, limit: str, *, count: int = 5
) -> dict[str, int]:
    ir = scheduler_claim_ir()
    nodes = child(ir, "graph", "nodes")
    del nodes["gate"], nodes["approve"]
    if limit != "max_concurrent":
        child(ir, "runtime")["concurrency"] = {limit: 3}
    deploy = DeployRequest(graph=GRAPH, ir=OpaqueObject(ir), resources=())
    targets: dict[str, int] = {}
    token = str(setup.user.request.authorization).removeprefix("Bearer ")
    async with KoraClient("http://127.0.0.1", token, asgi_app=setup.app) as client:
        version = (await client.deploy(NAMESPACE, deploy)).response.graph_version_id
        for i in range(count):
            request = TriggerRequest(
                params=OpaqueObject({"quantity": i}), graph_version=version
            )
            receipt = (
                await client.trigger(NAMESPACE, GRAPH, request, f"target-{i}")
            ).response
            assert isinstance(receipt, AcceptedRun)
            targets[receipt.run_id.removeprefix("run_")] = i
    assert len(targets) == count
    return targets


async def cancel(setup: SchedulerClaimSetup, run_id: str) -> CancellationOutcome:
    processor = setup.processor
    namespace_id = setup.user.principal.namespaces[0].namespace_id
    async with processor.database.transaction() as writer:
        locks = TransitionLocks(writer)
        await locks.acquire_run(run_id)
        graph_id = await writer.scalar(select(run.c.graph_id).where(run.c.id == run_id))
        assert isinstance(graph_id, str)
        await locks.acquire_scopes(
            (
                Scope(ScopeKind.GLOBAL),
                Scope(ScopeKind.NAMESPACE, (namespace_id,)),
                Scope(ScopeKind.GRAPH, (graph_id,)),
            )
        )
        result = await cancel_pending_run(
            writer,
            locks,
            setup.user.principal,
            namespace_id,
            graph_id,
            run_id,
            processor.clock,
            processor.identifiers,
        )
    return result.outcome


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit", ["max_running_nodes", "max_running_runs", "max_concurrent"]
)
async def test_four_runs_share_three_reservations_and_two_worker_slots(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture, limit: str
) -> None:
    setup = await scheduler_claim_setup(database, preparer, api_capture)
    ledger = ConnectionLedger(database)
    admission = replace(
        setup.processor,
        initial_root_only=True,
        global_limit=4,
        runtime_limit=3 if limit == "max_concurrent" else 4,
    )
    scheduler = bounded_claim_scheduler(admission)
    targets = await submit_targets(setup, limit)
    cancelled, _ = targets.popitem()
    registration = setup.registration.model_copy(update={"capacity": 2})
    second = setup.request.model_copy(update={"claim_id": "second"})
    third = setup.request.model_copy(update={"claim_id": "third"})

    removed = await cancel(setup, cancelled)
    repeated = await cancel(setup, cancelled)
    await scheduler.recover()
    await stop_on_sql(
        scheduler,
        database.writer_engine,
        lambda sql, _: sql.startswith("INSERT INTO wait "),
    )
    async with database.read_transaction() as reader:
        waiting, reason = (
            await reader.execute(select(wait.c.node_instance_id, wait.c.reason))
        ).one()
    async with KoraClient("http://127.0.0.1", BEARER, asgi_app=setup.app) as worker:
        owner = (await worker.register_worker(registration)).worker_id
        first = await worker.claim_worker(owner, setup.request)
        setup.clock.advance(60)
        peer = await worker.claim_worker(owner, second)
        full = await worker.claim_worker(owner, third)
        before = await state(database)
        replayed = await worker.claim_worker(owner, setup.request)
        after = await state(database)
        setup.clock.advance(61)
        restarted = bounded_claim_scheduler(admission, page_size=1)
        await restarted.recover()
        await restarted.recover()
        with pytest.raises(ApiError) as stale:
            await worker.claim_worker(owner, setup.request)
        live = await worker.claim_worker(owner, second)
        blocked = await process(admission, waiting)
    recovered = await state(database)

    assert removed is CancellationOutcome.APPLIED
    assert repeated is CancellationOutcome.UNCHANGED
    assert {row["run_id"] for row in recovered["node_instance"]} == targets.keys()
    assert len(before["attempt"]) == len(recovered["attempt"]) == 3
    assert reason["limit_name"] == limit
    assert reason["limit"] == reason["used"] == 3
    assert first.claim is not None
    assert peer.claim is not None
    assert first.claim.run_id != peer.claim.run_id
    assert first.claim.dispatcher_id != peer.claim.dispatcher_id
    for claim in (first.claim, peer.claim):
        assert claim.params == {"quantity": targets[claim.run_id]}
    assert full.claim is None
    assert replayed == first
    assert before == after
    assert stale.value.code == ApiErrorCode.STALE_GRANT
    assert live == peer
    assert blocked is AttemptAdmissionState.WAITING
    assert len(recovered["attempt_dispatcher"]) == 2
    assert [row["id"] for row in recovered["attempt"] if row["recovery_required"]] == [
        first.claim.attempt_id
    ]
    assert [row["kind"] for row in recovered["event"]].count(
        "attempt.recovery_required"
    ) == 1
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_last_slot_waits_for_commit_and_passes_to_peer_after_cancellation(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    setup = await scheduler_claim_setup(database, preparer, api_capture)
    ledger = ConnectionLedger(database)
    owner = replace(setup.processor, initial_root_only=True)
    targets = await submit_targets(setup, "max_concurrent", count=2)
    scheduler = first_claim_scheduler(owner)
    resumed = first_claim_scheduler(owner)
    prepared, notified = asyncio.Event(), asyncio.Event()
    scheduler.on_change = notified.set
    wakeups: list[int] = []

    def signal_prepared() -> bool:
        prepared.set()
        return False

    def wake_worker() -> None:
        wakeups.append(database.units_in_flight())
        resumed.stop()

    resumed.on_change = wake_worker

    await scheduler.recover()
    async with (
        asyncio.timeout(BOUND),
        held_sql(
            database.writer_engine,
            lambda sql, _: sql.startswith("INSERT INTO attempt "),
        ) as (inserted, release),
        asyncio.TaskGroup() as tasks,
    ):
        tasks.create_task(scheduler.run())
        await inserted.wait()
        scheduler.stop()
        async with database.read_transaction() as reader:
            nodes = node_instance.c
            winner, peer = (
                await reader.execute(select(nodes.run_id, nodes.id).order_by(nodes.id))
            ).all()
            visible = await reader.scalar(select(attempt.c.id))
        contender = tasks.create_task(
            replace(owner).process(
                peer.id,
                periodic_recheck=True,
                deadline=asyncio.get_running_loop().time() + BOUND,
                stopped=signal_prepared,
            )
        )
        await prepared.wait()
        await wait_for_lock_waiter(database)
        early_wake = notified.is_set()
        release.set()
    action = RunCancellation(
        setup.user.principal,
        NAMESPACE,
        winner.run_id,
        setup.clock.now,
        owner.identifiers,
        CLAIM_LIMITS,
    )
    async with database.read_snapshot() as reader:
        preview = await action.preview(reader, 0, 50)
        pending = (await reader.execute(select(wait))).mappings().one()
    async with database.transaction() as writer:
        outstanding = await action.apply(writer, preview.revision, "superseded")
    setup.clock.advance(owner.interval.total_seconds())
    async with asyncio.timeout(BOUND):
        await resumed.recover()
        await resumed.run()
    async with database.read_transaction() as reader:
        closed = (await reader.execute(select(wait))).mappings().one()
        statuses = list(
            await reader.execute(
                select(attempt.c.node_instance_id, attempt.c.status).order_by(
                    attempt.c.node_instance_id
                )
            )
        )
    async with KoraClient("http://127.0.0.1", BEARER, asgi_app=setup.app) as worker:
        registration = await worker.register_worker(setup.registration)
        granted = await worker.claim_worker(registration.worker_id, setup.request)

    assert visible is None
    assert not early_wake
    assert notified.is_set()
    assert contender.result() is AttemptAdmissionState.WAITING
    assert preview.attempts == 1
    assert pending["node_instance_id"] == peer.id
    assert pending["status"] == "open"
    assert pending["attempt_id"] is None
    assert outstanding == 0
    assert wakeups == [0]
    assert closed["id"] == pending["id"]
    assert closed["status"] == "satisfied"
    assert statuses == [(winner.id, "cancelled"), (peer.id, "created")]
    assert granted.claim is not None
    assert granted.claim.run_id == peer.run_id
    assert granted.claim.params == {"quantity": targets[peer.run_id]}
    assert await lock_inventory(database) == []
    assert ledger.outstanding == database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_installed_scheduler_keeps_single_slot(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    setup = await scheduler_claim_setup(database, preparer, api_capture)
    admission = replace(setup.processor, initial_root_only=True, global_limit=2)

    with pytest.raises(ValueError, match="single-slot"):
        first_claim_scheduler(admission)

    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_refused_registration_stops_waiting_slot_before_client_cleanup(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    setup = await scheduler_claim_setup(database, preparer, api_capture)
    registration = setup.registration.model_copy(update={"capacity": 2})
    dispatch = WorkerDispatch(
        registration, setup.processor.identifiers, asyncio.Event()
    )
    token = str(setup.user.request.authorization).removeprefix("Bearer ")
    cleanup = asyncio.Barrier(2)
    closed: list[bool] = []

    async def unexpected(claim: WorkerClaim) -> None:
        pytest.fail("an unauthorized registration returned a claim")

    async def slot() -> None:
        async with KoraClient("http://127.0.0.1", token, asgi_app=setup.app) as user:
            try:
                await dispatch.serve(user, user, unexpected)
            finally:
                await cleanup.wait()
                closed.append(True)

    async with asyncio.timeout(10):
        with pytest.RaisesGroup(ApiError):
            await dispatch.run(slot)
    saved = await state(database)

    assert len(closed) == 2
    assert not saved["worker"]
    assert database.units_in_flight() == 0
