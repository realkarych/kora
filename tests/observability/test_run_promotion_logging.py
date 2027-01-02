import pytest

from kora.db.connection import Database
from kora.engine.run_promotion import PromotionOutcome
from tests.engine.promotion_support import promotion_case
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import Configure, Pipe


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_promotion_survives_unavailable_diagnostic_sink(
    database: Database, configure: Configure, pipe: Pipe, broken: bool
) -> None:
    diagnostics = sink.saturated(configure, pipe, broken)

    case = await promotion_case(database)
    result = await case.promote(database)
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)
    saved, nodes, events = await case.snapshot(database)

    assert result is PromotionOutcome.APPLIED
    assert saved["status"] == "running"
    assert len(nodes) == 3
    assert len(events) == 1
    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
    assert database.units_in_flight() == 0
