import pytest

from kora.db.connection import Database
from kora.engine.readiness import ReadinessRejected, prepare_readiness
from kora.observability import Level, LoggingSettings
from tests.db.closing import ConnectionLedger
from tests.engine.test_graph_execution_contract import LIMITS
from tests.engine.test_readiness import PRIVATE, readiness_source
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import (
    Configure,
    Pipe,
    configured_with_reader,
    finished_output,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [Level.DEBUG, Level.INFO])
async def test_readiness_diagnostics_exclude_graph_material(
    configure: Configure, pipe: Pipe, database: Database, level: Level
) -> None:
    checked = await readiness_source(database)
    diagnostics = configured_with_reader(configure, pipe, LoggingSettings(level=level))

    prepared = prepare_readiness(
        checked, max_ir_bytes=LIMITS.resources.logical.ir_bytes
    )
    with pytest.raises(ReadinessRejected):
        prepare_readiness(checked, max_ir_bytes=1)
    finished_output(diagnostics, pipe)
    records = pipe.reader.records()

    assert [
        record["prepared"]
        for record in records
        if record["event"] == "engine.readiness.prepared"
    ] == ([True] if level is Level.DEBUG else [])
    for private in (
        PRIVATE,
        checked.scope.version_id,
        checked.pin.execution_contract_digest,
        "commit_sha",
        "none_failed_min_one_success",
    ):
        assert private.encode() not in pipe.reader.data
    assert prepared.matches(checked.scope, checked.pin)
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_readiness_preparation_survives_unavailable_sink(
    configure: Configure, pipe: Pipe, database: Database, broken: bool
) -> None:
    checked = await readiness_source(database)
    ledger = ConnectionLedger(database)
    diagnostics = sink.saturated(configure, pipe, broken)

    first = prepare_readiness(checked, max_ir_bytes=LIMITS.resources.logical.ir_bytes)
    second = prepare_readiness(checked, max_ir_bytes=LIMITS.resources.logical.ir_bytes)
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)

    assert first == second
    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
    assert ledger.checkouts == ledger.outstanding == database.units_in_flight() == 0
    assert database.writer_is_free()
