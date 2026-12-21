import asyncio
from datetime import timedelta

import pytest

from kora.db.team_authentication import TeamDirectory
from kora.ir.json import parse_json_object
from kora.models.graphs import OpaqueObject
from kora.models.inbox import InboxPage, InboxReview
from tests.client.test_event_identity import assert_invalid_read
from tests.plugins.authentication.test_oidc import SUBJECT
from tests.team_authorization.test_inbox import INBOX, configure
from tests.team_authorization.test_team_worker import (
    TeamCase,
    api_capture,
    case,
    client,
    preparer,
    signer,
    storage_dir,
)

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["attempt", "step", "cost", "output"])
async def test_clients_refuse_unrelated_review_evidence(
    case: TeamCase, directory: TeamDirectory, change: str
) -> None:
    await configure(case, directory)
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        reviewer = await case.login(browser, "colleague")
        _, version = await case.publish(browser, operator)
        await case.start(browser, operator, version)
        async with asyncio.timeout(30):
            await worker.run_once()
        page = await browser.get(INBOX, headers=reviewer)
        (item,) = InboxPage.model_validate_json(page.content).items
        detail = await browser.get(f"{INBOX}/{item.id}", headers=reviewer)
        review = InboxReview.model_validate_json(detail.content)
    if change == "cost":
        cost = review.cost.model_copy(
            update={"as_of": review.cost.as_of + timedelta(seconds=1)}
        )
        altered = review.model_copy(update={"cost": cost})
    elif change == "output":
        changed = OpaqueObject({**review.result.output, "M1": "billing"})
        result = review.result.model_copy(update={"output": changed})
        altered = review.model_copy(update={"result": result})
    else:
        replacement = (
            {"attempt_id": "att_" + item.id}
            if change == "attempt"
            else {"node_path": item.step}
        )
        result = review.result.model_copy(update=replacement)
        altered = review.model_copy(update={"result": result})
    assert altered != review
    assert (
        InboxReview.model_validate_json(altered.model_dump_json()).revision
        == item.revision()
    )

    await assert_invalid_read(
        parse_json_object(altered.model_dump(mode="json")),
        ["inbox", item.id, "--json"],
        "kora_inbox",
        {"namespace": "default", "item": item.id},
        private=review.revision,
    )
