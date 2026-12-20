import pytest

from kora.ir.json import JsonObject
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
        ([{**FIRST, "target_key": "order/43"}], 2, None),
        ([{**FIRST, "params": {"hidden": "input"}}], 2, None),
    ],
    ids=[
        "duplicate",
        "unordered",
        "over-limit",
        "same-cursor",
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
