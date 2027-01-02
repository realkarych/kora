from dataclasses import replace
from datetime import timedelta

import pytest

from kora.db.connection import Database
from kora.engine.claim_material import ClaimRuntimeSelection, prepare_claim_material
from kora.observability import Level, LoggingSettings
from kora.protocols.worker_claim_wire import ClaimWireRejected
from tests.db.closing import ConnectionLedger
from tests.engine.test_claim_material import PRICE, source
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import (
    Configure,
    Pipe,
    configured_with_reader,
    finished_output,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "level", [Level.DEBUG, Level.INFO, Level.ERROR, Level.CRITICAL]
)
async def test_claim_material_diagnostics_are_content_free(
    configure: Configure,
    pipe: Pipe,
    database: Database,
    level: Level,
) -> None:
    checked, params, _, _ = await source(database)
    selection = ClaimRuntimeSelection(
        "selected-runtime", "selected-vcs", timedelta(seconds=1)
    )
    diagnostics = configured_with_reader(configure, pipe, LoggingSettings(level=level))

    material = prepare_claim_material(checked, params, "producer", {}, PRICE, selection)
    with pytest.raises(ClaimWireRejected):
        prepare_claim_material(
            checked,
            params,
            "producer",
            {},
            PRICE,
            replace(selection, runtime="private-marker"),
        )
    finished_output(diagnostics, pipe)
    records = pipe.reader.records()

    assert [
        record["prepared"]
        for record in records
        if record["event"] == "engine.claim_material.prepared"
    ] == ([True] if level is Level.DEBUG else [])
    for private in (
        params.binding.run_id,
        checked.pin.execution_contract_digest,
        "private-marker",
        "selected-runtime",
        "params.integer",
    ):
        assert private.encode() not in pipe.reader.data
    assert material.immutable.payload
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_claim_material_survives_unavailable_sink(
    configure: Configure,
    pipe: Pipe,
    database: Database,
    broken: bool,
) -> None:
    checked, params, _, _ = await source(database)
    selection = ClaimRuntimeSelection(
        "selected-runtime", "selected-vcs", timedelta(seconds=1)
    )
    ledger = ConnectionLedger(database)
    diagnostics = sink.saturated(configure, pipe, broken)

    first = prepare_claim_material(checked, params, "producer", {}, PRICE, selection)
    second = prepare_claim_material(checked, params, "producer", {}, PRICE, selection)
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)

    assert first == second
    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
    assert ledger.checkouts == ledger.outstanding == database.units_in_flight() == 0
    assert database.writer_is_free()
