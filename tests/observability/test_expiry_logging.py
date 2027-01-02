from dataclasses import replace

import pytest
from sqlalchemy import insert

from kora.conformance.capture import captured
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import event
from kora.engine.expiry import expire_run
from kora.engine.expiry_context import ExpiryFailed, ExpiryState
from kora.engine.locks import COMPONENT
from kora.observability import Level, LoggingSettings
from tests.db.closing import ConnectionLedger
from tests.db.seed import Seeder, fixed_randomness
from tests.engine.expiry_support import ExecutionCase, execution_case
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import Configure, Pipe


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_expiry_diagnostics_exclude_private_metadata(
    database: Database, failure: bool
) -> None:
    case = await execution_case(database, timeout="0s")
    if failure:
        case.promotion.clock.advance(1)
    ledger = ConnectionLedger(database)
    generator = IdentifierGenerator(case.promotion.clock.now, fixed_randomness(1000))
    if failure:
        collision = IdentifierGenerator(
            case.promotion.clock.now, fixed_randomness(1000)
        ).new()
        async with database.transaction() as writer:
            await writer.execute(
                insert(event).values(
                    id=collision,
                    namespace_id=case.promotion.scope.namespace_id,
                    run_id=case.promotion.run_id,
                    kind="run.created",
                    actor={},
                    payload={"private": "expiry-private-value"},
                    at=case.promotion.clock.now(),
                    **Seeder(writer).stamps(),
                )
            )
    before = await case.promotion.snapshot(database)

    with captured(
        COMPONENT,
        LoggingSettings(level=Level.DEBUG),
        "expiry-test",
        case.promotion.clock.now,
    ) as capture:
        if failure:
            with pytest.raises(ExpiryFailed, match="execution authority expiry failed"):
                await failing_expiry(database, case.promotion.run_id, generator, case)
        else:
            async with database.transaction() as writer:
                assert (
                    await expire_run(await case.context(writer)) is ExpiryState.EXPIRED
                )
        records = capture.finish()
    after = await case.promotion.snapshot(database)

    assert all(
        value not in repr(records)
        for value in (
            case.promotion.run_id,
            case.attempt_id,
            case.domain_id,
            "expiry-private-value",
            "original",
            "publication",
        )
    )
    actions = [
        row["action"] for row in records if row["event"] == "engine.expiry.prepared"
    ]
    assert actions == ([] if failure else ["run_guard", "run_expiry"])
    if failure:
        assert after == before
    assert ledger.outstanding == database.units_in_flight() == 0


async def failing_expiry(
    database: Database, run_id: str, generator: IdentifierGenerator, case: ExecutionCase
) -> None:
    async with database.transaction() as writer:
        context = replace(
            await case.context(writer), run_id=run_id, identifiers=generator
        )
        await expire_run(context)


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_expiry_survives_unavailable_diagnostic_sink(
    database: Database, configure: Configure, pipe: Pipe, broken: bool
) -> None:
    diagnostics = sink.saturated(configure, pipe, broken)
    case = await execution_case(database, timeout="0s")

    async with database.transaction() as writer:
        result = await expire_run(await case.context(writer))
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)
    saved, _, _ = await case.promotion.snapshot(database)

    assert result is ExpiryState.EXPIRED
    assert saved["status"] == "failed"
    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
    assert database.units_in_flight() == 0
