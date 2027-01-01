import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select, text, update

from kora.db.connection import Database
from kora.db.tables import attempt, run, wait
from kora.engine.admission_processing import AdmissionProcessor
from kora.engine.attempt_admission import AttemptAdmissionState
from kora.engine.run_cancellation import StaleCancellation
from kora.ir.json import parse_json_object
from tests.db.closing import ConnectionLedger
from tests.db.test_run_input_parent import open_sqlite
from tests.engine.admission_processing_support import LIMITS, process
from tests.engine.admission_wait_support import INTERVAL
from tests.engine.attempt_admission_support import SELECTION
from tests.engine.graph_output_cases import child
from tests.engine.join_support import LOCAL, JoinCase, join_ir, prepared_graph_case
from tests.engine.test_claim_snapshot import PausedClaimRead
from tests.engine.test_run_cancellation import cancellation


async def waiting_pair(database: Database) -> tuple[JoinCase, AdmissionProcessor]:
    raw = join_ir("all_success", optional=False, slots=None, routed=False)
    child(raw, "graph", "nodes", "join").pop("depends_on")
    case = await prepared_graph_case(database, raw, "left", 1)
    owner = AdmissionProcessor(
        database,
        LIMITS,
        SELECTION,
        replace(LOCAL, personal=True),
        case.promotion.clock.now,
        case.promotion.identifiers,
        1,
        1,
        INTERVAL,
    )
    assert await process(owner, case.ids["left"]) is AttemptAdmissionState.QUEUED
    assert await process(owner, case.ids["right"]) is AttemptAdmissionState.WAITING
    case.promotion.clock.advance(INTERVAL.total_seconds())
    return case, owner


@pytest.mark.asyncio
async def test_unchanged_personal_wait_preserves_cancellation_preview(
    database: Database,
) -> None:
    case, owner = await waiting_pair(database)
    action = replace(await cancellation(database, case.worker), namespace="default")
    async with database.read_snapshot() as reader:
        before = await action.preview(reader, 0, 50)
    ledger = ConnectionLedger(database)

    outcome = await process(owner, case.ids["right"])
    checkouts = ledger.checkouts
    async with database.read_snapshot() as reader:
        after = await action.preview(reader, 0, 50)
    async with database.transaction() as writer:
        outstanding = await action.apply(writer, before.revision, "superseded")
    async with database.read_snapshot() as reader:
        final = await action.preview(reader, 0, 50)

    assert outcome is AttemptAdmissionState.REFUSED
    assert checkouts == 1
    assert before.cancellable
    assert before == after
    assert final.status == "cancelled"
    assert outstanding == 0
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_slot_release_queues_the_waiter_and_invalidates_the_old_preview(
    database: Database,
) -> None:
    case, owner = await waiting_pair(database)
    action = replace(await cancellation(database, case.worker), namespace="default")
    async with database.read_snapshot() as reader:
        preview = await action.preview(reader, 0, 50)
    ledger = ConnectionLedger(database)

    deferred = await process(owner, case.ids["right"])
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt)
            .where(attempt.c.node_instance_id == case.ids["left"])
            .values(status="succeeded")
        )
    admitted = await process(owner, case.ids["right"])
    async with database.read_snapshot() as reader:
        state = await reader.scalar(select(wait.c.status))
    with pytest.raises(StaleCancellation):
        async with database.transaction() as writer:
            await action.apply(writer, preview.revision, "superseded")

    assert deferred is AttemptAdmissionState.REFUSED
    assert admitted is AttemptAdmissionState.QUEUED
    assert state == "satisfied"
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_busy_slot_does_not_delay_run_expiry(database: Database) -> None:
    case, owner = await waiting_pair(database)
    async with database.transaction() as writer:
        await writer.execute(
            update(run)
            .where(run.c.id == case.promotion.run_id)
            .values(limits={"timeout": "60s"})
        )
    case.promotion.clock.advance(60)

    outcome = await process(owner, case.ids["right"])
    async with database.read_snapshot() as reader:
        state = await reader.scalar(select(wait.c.status))

    assert outcome is AttemptAdmissionState.EXPIRED
    assert state == "cancelled"


@pytest.mark.asyncio
async def test_wait_observes_recovery_start_and_end_while_the_slot_is_busy(
    database: Database,
) -> None:
    case, owner = await waiting_pair(database)
    action = replace(await cancellation(database, case.worker), namespace="default")
    active = update(attempt).where(attempt.c.node_instance_id == case.ids["left"])
    async with database.transaction() as writer:
        await writer.execute(active.values(recovery_required=True))

    blocked = await process(owner, case.ids["right"])
    async with database.read_snapshot() as reader:
        cause = await reader.scalar(select(wait.c.reason))
        recovery = await action.preview(reader, 0, 50)
    case.promotion.clock.advance(INTERVAL.total_seconds())
    repeated = await process(owner, case.ids["right"])
    async with database.read_snapshot() as reader:
        same = await action.preview(reader, 0, 50)
    async with database.transaction() as writer:
        await writer.execute(active.values(recovery_required=False))
    case.promotion.clock.advance(INTERVAL.total_seconds())
    refreshed = await process(owner, case.ids["right"])
    async with database.read_snapshot() as reader:
        restored = await reader.scalar(select(wait.c.reason))
        resumed = await action.preview(reader, 0, 50)

    assert blocked is repeated is refreshed is AttemptAdmissionState.WAITING
    assert recovery == same
    assert resumed.revision != recovery.revision
    assert parse_json_object(cause)["kind"] == "execution_recovery"
    assert parse_json_object(restored)["kind"] == "concurrency_limit"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("periodic", "slots", "scope"),
    [
        (False, 1, {"kind": "global", "id": None}),
        (True, 2, {"kind": "runtime", "id": "local"}),
    ],
)
async def test_explicit_recheck_or_changed_capacity_refreshes_the_wait(
    database: Database, periodic: bool, slots: int, scope: dict[str, str | None]
) -> None:
    case, owner = await waiting_pair(database)
    owner = replace(owner, global_limit=slots)

    outcome = await process(owner, case.ids["right"], periodic=periodic)
    async with database.read_snapshot() as reader:
        wake, reason = (
            await reader.execute(select(wait.c.wake_at, wait.c.reason))
        ).one()

    assert outcome is AttemptAdmissionState.WAITING
    assert wake == case.promotion.clock.now() + INTERVAL
    assert parse_json_object(reason)["scope"] == scope


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
async def test_sqlite_wait_repairs_unreadable_reasons_before_deferral(
    tmp_path: Path, encoding: str
) -> None:
    database = await open_sqlite(tmp_path, encoding)
    try:
        case, owner = await waiting_pair(database)
        async with database.transaction() as writer:
            await writer.execute(
                text("UPDATE wait SET reason = :bad WHERE node_instance_id = :node"),
                {"bad": "{bad-json", "node": case.ids["right"]},
            )
        ledger = ConnectionLedger(database)

        repaired = await process(owner, case.ids["right"])
        case.promotion.clock.advance(INTERVAL.total_seconds())
        deferred = await process(owner, case.ids["right"])
        async with database.read_snapshot() as reader:
            reason = await reader.scalar(select(wait.c.reason))

        assert repaired is AttemptAdmissionState.WAITING
        assert deferred is AttemptAdmissionState.REFUSED
        assert parse_json_object(reason)["scope"] == {"kind": "global", "id": None}
        assert ledger.outstanding == database.units_in_flight() == 0
    finally:
        await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    ["attempt.recovery_required", "wait.subscription", "run_promotion_admission"],
)
async def test_cancelled_recheck_returns_its_reader(
    database: Database, target: str
) -> None:
    case, owner = await waiting_pair(database)
    before = await case.promotion.snapshot(database)
    ledger = ConnectionLedger(database)
    with PausedClaimRead(database, target) as pause:
        task = asyncio.create_task(process(owner, case.ids["right"]))

        try:
            await asyncio.wait_for(pause.entered.wait(), 10.0)
        finally:
            task.cancel()
            pause.release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
    after = await case.promotion.snapshot(database)
    retry = await process(owner, case.ids["right"])

    assert after == before
    assert retry is AttemptAdmissionState.REFUSED
    assert ledger.outstanding == database.units_in_flight() == 0
