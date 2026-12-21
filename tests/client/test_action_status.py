import json

import pytest

from kora.ir.json import JsonObject
from kora.models.action_status import ExternalActionPage
from tests.client.test_event_identity import assert_invalid_read, read_through_clients

RUN = "run_" + "1" * 26
STAMP = "2026-12-18T09:00:00.000000Z"
ARGS: JsonObject = {"namespace": "default", "run_id": RUN}


def action(index: int = 1) -> JsonObject:
    return {
        "approval_id": f"{index:026d}",
        "node_instance_id": "node_" + "2" * 26,
        "step": "private_review",
        "bound_commit_sha": "a" * 40,
        "observed_head_sha": "a" * 40,
        "action_kind": "draft_change_request",
        "status": "created",
        "confirmed_draft": True,
        "external_id": "42",
        "number": 12,
        "url": None,
        "reason": "draft_created",
        "error_class": None,
        "observed_at": STAMP,
    }


def page(*items: JsonObject, cursor: str | None = None) -> JsonObject:
    return {
        "run_id": RUN,
        "items": [*items],
        "next_cursor": cursor,
        "observed_at": STAMP,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("count", "limit", "continuation"),
    [(2, 1, None), (1, 2, "next"), (0, 1, "next"), (1, None, "next"), (1, 1, "prior")],
)
async def test_clients_reject_impossible_action_pages(
    count: int, limit: int | None, continuation: str | None
) -> None:
    document = page(*(action(i) for i in range(count)), cursor=continuation)
    ExternalActionPage.model_validate(document)
    command = ["actions", RUN, "--json", "--cursor", "prior"]
    arguments: JsonObject = {**ARGS, "cursor": "prior"}
    if limit is not None:
        command.extend(["--limit", str(limit)])
        arguments["limit"] = limit

    await assert_invalid_read(
        document, command, "kora_actions", arguments, private=STAMP
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"status": "unknown", "confirmed_draft": False, "reason": "create_timeout"},
        {"status": "refused", "confirmed_draft": None, "reason": "candidate_moved"},
        {"status": "refused", "confirmed_draft": False, "reason": None},
        {"external_id": None, "number": None},
        {"status": "observed", "external_id": None, "reason": "draft_observed"},
        {"status": "reconciled", "number": None, "reason": "reconciled_after_unknown"},
    ],
)
async def test_clients_reject_inconsistent_draft_evidence(changes: JsonObject) -> None:
    item = action()
    if changes.get("status") in ("unknown", "refused"):
        item.update(external_id=None, number=None)
    document = page({**item, **changes})

    await assert_invalid_read(
        document,
        ["actions", RUN, "--json"],
        "kora_actions",
        ARGS,
        private="private_review",
    )


@pytest.mark.asyncio
async def test_clients_accept_a_short_final_action_page() -> None:
    document = page(action())

    cli, result = await read_through_clients(
        document,
        ["actions", RUN, "--json", "--limit", "2"],
        "kora_actions",
        {**ARGS, "limit": 2},
    )

    assert cli.code == 0
    assert result["isError"] is False
    assert result["structuredContent"] == json.loads(cli.stdout) == document
