import pytest

from kora.client import ClientError, KoraClient
from kora.client.errors import Failure, Outcome
from kora.ir.json import JsonObject
from kora.models.run_list import RunListQuery
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.client.test_event_identity import assert_invalid_read

CURSOR = "current_page"
FIRST: JsonObject = {
    "run_id": "run_" + "2" * 26,
    "graph": "report",
    "graph_version_id": "gv_" + "1" * 26,
    "status": "running",
    "target_key": "order/42",
    "initiator": None,
    "graph_account_id": None,
    "graph_account_revision": None,
    "created_at": "2026-10-01T12:00:00Z",
    "started_at": None,
    "finished_at": None,
}
SECOND: JsonObject = {**FIRST, "run_id": "run_" + "1" * 26}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("items", "limit", "following"),
    [
        ([FIRST, {**FIRST, "created_at": "2026-09-01T12:00:00Z"}], 2, None),
        ([SECOND, FIRST], 2, None),
        ([FIRST, SECOND], 1, None),
        ([FIRST, SECOND], 2, CURSOR),
        ([FIRST], 2, "next_page"),
        ([], 2, "next_page"),
        ([{**FIRST, "target_key": "order/43"}], 2, None),
        ([{**FIRST, "params": {"hidden": "input"}}], 2, None),
    ],
    ids=[
        "duplicate",
        "unordered",
        "over-limit",
        "same-cursor",
        "short-page-cursor",
        "empty-page-cursor",
        "wrong-target",
        "extra-field",
    ],
)
async def test_clients_refuse_inconsistent_run_pages(
    items: list[JsonObject], limit: int, following: str | None
) -> None:
    page: JsonObject = {
        "items": [*items],
        "observed_at": FIRST["created_at"],
        "next_cursor": following,
    }

    await assert_invalid_read(
        page,
        [
            "runs",
            "--limit",
            str(limit),
            "--cursor",
            CURSOR,
            "--target",
            "order/42",
            "--json",
        ],
        "kora_runs",
        {
            "mode": "list",
            "namespace": "default",
            "cursor": CURSOR,
            "limit": limit,
            "target": "order/42",
        },
        private="run_" + "2" * 26,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filters",
    [
        {"graph": "not a name"},
        {"target": "secret://private"},
        {"status": "unknown"},
        {"status": "runinng"},
        {"since": "2026-02-30T00:00:00Z"},
        {"until": "2026-02-01"},
        {"since": "2026-02-02T00:00:00Z", "until": "2026-02-01T00:00:00Z"},
        {"limit": "01"},
        {"limit": "101"},
        {"cursor": "invalid="},
    ],
)
async def test_invalid_run_filters_never_reach_transport(
    filters: dict[str, str],
) -> None:
    requests: list[bytes] = []
    invalid = RunListQuery().model_copy(update=filters)

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        reply(writer)

    async with peer(handle) as origin, KoraClient(origin.url, CREDENTIAL) as client:
        with pytest.raises(ClientError) as refusal:
            await client.list_runs(
                "default",
                graph=invalid.graph,
                target=invalid.target,
                status=invalid.status,
                since=invalid.since,
                until=invalid.until,
                limit=filters.get("limit"),
                cursor=invalid.cursor,
            )

    assert refusal.value.reason is Failure.DESTINATION_POLICY
    assert refusal.value.outcome is Outcome.NOT_SENT
    assert requests == []
