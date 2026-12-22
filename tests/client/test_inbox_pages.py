import json

import pytest

from kora.ir.json import JsonObject
from tests.client.test_event_identity import read_through_clients
from tests.engine.graph_output_cases import child

BEFORE = "0" * 26
CURSOR = "1" * 26
FIRST = "2" * 26
LAST = "3" * 26
LATER = "4" * 26


def question(key: str) -> JsonObject:
    return {
        "version": 1,
        "id": key,
        "run_id": "run_" + key,
        "graph": "feedback",
        "graph_version_id": "gv_" + FIRST,
        "step": "review",
        "question": "Approve the summary?",
        "deadline": "2026-12-18T09:00:00.000000Z",
        "agent": "classify",
        "attempt_id": key,
        "result_id": key,
        "session_id": key,
        "result_digest": "1" * 64,
        "session_digest": "2" * 64,
        "schema_digest": "3" * 64,
        "source_digest": "4" * 64,
        "graph_digest": "5" * 64,
        "cost_digest": "6" * 64,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("items", "next_cursor", "valid"),
    [
        ((), LATER, True),
        ((FIRST, LAST), LAST, True),
        ((FIRST,), LATER, True),
        ((), CURSOR, False),
        ((), BEFORE, False),
        ((CURSOR,), LAST, False),
        ((FIRST, FIRST), None, False),
        ((LAST, FIRST), None, False),
        ((LAST,), FIRST, False),
    ],
)
async def test_cli_and_mcp_follow_inbox_pages_past_expired_questions(
    items: tuple[str, ...], next_cursor: str | None, valid: bool
) -> None:
    page: JsonObject = {
        "items": [question(key) for key in items],
        "next_cursor": next_cursor,
    }

    cli, result = await read_through_clients(
        page,
        ["inbox", "--namespace", "support", "--cursor", CURSOR, "--json"],
        "kora_inbox",
        {"namespace": "support", "cursor": CURSOR},
        private=None if valid else "Approve the summary?",
    )

    assert result["structuredContent"] == json.loads(cli.stdout)
    if valid:
        assert cli.code == 0
        assert not result["isError"]
        assert result["structuredContent"] == page
    else:
        assert cli.code == 1
        assert result["isError"] is True
        assert child(result, "structuredContent", "error")["code"] == "CLT003"
