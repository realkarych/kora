import json

import pytest

from kora.ir.json import JsonObject
from kora.models.launchable_graphs import LaunchableGraphs
from tests.client.test_event_identity import assert_invalid_read, read_through_clients

CURSOR = "current_page"
TOOL = "kora_launchable_graphs"
VERSION = "gv_" + "1" * 26
FIRST: JsonObject = {"graph": "report9", "number": 1, "graph_version_id": VERSION}
SECOND: JsonObject = {
    "graph": "report_a",
    "number": 2,
    "graph_version_id": "gv_" + "2" * 26,
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("items", "limit", "following", "private"),
    [
        ([FIRST, {**SECOND, "graph": FIRST["graph"]}], 2, None, VERSION),
        ([FIRST, SECOND, {**FIRST, "graph": "reportb"}], 3, None, VERSION),
        ([SECOND, FIRST], 2, None, VERSION),
        ([FIRST, SECOND], 1, None, VERSION),
        ([], 2, CURSOR, CURSOR),
    ],
    ids=["two-defaults", "shared-version", "unordered", "over-limit", "same-cursor"],
)
async def test_clients_refuse_inconsistent_graph_pages(
    items: list[JsonObject], limit: int, following: str | None, private: str
) -> None:
    page: JsonObject = {"items": [*items], "next_cursor": following}
    LaunchableGraphs.model_validate(page)

    await assert_invalid_read(
        page,
        ["launchable-graphs", "--limit", str(limit), "--cursor", CURSOR, "--json"],
        TOOL,
        {"namespace": "default", "cursor": CURSOR, "limit": limit},
        private=private,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("items", "following"),
    [
        ([], "next_page"),
        ([FIRST, SECOND], None),
        ([FIRST, {**SECOND, "number": FIRST["number"]}], None),
    ],
    ids=["empty-page", "ordered-releases", "same-number"],
)
async def test_clients_accept_graph_pages_that_make_progress(
    items: list[JsonObject], following: str | None
) -> None:
    page: JsonObject = {"items": [*items], "next_cursor": following}

    cli, result = await read_through_clients(
        page,
        ["launchable-graphs", "--limit", "2", "--cursor", CURSOR, "--json"],
        TOOL,
        {"namespace": "default", "cursor": CURSOR, "limit": 2},
    )

    assert cli.code == 0
    assert result.get("isError") is not True
    assert result["structuredContent"] == json.loads(cli.stdout) == page
