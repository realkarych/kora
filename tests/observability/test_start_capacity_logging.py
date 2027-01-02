from dataclasses import replace

import pytest
from pydantic import MISSING

from kora.db.connection import Database
from kora.engine.start_capacity import CapacityOutcome, InvalidCapacityPolicy, Overlap
from kora.observability import Level, LoggingSettings
from kora.protocols.authentication import Principal
from tests.db.seed import Seeder
from tests.engine.capacity_support import PRIVATE, capacity_scenario
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import (
    Configure,
    Pipe,
    configured_with_reader,
    finished_output,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [Level.DEBUG, Level.INFO])
@pytest.mark.parametrize(
    "outcome",
    ["room", "full", "skipped", "refused", "retention_unavailable", "invalid"],
)
async def test_start_capacity_diagnostics_are_content_free(
    database: Database,
    configure: Configure,
    pipe: Pipe,
    capsys: pytest.CaptureFixture[str],
    level: Level,
    outcome: str,
) -> None:
    scenario = await capacity_scenario(database)
    overlap: Overlap = "allow"
    if outcome in {"full", "skipped"}:
        async with database.transaction() as connection:
            await Seeder(connection).runs(
                scenario.namespace_id, scenario.graph_id, scenario.version_id, 2
            )
        if outcome == "skipped":
            overlap = "skip"
    elif outcome == "refused":
        scenario = replace(
            scenario,
            principal=Principal.model_validate(
                scenario.principal.model_dump() | {"namespaces": ()}
            ),
        )
    elif outcome == "retention_unavailable":
        await scenario.policy({"retention": {"transcripts": PRIVATE}})
    elif outcome == "invalid":
        await scenario.policy({"concurrency": {"max_pending_runs": PRIVATE}})
    before = await scenario.snapshot()
    diagnostics = configured_with_reader(configure, pipe, LoggingSettings(level=level))

    if outcome == "invalid":
        with pytest.raises(InvalidCapacityPolicy):
            await scenario.read(overlap)
    else:
        graph_retention = MISSING if outcome == "retention_unavailable" else None
        result = await scenario.read(overlap, graph_retention=graph_retention)
        assert result.outcome.value == outcome
    output = finished_output(diagnostics, pipe)

    records = [
        record
        for record in pipe.reader.records()
        if record["event"] == "engine.start_capacity.checked"
    ]
    assert len(records) == (1 if level is Level.DEBUG and outcome != "invalid" else 0)
    assert all(
        record["outcome"] == outcome
        and record["message"] == "manual start capacity checked"
        for record in records
    )
    for private in (
        PRIVATE,
        scenario.principal.token_id,
        scenario.namespace_id,
        scenario.graph_id,
        scenario.version_id,
        scenario.run_id,
    ):
        assert private not in output
    assert capsys.readouterr().out == ""
    assert before == await scenario.snapshot()
    assert database.writer_is_free()
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_start_capacity_survives_unavailable_sink(
    database: Database, configure: Configure, pipe: Pipe, broken: bool
) -> None:
    scenario = await capacity_scenario(database)
    before = await scenario.snapshot()
    diagnostics = sink.saturated(configure, pipe, broken)

    first = await scenario.read()
    second = await scenario.read()
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)

    assert first == second
    assert first.outcome is CapacityOutcome.ROOM
    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
    assert before == await scenario.snapshot()
    assert database.writer_is_free()
    assert database.units_in_flight() == 0
