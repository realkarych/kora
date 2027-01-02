from dataclasses import replace

import pytest
from sqlalchemy import update

from kora.db.connection import Database
from kora.db.tables import inbound_event
from kora.engine.start_records import (
    StartRecordRejected,
    prepare_manual_start,
    prepare_manual_start_request,
)
from kora.engine.start_replay import ReplayOutcome, read_manual_start_candidate
from kora.observability import Level, LoggingSettings
from kora.protocols.authentication import Principal
from tests.engine.start_support import KEY, PRIVATE, replay_scenario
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
    "outcome", ["matched", "absent", "mismatched", "refused", "invalid"]
)
async def test_manual_start_replay_diagnostics_are_content_free(
    database: Database,
    configure: Configure,
    pipe: Pipe,
    capsys: pytest.CaptureFixture[str],
    level: Level,
    outcome: str,
) -> None:
    scenario = await replay_scenario(database)
    if outcome == "absent":
        scenario = replace(
            scenario,
            identity=prepare_manual_start(
                scenario.identity.namespace_id, scenario.version_id, {}
            ),
        )
    elif outcome == "mismatched":
        scenario = replace(
            scenario,
            identity=prepare_manual_start(
                scenario.identity.namespace_id, scenario.identity.graph_id, {}
            ),
        )
    elif outcome == "refused":
        scenario = replace(
            scenario,
            principal=Principal.model_validate(
                scenario.principal.model_dump() | {"namespaces": ()}
            ),
        )
    elif outcome == "invalid":
        async with database.transaction() as connection:
            await connection.execute(
                update(inbound_event).values(start_outcome={"private": PRIVATE})
            )
    before = await scenario.snapshot()
    diagnostics = configured_with_reader(configure, pipe, LoggingSettings(level=level))

    if outcome == "invalid":
        with pytest.raises(StartRecordRejected):
            await scenario.read()
    else:
        assert (await scenario.read()).outcome.value == outcome
    output = finished_output(diagnostics, pipe)
    after = await scenario.snapshot()

    records = [
        record
        for record in pipe.reader.records()
        if record["event"] == "engine.start_replay.checked"
    ]
    assert len(records) == (1 if level is Level.DEBUG and outcome != "invalid" else 0)
    assert all(
        record["outcome"] == outcome
        and record["message"] == "manual start replay checked"
        for record in records
    )
    for private in (
        PRIVATE,
        KEY,
        scenario.identity.request_digest,
        scenario.receipt.request_digest,
        scenario.principal.owner,
        scenario.principal.token_id,
        scenario.identity.namespace_id,
        scenario.identity.graph_id,
        scenario.version_id,
    ):
        assert private not in output
    assert capsys.readouterr().out == ""
    assert before == after
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_manual_start_replay_survives_unavailable_sink(
    database: Database, configure: Configure, pipe: Pipe, broken: bool
) -> None:
    scenario = await replay_scenario(database)
    before = await scenario.snapshot()
    diagnostics = sink.saturated(configure, pipe, broken)
    scope = scenario.identity
    request = prepare_manual_start_request(
        scope.namespace_id, scope.graph_id, {"private": PRIVATE}
    )

    first = await scenario.read()
    second = await scenario.read()
    async with database.read_snapshot() as connection:
        candidate = await read_manual_start_candidate(
            connection, scenario.principal, request, "new-manual-start"
        )
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)
    after = await scenario.snapshot()

    assert first == second
    assert first.outcome is ReplayOutcome.MATCHED
    assert candidate.replay.outcome is ReplayOutcome.ABSENT
    assert candidate.version_id == scenario.version_id
    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
    assert before == after
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [False, True])
async def test_manual_start_candidate_diagnostics_are_content_free(
    database: Database, configure: Configure, pipe: Pipe, found: bool
) -> None:
    scenario = await replay_scenario(database)
    scope = scenario.identity
    request = prepare_manual_start_request(
        scope.namespace_id,
        scope.graph_id,
        {"private": PRIVATE},
        graph_version_id=None if found else scenario.principal.owner,
    )
    key = KEY + "-new"
    diagnostics = configured_with_reader(
        configure, pipe, LoggingSettings(level=Level.DEBUG)
    )

    async with database.read_snapshot() as connection:
        result = await read_manual_start_candidate(
            connection, scenario.principal, request, key
        )
    output = finished_output(diagnostics, pipe)

    assert result.version_id == (scenario.version_id if found else None)
    records = [
        record
        for record in pipe.reader.records()
        if record["event"] == "engine.start_candidate.checked"
    ]
    assert [record["outcome"] for record in records] == [
        "selected" if found else "missing"
    ]
    for private in (
        PRIVATE,
        key,
        request.identity.request_digest,
        scope.namespace_id,
        scope.graph_id,
        scenario.version_id,
        scenario.principal.owner,
        scenario.principal.token_id,
    ):
        assert private not in output
