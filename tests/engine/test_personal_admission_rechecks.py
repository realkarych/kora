import asyncio
import re
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select, text, update

from kora.db.connection import Database
from kora.db.tables import attempt, run, wait
from kora.engine.admission_processing import AdmissionProcessor
from kora.engine.attempt_admission import AttemptAdmissionState
from kora.engine.run_cancellation import StaleCancellation
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.personal_dag import builtin_config
from kora.scheduler.subgraphs import SubgraphScheduler
from tests.api.personal_wave2_support import LOOP
from tests.db.closing import ConnectionLedger
from tests.db.seed import Seeder
from tests.db.test_run_input_parent import open_sqlite
from tests.engine.admission_processing_support import LIMITS, process
from tests.engine.admission_wait_support import INTERVAL
from tests.engine.attempt_admission_support import SELECTION
from tests.engine.graph_output_cases import child
from tests.engine.join_support import LOCAL, JoinCase, join_ir, prepared_graph_case
from tests.engine.subgraph_support import Loop
from tests.engine.test_claim_snapshot import ClaimQueries, PausedClaimRead
from tests.engine.test_run_cancellation import cancellation


def reads_graph(queries: ClaimQueries) -> bool:
    return any(
        re.search(r"\bgraph_version(?:_read_admission)?\b", sql)
        for sql in queries.statements
    )


def personal_processor(database: Database, case: JoinCase) -> AdmissionProcessor:
    return AdmissionProcessor(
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


async def waiting_pair(
    database: Database, *, signal: bool = False
) -> tuple[JoinCase, AdmissionProcessor]:
    raw = join_ir("all_success", optional=False, slots=None, routed=False)
    child(raw, "graph", "nodes", "join").pop("depends_on")
    if signal:
        nodes = child(raw, "graph", "nodes")
        schema: JsonObject = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {"private": {"type": "string"}},
            "required": ["private"],
            "additionalProperties": False,
        }

        child(raw, "type_contracts")["CommandResult"] = {"builtin_revision": "1"}
        nodes["right"] = {
            "kind": "command",
            "inputs": {"data": {"from": "$params", "type": "StructuredOutput"}},
            "config": builtin_config(
                "wait",
                ["data"],
                {
                    "kind": "wait",
                    "event": "approved",
                    "timeout_seconds": 3,
                    "output_schema": schema,
                },
            ),
            "outputs": {
                "result": {"type": "CommandResult"},
                "output": {"type": "StructuredOutput", "schema": schema},
            },
        }
        child(nodes, "join", "inputs", "second")["output"] = "output"
    case = await prepared_graph_case(database, raw, "left", 1)
    owner = personal_processor(database, case)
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

    with ClaimQueries(database) as observed:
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
    assert observed.statements
    assert not reads_graph(observed)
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
    with ClaimQueries(database) as observed:
        admitted = await process(owner, case.ids["right"])
    async with database.read_snapshot() as reader:
        state = await reader.scalar(select(wait.c.status))
    with pytest.raises(StaleCancellation):
        async with database.transaction() as writer:
            await action.apply(writer, preview.revision, "superseded")

    assert deferred is AttemptAdmissionState.REFUSED
    assert admitted is AttemptAdmissionState.QUEUED
    assert state == "satisfied"
    assert reads_graph(observed)
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_busy_slot_does_not_delay_expiry_during_a_snapshot(
    database: Database,
) -> None:
    case, owner = await waiting_pair(database)
    async with database.transaction() as writer:
        await writer.execute(
            update(run)
            .where(run.c.id == case.promotion.run_id)
            .values(limits={"timeout": "60s"})
        )
    with PausedClaimRead(database, "run_promotion_admission") as paused:
        task = asyncio.create_task(process(owner, case.ids["right"]))
        try:
            await asyncio.wait_for(paused.entered.wait(), 10.0)

            case.promotion.clock.advance(60)
        finally:
            paused.release.set()
            result = await task
    async with database.read_snapshot() as reader:
        state = await reader.scalar(select(wait.c.status))

    assert result is AttemptAdmissionState.EXPIRED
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


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["expire", "deliver"])
async def test_signal_observation_keeps_the_same_preview_until_admission(
    database: Database, decision: str
) -> None:
    case, owner = await waiting_pair(database, signal=True)
    action = replace(
        await cancellation(database, case.worker),
        namespace="default",
        personal_codex=True,
        clock=case.promotion.clock.now,
    )
    payload: JsonObject = {"private": "yes"}
    if decision == "expire":
        case.promotion.clock.advance(2)
    else:
        async with database.transaction() as writer:
            await action.signal(writer, "right", "approved", payload)
    assert await process(owner, case.ids["right"]) is AttemptAdmissionState.WAITING
    async with database.read_snapshot() as reader:
        first = await action.preview(reader, 0, 50)
    case.promotion.clock.advance(INTERVAL.total_seconds())

    repeated = await process(owner, case.ids["right"])
    async with database.read_snapshot() as reader:
        second = await action.preview(reader, 0, 50)
        evidence = await reader.scalar(select(wait.c.observation))
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt)
            .where(attempt.c.node_instance_id == case.ids["left"])
            .values(status="succeeded")
        )
    case.promotion.clock.advance(INTERVAL.total_seconds())
    admitted = await process(owner, case.ids["right"])

    assert repeated is AttemptAdmissionState.WAITING
    assert first == second
    assert evidence == (
        {"event": payload} if decision == "deliver" else {"timeout": True}
    )
    assert admitted is AttemptAdmissionState.QUEUED


@pytest.mark.asyncio
async def test_personal_subgraph_wait_preserves_the_preview_until_admission(
    database: Database, tmp_path: Path
) -> None:
    source = tmp_path / "graph.py"
    source.write_text(LOOP.split("    publish =")[0])
    graph = compile_graph(source)
    assert isinstance(graph, CompiledGraph)
    case = await prepared_graph_case(
        database, graph.document, "refine", 1, subgraph_retries=True
    )
    scope = case.promotion.scope
    async with database.transaction() as writer:
        seed = Seeder(writer)
        peer = await seed.run(scope.namespace_id, scope.graph_id, scope.version_id)
        active = await seed.attempt(await seed.node(peer, "busy"), "created")
    loop = Loop(case, database, {})
    owner = SubgraphScheduler(personal_processor(database, case), loop.read)
    action = replace(
        await cancellation(database, case.worker),
        namespace="default",
        personal_codex=True,
        clock=case.promotion.clock.now,
    )

    async def step() -> bool:
        return await owner.process(
            case.promotion.run_id,
            deadline=asyncio.get_running_loop().time() + 10,
            stopped=lambda: False,
        )

    assert await step()
    await step()
    async with database.read_snapshot() as reader:
        old = await action.preview(reader, 0, 50)
        state = await reader.scalar(select(wait.c.status))
    case.promotion.clock.advance(INTERVAL.total_seconds())

    repeated = await step()
    async with database.read_snapshot() as reader:
        current = await action.preview(reader, 0, 50)
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt).where(attempt.c.id == active).values(status="succeeded")
        )
    case.promotion.clock.advance(INTERVAL.total_seconds())
    admitted = await step()
    async with database.read_snapshot() as reader:
        final = await action.preview(reader, 0, 50)
        closed = await reader.scalar(select(wait.c.status))

    assert state == "open"
    assert not repeated
    assert old == current
    assert admitted
    assert final.revision != old.revision
    assert closed == "satisfied"
