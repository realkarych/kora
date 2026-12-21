import json
from hashlib import sha256

import pytest

from kora.client import ClientError, KoraClient
from kora.ir.cost import RunCost
from kora.ir.json import JsonObject
from kora.protocols.inbox import BoundApprovalItem, BoundInboxAnswer
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.client.test_event_identity import assert_invalid_read
from tests.ir.vcs_ref_cases import example

ITEM = "1" * 26
NEXT = "2" * 26
COMMIT = "a" * 40
OTHER = "b" * 40
PRIVATE = "private-approval-canary"


def approval() -> JsonObject:
    return {
        "version": 2,
        "id": ITEM,
        "run_id": "run_" + ITEM,
        "graph_version_id": "gv_" + NEXT,
        "step": "approve",
        "channel": "inbox",
        "status": "pending",
        "deadline": None,
        "context_artifact_version_id": None,
        "bound_commit_sha": COMMIT,
        "bound_digests": {},
        "observed_head_sha": None,
        "target_ref": {**example(), "commit": COMMIT},
        "form": {"question": PRIVATE},
        "cost_digest": None,
        "error": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing", "changed", "extra", "commit"])
async def test_bound_clients_refuse_an_inconsistent_review(change: str) -> None:
    item = approval()
    cost: JsonObject = {
        "version": 1,
        "as_of": "2026-12-18T09:00:00Z",
        "observed_at": None,
        "completeness": "complete",
        "usd_estimate": "0",
        "known_usd_estimate": "0",
        "pricing_status": "estimated",
        "missing_report_attempts": 0,
        "attribution_gap_attempts": 0,
        "observation_gap_attempts": 0,
        "models": [],
    }
    if change != "extra":
        snapshot = RunCost.model_validate(cost)
        item["cost_digest"] = sha256(snapshot.model_dump_json().encode()).hexdigest()
    if change == "commit":
        item["target_ref"] = {**example(), "commit": OTHER}
    revision = BoundApprovalItem.model_validate(item).revision()
    if change == "changed":
        cost["as_of"] = "2026-12-19T09:00:00Z"
    response: JsonObject = {
        "item": item,
        "revision": revision,
        "cost": None if change == "missing" else cost,
    }

    await assert_invalid_read(
        response,
        ["bound-inbox", ITEM, "--json"],
        "kora_bound_inbox",
        {"namespace": "default", "item": ITEM},
        private=PRIVATE,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["status", "order", "cursor", "empty", "repeated", "ref"]
)
async def test_bound_inbox_checks_status_and_keyset_page(change: str) -> None:
    item = approval()
    if change == "status":
        item["status"] = "approved"
    if change == "ref":
        item["target_ref"] = {**example(), "commit": OTHER}
    body: JsonObject = {
        "items": [{**item, "id": NEXT}, item] if change == "order" else [item],
        "next_cursor": NEXT if change in ("cursor", "empty") else None,
    }
    if change == "empty":
        body["items"] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, json.dumps(body).encode())

    async with peer(handle) as api, KoraClient(api.url, CREDENTIAL) as client:
        with pytest.raises(ClientError) as error:
            await client.list_bound_inbox(
                "default", cursor=ITEM if change == "repeated" else None
            )

    assert error.value.code == "CLT003"


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [None, COMMIT, OTHER])
async def test_answer_allows_an_absent_head_but_never_a_different_one(
    observed: str | None,
) -> None:
    response = {
        "id": ITEM,
        "decision": "approve",
        "status": "approved",
        "node_status": "succeeded",
        "bound_commit_sha": COMMIT,
        "observed_head_sha": observed,
    }
    answer = BoundInboxAnswer(revision="a" * 64, decision="approve")

    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, json.dumps(response).encode())

    async with peer(handle) as api, KoraClient(api.url, CREDENTIAL) as client:
        if observed == OTHER:
            with pytest.raises(ClientError) as error:
                await client.respond_bound_inbox("default", ITEM, answer)

            assert error.value.code == "CLT003"
        else:
            result = await client.respond_bound_inbox("default", ITEM, answer)

            assert result.document == response


@pytest.mark.asyncio
async def test_bound_inbox_preserves_invalidated_history_and_legacy_cost() -> None:
    item: JsonObject = {
        **approval(),
        "status": "invalidated",
        "target_ref": None,
        "observed_head_sha": OTHER,
        "error": {"error_class": "candidate_moved", "reason": "candidate_moved"},
    }
    review: JsonObject = {
        "item": item,
        "revision": BoundApprovalItem.model_validate(item).revision(),
        "cost": None,
    }
    page: JsonObject = {
        "items": [item, {**approval(), "id": NEXT}],
        "next_cursor": NEXT,
    }

    async def handle(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        body = page if b"status=all" in request else review
        reply(writer, json.dumps(body).encode())

    async with peer(handle) as api, KoraClient(api.url, CREDENTIAL) as client:
        listed = await client.list_bound_inbox("default", status="all", cursor="0" * 26)
        detail = await client.get_bound_inbox_item("default", ITEM)

    assert listed.document == page
    assert detail.document == review
