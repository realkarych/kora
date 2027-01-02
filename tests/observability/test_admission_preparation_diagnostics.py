import traceback

import pytest
from sqlalchemy import update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.connection import Database
from kora.db.tables import price_table
from kora.engine.admission_preparation import AdmissionPreparationRejected
from kora.observability import Level, LoggingSettings
from tests.api.deployment_cases import preparer
from tests.db.closing import ConnectionLedger
from tests.engine.admission_preparation_support import prepare
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import (
    Configure,
    Pipe,
    configured_with_reader,
    finished_output,
)
from tests.observability.test_admission_snapshot_diagnostics import seed_snapshot

__all__ = ["preparer"]
PRIVATE = "private-source-preparation"


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [Level.DEBUG, Level.INFO])
async def test_admission_preparation_diagnostics_exclude_decoded_sources(
    database: Database,
    preparer: DeploymentPreparer,
    configure: Configure,
    pipe: Pipe,
    level: Level,
) -> None:
    case = await seed_snapshot(database, preparer)
    diagnostics = configured_with_reader(configure, pipe, LoggingSettings(level=level))

    prepared = await prepare(database, case)
    async with database.transaction() as writer:
        await writer.execute(
            update(price_table)
            .where(price_table.c.id == case.price_id)
            .values(prices={PRIVATE: {}})
        )
    with pytest.raises(AdmissionPreparationRejected) as failed:
        await prepare(database, case)
    finished_output(diagnostics, pipe)

    assert prepared.checked.pin == case.promotion.pin
    assert [
        record["prepared"]
        for record in pipe.reader.records()
        if record["event"] == "engine.admission_preparation.completed"
    ] == ([True, False] if level is Level.DEBUG else [])
    assert failed.value.__cause__ is failed.value.__context__ is None
    assert PRIVATE not in "".join(traceback.format_exception(failed.value))
    assert PRIVATE.encode() not in pipe.reader.data
    assert case.node_id.encode() not in pipe.reader.data
    assert case.promotion.run_id.encode() not in pipe.reader.data
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_admission_preparation_survives_unavailable_sink(
    database: Database,
    preparer: DeploymentPreparer,
    configure: Configure,
    pipe: Pipe,
    broken: bool,
) -> None:
    case = await seed_snapshot(database, preparer)
    ledger = ConnectionLedger(database)
    diagnostics = sink.saturated(configure, pipe, broken)

    prepared = await prepare(database, case)
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)

    assert prepared.checked.pin == case.promotion.pin
    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
    assert ledger.outstanding == database.units_in_flight() == 0
