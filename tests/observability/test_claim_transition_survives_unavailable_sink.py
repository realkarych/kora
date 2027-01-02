import pytest

from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database
from kora.engine.attempt_claims import ClaimOutcome
from tests.api.deployment_cases import evaluator
from tests.db.closing import ConnectionLedger
from tests.engine.claim_support import claim_case
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import Configure, Pipe

__all__ = ["evaluator"]


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.asyncio
async def test_claim_transition_survives_unavailable_sink(
    database: Database,
    evaluator: Evaluator,
    configure: Configure,
    pipe: Pipe,
    broken: bool,
) -> None:
    case = await claim_case(database, evaluator)
    ledger = ConnectionLedger(database)
    diagnostics = sink.saturated(configure, pipe, broken)

    first = await case.claim(database)
    replay = await case.claim(database)
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)

    assert first.outcome is ClaimOutcome.GRANTED
    assert replay.outcome is ClaimOutcome.REPLAYED
    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
    assert ledger.outstanding == database.units_in_flight() == 0
    assert database.writer_is_free()
