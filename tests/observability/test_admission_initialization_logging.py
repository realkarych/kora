import pytest
from sqlalchemy import func, select

from kora.db.connection import Database
from kora.db.tables import price_table
from kora.engine.admission_initialization import AdmissionInitializationRefused
from kora.engine.namespace_policy import NamespacePolicyConfiguration
from kora.engine.price_initialization import PriceConfiguration
from kora.observability import Level, LoggingSettings
from tests.db.seed import START
from tests.engine.test_admission_initialization import initializer, namespace_id, rates
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import (
    Configure,
    Pipe,
    configured_with_reader,
    finished_output,
)

PRIVATE: str = "private-admission-configuration"


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [Level.DEBUG, Level.INFO])
@pytest.mark.parametrize("outcome", ["committed", "replayed", "refused"])
async def test_admission_initialization_diagnostics_exclude_configuration(
    database: Database,
    configure: Configure,
    pipe: Pipe,
    capsys: pytest.CaptureFixture[str],
    level: Level,
    outcome: str,
) -> None:
    identity = await namespace_id(database)
    configuration = NamespacePolicyConfiguration.prepare(
        identity, 2, {"private": PRIVATE}
    )
    service = initializer(
        database,
        (configuration,),
        (PriceConfiguration(None, START, {PRIVATE: rates()}),),
    )
    diagnostics = configured_with_reader(configure, pipe, LoggingSettings(level=level))
    if outcome != "committed":
        await service.initialize(diagnostics)

    if outcome == "refused":
        conflicting = initializer(
            database,
            (
                NamespacePolicyConfiguration.prepare(
                    identity, 2, {"private": "different"}
                ),
            ),
        )
        with pytest.raises(AdmissionInitializationRefused):
            await conflicting.initialize(diagnostics)
    else:
        await service.initialize(diagnostics)
    output = finished_output(diagnostics, pipe)

    records = [
        record
        for record in pipe.reader.records()
        if str(record["event"]).startswith("engine.admission_initialization.")
    ]
    assert len(records) == (1 if outcome == "committed" else 2)
    assert records[-1]["event"] == (
        "engine.admission_initialization.refused"
        if outcome == "refused"
        else "engine.admission_initialization.finished"
    )
    if outcome != "refused":
        assert records[-1]["outcome"] == "committed"
    assert PRIVATE not in output
    assert identity not in output
    assert service.baseline.id not in output
    assert service.prices[0].id not in output
    assert capsys.readouterr().out == ""
    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_admission_initialization_commits_with_unavailable_sink(
    database: Database, configure: Configure, pipe: Pipe, broken: bool
) -> None:
    service = initializer(database)
    diagnostics = sink.saturated(configure, pipe, broken)

    await service.initialize(diagnostics)
    await service.initialize(diagnostics)
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)

    async with database.read_transaction() as connection:
        assert (
            await connection.scalar(select(func.count()).select_from(price_table)) == 1
        )
    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
    assert database.writer_is_free()
    assert database.units_in_flight() == 0
