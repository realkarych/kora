import pytest

from kora.db.connection import Database
from kora.engine.dependency_settlement import DependencySettlementState
from kora.observability import Level, LoggingSettings
from tests.db.closing import ConnectionLedger
from tests.engine.dependency_settlement_support import dependency_case
from tests.engine.test_readiness import PRIVATE
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import (
    Configure,
    Pipe,
    configured_with_reader,
    finished_output,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [Level.DEBUG, Level.INFO])
async def test_dependency_diagnostics_exclude_graph_and_predecessor_content(
    configure: Configure, pipe: Pipe, database: Database, level: Level
) -> None:
    case = await dependency_case(database)
    diagnostics = configured_with_reader(configure, pipe, LoggingSettings(level=level))

    outcome = await case.settle(database)
    replay = await case.settle(database)
    finished_output(diagnostics, pipe)
    records = pipe.reader.records()

    assert outcome is DependencySettlementState.SETTLED
    assert replay is DependencySettlementState.UNCHANGED
    assert [
        record["outcome"]
        for record in records
        if record["event"] == "engine.dependency_settlement.prepared"
    ] == (["settled", "unchanged"] if level is Level.DEBUG else [])
    for private in (
        PRIVATE,
        case.promotion.run_id,
        case.promotion.pin.execution_contract_digest,
        case.node_ids["approval"],
    ):
        assert private.encode() not in pipe.reader.data
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_dependency_settlement_survives_unavailable_diagnostic_sink(
    configure: Configure, pipe: Pipe, database: Database, broken: bool
) -> None:
    case = await dependency_case(database)
    ledger = ConnectionLedger(database)
    diagnostics = sink.saturated(configure, pipe, broken)

    outcome = await case.settle(database)
    replay = await case.settle(database)
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)

    assert outcome is DependencySettlementState.SETTLED
    assert replay is DependencySettlementState.UNCHANGED
    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
    assert ledger.outstanding == database.units_in_flight() == 0
    assert database.writer_is_free()
