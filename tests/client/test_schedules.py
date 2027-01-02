import json

import pytest

from kora.client import ClientError, KoraClient
from kora.ir.json import JsonObject
from kora.models.schedules import ScheduleCommand
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.engine.graph_output_cases import child
from tests.mcp.session import start

TARGET: JsonObject = {"namespace": "default", "graph": "report"}
SETTINGS: JsonObject = {
    "graph_version": "gv_" + "1" * 26,
    "cron": "0 9 * * FRI",
    "timezone": "Europe/Moscow",
}
ACTIVE: JsonObject = {
    **SETTINGS,
    "name": "cron",
    "misfire": "skip",
    "misfire_grace_seconds": 300,
    "paused": False,
    "next_fire_at": "2026-12-18T06:00:00.000000Z",
    "last": None,
}
PAUSED: JsonObject = {**ACTIVE, "paused": True, "next_fire_at": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "run_id", "reason"),
    [
        ("accepted", "run_" + "2" * 26, None),
        ("skipped", None, "overlap"),
        ("rejected", None, "forbidden"),
        (None, None, None),
    ],
)
async def test_schedule_show_last_occurrence(
    outcome: str | None, run_id: str | None, reason: str | None
) -> None:
    last: JsonObject | None = None
    if outcome is not None:
        last = {
            "graph_version": ACTIVE["graph_version"],
            "scheduled_at": "2026-12-11T06:00:00.000000Z",
            "at": "2026-12-11T06:02:03.456789Z",
            "outcome": outcome,
            "run_id": run_id,
            "reason": reason,
            "limit": None,
            "used": None,
        }
    document: JsonObject = {"items": [{**ACTIVE, "last": last}]}
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append((await read_request(reader)).splitlines()[0])
        reply(writer, json.dumps(document).encode())

    async with peer(handle) as api:
        args = ["schedule", "show", "report", "--namespace", "default"]
        env = {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL}
        session = await start(
            {"KORA_URL": api.url, "KORA_MCP_TOKEN": CREDENTIAL}, "operating"
        )

        try:
            human = await kora(args, env)
            machine = await kora([*args, "--json"], env)
            mcp = await session.request(
                "tools/call",
                {"name": "kora_schedule", "arguments": {**TARGET, "action": "show"}},
            )
        finally:
            code, _ = await session.close()

    assert human.code == machine.code == code == 0
    assert human.stderr == machine.stderr == b""
    assert (
        requests
        == [b"GET /api/v1/namespaces/default/graphs/report/triggers HTTP/1.1"] * 3
    )
    result = child(mcp, "result")
    assert result["isError"] is False
    assert result["structuredContent"] == json.loads(machine.stdout) == document
    first, *history = human.stdout.decode().splitlines()
    assert "next 2026-12-18T06:00:00+00:00" in first
    if outcome is None:
        assert history == []
    else:
        assert [line.split() for line in history] == [
            ["Last", "occurrence", outcome, run_id or reason],
            ["Scheduled", "2026-12-11T06:00:00+00:00"],
            ["Observed", "2026-12-11T06:02:03.456789+00:00"],
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "receipt"),
    [("pause", ACTIVE), ("resume", PAUSED)],
)
async def test_schedule_clients_refuse_the_opposite_pause_state(
    action: str, receipt: JsonObject
) -> None:
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        reply(writer, json.dumps({"items": [receipt]}).encode())

    async with peer(handle) as api:
        session = await start(
            {"KORA_URL": api.url, "KORA_MCP_TOKEN": CREDENTIAL}, "operating"
        )

        try:
            cli = await kora(
                ["schedule", action, "report", "--namespace", "default", "--json"],
                {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL},
            )
            mcp = await session.request(
                "tools/call",
                {"name": "kora_schedule", "arguments": {**TARGET, "action": action}},
            )
        finally:
            code, _ = await session.close()

    assert len(requests) == 2
    assert cli.code == 1
    assert code == 0
    result = child(mcp, "result")
    assert result["isError"] is True
    assert result["structuredContent"] == json.loads(cli.stdout)
    error = child(result, "structuredContent", "error")
    assert error["code"] == "CLT003"
    assert child(error, "details")["outcome"] == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"cron": "0 9 * * SAT"},
        {"cron": "0 12 * * FRI"},
        {"misfire": "fire_once"},
        {"misfire_grace_seconds": 60},
        {"timezone": "UTC"},
        {"graph_version": "gv_" + "2" * 26},
        {"paused": True},
        {"next_fire_at": None},
    ],
)
async def test_set_schedule_checks_the_whole_receipt(changes: JsonObject) -> None:
    command = ScheduleCommand.model_validate({**TARGET, **SETTINGS, "action": "set"})
    response = {"items": [{**ACTIVE, **changes}]}

    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, json.dumps(response).encode())

    async with peer(handle) as api, KoraClient(api.url, CREDENTIAL) as client:
        with pytest.raises(ClientError) as failure:
            await client.schedule(command)

    assert failure.value.code == "CLT003"


@pytest.mark.asyncio
@pytest.mark.parametrize("items", [[], [PAUSED], [ACTIVE]])
async def test_repeated_set_accepts_hidden_and_paused_schedules(
    items: list[JsonObject],
) -> None:
    command = ScheduleCommand.model_validate({**TARGET, **SETTINGS, "action": "set"})

    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, json.dumps({"items": items}).encode())

    async with peer(handle) as api, KoraClient(api.url, CREDENTIAL) as client:
        result = await client.schedule(command)

    assert result.document == {"items": items}


@pytest.mark.asyncio
async def test_invalid_schedule_action_cannot_resume_work() -> None:
    requests: list[bytes] = []
    command = ScheduleCommand.model_validate({**TARGET, "action": "show"}).model_copy(
        update={"action": "status"}
    )

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        reply(writer, b'{"items":[]}')

    async with peer(handle) as api, KoraClient(api.url, CREDENTIAL) as client:
        with pytest.raises(ClientError) as failure:
            await client.schedule(command)

    assert failure.value.code == "CLT001"
    assert requests == []
