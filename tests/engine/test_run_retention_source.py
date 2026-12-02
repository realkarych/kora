from datetime import timedelta

import pytest
from sqlalchemy import select, update

from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import event, namespace, run
from kora.engine.cancellation import CancellationOutcome, cancel_pending_run
from kora.engine.locks import TransitionLocks
from kora.engine.start_acceptance import AcceptanceOutcome, StartAcceptance
from kora.engine.start_capacity import manual_start_scopes
from kora.engine.start_records import AcceptedStart
from kora.ir.json import JsonObject
from tests.api.deployment_cases import AT, evaluator
from tests.db.seed import FakeClock, fixed_randomness
from tests.engine.start_cases import deploy, redeploy, start

__all__ = ["evaluator"]


async def save_defaults(
    database: Database, namespace_id: str, defaults: JsonObject
) -> None:
    async with database.transaction() as writer:
        with await writer.execute(
            update(namespace)
            .where(namespace.c.id == namespace_id)
            .values(policy={"retention": defaults})
            .returning(namespace.c.id)
        ) as result:
            assert result.scalar_one() == namespace_id


@pytest.mark.asyncio
async def test_cancelled_manual_run_keeps_its_original_retention_source(
    database: Database, evaluator: Evaluator
) -> None:
    case = await deploy(database, evaluator)
    original_defaults: JsonObject = {"transcripts": "7d", "artifact_payloads": "19d"}
    await save_defaults(database, case.namespace_id, original_defaults)
    finish_clock = FakeClock(AT + timedelta(seconds=10, microseconds=123456))
    entropy = fixed_randomness(18)
    expected_event_id = IdentifierGenerator(finish_clock.now, entropy).new()

    started = await start(database, case)
    assert isinstance(started, StartAcceptance)
    assert started.outcome is AcceptanceOutcome.ACCEPTED
    assert isinstance(started.response, AcceptedStart)
    run_id = started.response.run_id
    saved_source = select(
        run.c.id,
        run.c.namespace_id,
        run.c.graph_version_id,
        run.c.retention_version,
        run.c.retention,
        run.c.status,
        run.c.finished_at,
    ).where(run.c.id == run_id)
    async with database.read_transaction() as reader:
        with await reader.execute(saved_source) as result:
            pending = result.one()

    await save_defaults(
        database, case.namespace_id, {"transcripts": "2d", "artifact_payloads": "3d"}
    )
    newer_version = await redeploy(database, evaluator, case, "Use the new prompt.")
    async with database.transaction() as writer:
        locks = TransitionLocks(writer)
        await locks.acquire_run(run_id)
        await locks.acquire_scopes(
            manual_start_scopes(case.namespace_id, case.graph_id)
        )
        cancellation = await cancel_pending_run(
            writer,
            locks,
            case.user,
            case.namespace_id,
            case.graph_id,
            run_id,
            finish_clock.now,
            IdentifierGenerator(finish_clock.now, entropy),
        )

    async with database.read_transaction() as reader:
        with await reader.execute(saved_source) as result:
            cancelled = result.one()
        with await reader.execute(
            select(
                event.c.id,
                event.c.namespace_id,
                event.c.run_id,
                event.c.at,
                event.c.payload,
            ).where(event.c.run_id == run_id, event.c.kind == "run.cancelled")
        ) as result:
            terminal = result.one()

    source = (run_id, case.namespace_id, case.version_id, 1, original_defaults)
    assert started.response.graph_version_id == case.version_id != newer_version
    assert cancellation.outcome is CancellationOutcome.APPLIED
    assert tuple(pending) == (*source, "pending", None)
    assert tuple(cancelled) == (*source, "cancelled", finish_clock.moment)
    assert (terminal.id, terminal.namespace_id, terminal.run_id, terminal.at) == (
        expected_event_id,
        case.namespace_id,
        run_id,
        finish_clock.moment,
    )
    assert terminal.payload["graph_version"] == case.version_id
