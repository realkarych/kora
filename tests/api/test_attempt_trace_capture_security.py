import pytest
from sqlalchemy import select, update

from kora.api.application import create_application
from kora.api.attempt_trace import AttemptTraceRoute
from kora.conformance.capture import Capture
from kora.db.tables import attempt_trace
from kora.engine.attempt_trace import TraceReceipt
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.storage.content_files import content_path
from kora.protocols.time import SystemClock
from tests.api.personal_dag_support import (
    Scenario,
    api_capture,
    preparer,
    scenario,
    storage_dir,
)
from tests.api.run_read_support import authorization
from tests.api.support import RequestIds, client_for
from tests.api.test_attempt_trace_api import AGENT, CANARY, trace_path
from tests.api.test_attempt_trace_security import reader_for

__all__ = ["api_capture", "preparer", "scenario", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("view", "other"), [("turns", "raw_output"), ("raw_output", "turns")]
)
async def test_only_requested_blocks_are_read_after_cursor_verification(
    scenario: Scenario, api_capture: Capture, view: str, other: str
) -> None:
    await scenario.execute(
        AGENT,
        {"input": CANARY},
        {"triage": {"groups": [{"topic": "x" * 40000}]}},
        fails=True,
    )
    path = await trace_path(scenario, "triage")
    headers = authorization(scenario.credential)
    reader = reader_for(scenario)
    reader.resume.set()
    database = scenario.database
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        SystemClock(),
        RequestIds(),
        attempt_trace=AttemptTraceRoute(database, reader.read, reader.read_range),
    )
    async with database.read_snapshot() as connection:
        saved = await connection.scalar(select(attempt_trace.c.receipt))
        assert isinstance(saved, str)
        receipt = TraceReceipt.model_validate_json(saved)
    content = (database.settings.sqlite_path.parent / "artifacts").joinpath(
        *content_path(receipt.content.address)
    )
    query = path + f"?view={view}&max_bytes=1024"

    async with client_for(app) as client:
        first = await client.get(query, headers=headers)
        cursor = first.json()["next_cursor"]
        wrong = await client.get(
            path + f"?view={other}&cursor={cursor}", headers=headers
        )
        malformed = await client.get(
            query + "&cursor=" + ("1" if cursor[0] == "0" else "0") + cursor[1:],
            headers=headers,
        )
        ranges = reader.ranges.copy()
        data = content.read_bytes()
        content.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        corrupt = await client.get(query, headers=headers)
        async with database.transaction() as writer:
            await writer.execute(update(attempt_trace).values(payload_state="missing"))
        missing = await client.get(query, headers=headers)
        outline = await client.get(path, headers=headers)

    assert first.status_code == 200
    assert len(data) > 32768
    assert ranges == [(0, 8192)]
    assert reader.ranges == ranges * 2
    for invalid in (wrong, malformed):
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "API003"
    assert corrupt.status_code == 503
    assert corrupt.json()["error"]["code"] == "API011"
    assert missing.status_code == 404
    assert missing.json()["error"]["details"] == {"reason": "trace_unavailable"}
    assert outline.json()["sections"][view]["availability"] == "missing"
    for response in (first, wrong, malformed, corrupt, missing, outline):
        assert response.headers["cache-control"] == "no-store"
        assert CANARY not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inconsistent",
    [
        pytest.param({"turn_count": 8193}, id="turn-limit"),
        pytest.param({"raw_output_availability": "unavailable"}, id="hidden-candidate"),
        pytest.param({"retained_bytes": 0}, id="retained-bytes"),
    ],
)
async def test_inconsistent_trace_summary_is_unavailable(
    scenario: Scenario, inconsistent: dict[str, str | int]
) -> None:
    await scenario.execute(AGENT, {"input": CANARY}, {"triage": {"groups": []}})
    path = await trace_path(scenario, "triage")
    headers = authorization(scenario.credential)
    async with scenario.database.transaction() as writer:
        await writer.execute(update(attempt_trace).values(inconsistent))

    async with client_for(scenario.application) as client:
        response = await client.get(path, headers=headers)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "API011"
