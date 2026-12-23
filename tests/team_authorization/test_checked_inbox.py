import asyncio
from pathlib import Path

import pytest
from httpx import Response
from pydantic import MISSING
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import approval_request, artifact_version, run, wait
from kora.db.team_authentication import TeamDirectory
from kora.models.inbox import InboxPage, InboxReview
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.checked_stand import (
    GRAPH,
    INBOX,
    MESSAGE,
    RULES,
    recording,
    replace_source,
    start,
)
from tests.team_authorization.evaluation_stand import api_capture, open_pilot
from tests.team_authorization.test_candidates import BASE
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_checked_inbox(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with case.service.database.transaction() as writer:
        await writer.execute(
            update(directory.membership)
            .where(directory.membership.c.owner_id == case.colleague)
            .values(approve=True)
        )
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        rules=RULES,
        baseline=GRAPH,
        recorded=recording(case),
    ) as pilot:
        identity = await start(pilot, MESSAGE, "matched")

        page = await pilot.browser.get(INBOX, headers=pilot.maker)
        (item,) = InboxPage.model_validate_json(page.content).items
        detail = await pilot.browser.get(INBOX + "/" + item.id, headers=pilot.maker)

        assert detail.status_code == 200, detail.text
        review = InboxReview.model_validate_json(detail.content)
        assert review.item.run_id == identity
        assert review.evidence is not MISSING
        assert review.evidence.message == MESSAGE
        assert review.evidence.positions == (8, 15)

        assert detail.headers["cache-control"] == "no-store"
        assert MESSAGE not in page.text
        assert review.evidence.proof == item.proof

        path = INBOX + "/" + item.id
        answer = {"decision": "approve", "revision": review.revision}

        async def approve() -> Response:
            return await pilot.browser.post(
                path + "/respond", json=answer, headers=pilot.maker
            )

        original = await replace_source(
            pilot, identity, b'{"message":"Different courier"}'
        )
        stale = await approve()
        failed = await pilot.browser.get(path, headers=pilot.maker)
        await replace_source(pilot, identity, original)

        assert stale.status_code == failed.status_code == 409
        assert MESSAGE not in stale.text + failed.text

        membership = update(directory.membership).where(
            directory.membership.c.owner_id == case.colleague
        )
        async with case.service.database.transaction() as writer:
            await writer.execute(membership.values(transcripts=False))
        revoked = await approve()
        async with case.service.database.transaction() as writer:
            await writer.execute(membership.values(transcripts=True))

        assert revoked.status_code == 403

        answers = await asyncio.gather(approve(), approve())
        result = await pilot.browser.get(
            BASE + "/runs/" + identity + "/result", headers=pilot.maker
        )

        assert sorted(a.status_code for a in answers) == [200, 409]
        assert result.status_code == 200, result.text

        unmatched = await start(pilot, "Where is my order?", "manual")
        history = await pilot.browser.get(
            BASE + "/runs/" + unmatched + "/events", headers=pilot.maker
        )

        assert history.status_code == 200, history.text
        assert any(
            event["kind"] == "node.failed"
            and event.get("reason") == "manual_source_verification"
            for event in history.json()["items"]
        )
        assert any(
            event.get("selected_targets") == ["manual_source_verification"]
            for event in history.json()["items"]
        )
        assert "Where is my order?" not in history.text
        assert "approval.requested" not in history.text
        async with case.service.database.read_snapshot() as reader:
            assert (
                await reader.scalar(
                    select(run.c.status).where(run.c.id == unmatched[4:])
                )
                == "failed"
            )
            assert (await reader.scalars(select(approval_request.c.status))).all() == [
                "approved"
            ]

        invalid_run = await start(pilot, "Invalid quote", "invalid")
        failure = await pilot.browser.get(
            BASE + "/runs/" + invalid_run + "/events", headers=pilot.maker
        )

        assert failure.status_code == 200
        events = failure.json()["items"]
        assert any(
            event["kind"] == "node.failed"
            and event.get("node_path") == "quote_source"
            and event.get("reason") == "artifact_invalid"
            for event in events
        )
        assert all(
            event.get("reason") != "manual_source_verification" for event in events
        )
        assert all(event["kind"] != "branch.selected" for event in events)
        assert "approval.requested" not in failure.text

        await start(pilot, MESSAGE, "expire")
        listing = await pilot.browser.get(INBOX, headers=pilot.maker)
        (expiring,) = InboxPage.model_validate_json(listing.content).items
        assert expiring.proof is not MISSING
        url = INBOX + "/" + expiring.id + "/respond"
        candidate = {"decision": "approve", "revision": expiring.revision()}
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(artifact_version)
                .where(artifact_version.c.id == expiring.proof.report_id)
                .values(inline={"matched": True})
            )

        invalid = await pilot.browser.post(url, json=candidate, headers=pilot.maker)
        clock = case.service.clock
        assert isinstance(clock, AuthorityClock)
        clock.moment = expiring.deadline
        expired = await pilot.browser.post(url, json=candidate, headers=pilot.maker)

        assert invalid.status_code == expired.status_code == 409
        async with case.service.database.read_snapshot() as reader:
            assert (
                await reader.scalar(
                    select(approval_request.c.status).where(
                        approval_request.c.id == expiring.id
                    )
                )
                == "expired"
            )
            assert (
                await reader.scalar(select(wait.c.id).where(wait.c.status == "open"))
                is None
            )
