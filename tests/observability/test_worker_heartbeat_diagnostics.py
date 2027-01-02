import traceback

import pytest

from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database
from kora.db.grant_history import GrantHistoryRejected
from kora.observability import Level, LoggingSettings
from tests.api.deployment_cases import evaluator
from tests.db.closing import ConnectionLedger
from tests.engine.claim_support import claim_case
from tests.engine.heartbeat_support import heartbeat, heartbeat_body
from tests.observability import unavailable_sink as sink
from tests.observability.conftest import (
    Configure,
    Pipe,
    configured_with_reader,
    finished_output,
)
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["evaluator"]


@pytest.mark.parametrize("level", [Level.DEBUG, Level.INFO])
@pytest.mark.asyncio
async def test_heartbeat_diagnostics_exclude_content_and_native_failure(
    database: Database,
    evaluator: Evaluator,
    configure: Configure,
    pipe: Pipe,
    level: Level,
) -> None:
    case = await claim_case(database, evaluator)
    claimed = await case.claim(database)
    assert claimed.delivery is not None
    body = heartbeat_body(claimed.delivery.system)
    clock = AuthorityClock()
    diagnostics = configured_with_reader(configure, pipe, LoggingSettings(level=level))

    first = await heartbeat(database, case, clock, body)
    replay = await heartbeat(database, case, clock, body)
    async with database.transaction() as writer:
        await writer.exec_driver_sql("DROP TABLE attempt_first_claim_basis")
        await writer.exec_driver_sql("DROP TABLE attempt_dispatcher")
    with pytest.raises(GrantHistoryRejected) as caught:
        await heartbeat(database, case, clock, body)
    finished_output(diagnostics, pipe)

    assert first == replay
    assert [
        record["events"]
        for record in pipe.reader.records()
        if record["event"] == "engine.heartbeat.prepared"
    ] == ([0, 0] if level is Level.DEBUG else [])
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert "attempt_dispatcher" not in "".join(traceback.format_exception(caught.value))
    assert b"attempt_dispatcher" not in pipe.reader.data
    assert case.binding.attempt_id.encode() not in pipe.reader.data
    assert case.registration.name.encode() not in pipe.reader.data
    assert b"Summarize the repository" not in pipe.reader.data
    frame = caught.value.__traceback__
    while frame is not None:
        if frame.tb_frame.f_code.co_name == "heartbeat_attempt":
            assert {"context", "body", "principal"}.isdisjoint(frame.tb_frame.f_locals)
        frame = frame.tb_next
    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.asyncio
async def test_heartbeat_commits_with_blocked_or_broken_diagnostic_sink(
    database: Database,
    evaluator: Evaluator,
    configure: Configure,
    pipe: Pipe,
    broken: bool,
) -> None:
    case = await claim_case(database, evaluator)
    claimed = await case.claim(database)
    assert claimed.delivery is not None
    body = heartbeat_body(claimed.delivery.system)
    clock = AuthorityClock()
    ledger = ConnectionLedger(database)
    diagnostics = sink.saturated(configure, pipe, broken)

    first = await heartbeat(database, case, clock, body)
    replay = await heartbeat(database, case, clock, body)
    snapshot, drained = sink.shutdown(diagnostics, pipe, broken)

    assert first == replay
    sink.assert_drained_after_drops(diagnostics, snapshot, drained)
    assert ledger.outstanding == database.units_in_flight() == 0
    assert database.writer_is_free()
