import asyncio
from pathlib import Path

import pytest
from httpx import Response
from pydantic import MISSING, ValidationError
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import approval_request, artifact_version, graph, run, wait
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
from tests.team_authorization.test_candidates import BASE, document
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_checked_inbox_binds_the_named_graph(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    name = "vendor_notice"
    question = "Accept this vendor routing?"
    source = GRAPH.replace("support_topic", name).replace(
        "Accept the topic for this request?", question
    )
    database = case.service.database
    async with database.transaction() as writer:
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
        browser = pilot.browser
        path = f"{BASE}/graphs/{name}"
        deployed = await browser.post(
            path + "/versions",
            json=document(tmp_path, source) | {"graph": name},
            headers=pilot.author,
        )
        assert deployed.status_code == 201, deployed.text
        async with database.read_snapshot() as reader:
            identity = await reader.scalar(
                select(graph.c.id).where(graph.c.name == name)
            )
        assert isinstance(identity, str)
        await case.enable(identity, True)
        started = await browser.post(
            path + "/runs",
            json={"params": {"message": MESSAGE}},
            headers=pilot.author | {"idempotency-key": "vendor"},
        )
        assert started.status_code == 201, started.text
        async with asyncio.timeout(15):
            await pilot.worker.run_once()

        page = await browser.get(INBOX, headers=pilot.maker)
        (item,) = InboxPage.model_validate_json(page.content).items
        url = f"{INBOX}/{item.id}"
        detail = await browser.get(url, headers=pilot.maker)
        review = InboxReview.model_validate_json(detail.content)

        assert item.version == 3
        assert item.proof is not MISSING
        assert item.graph == name
        assert item.question == question
        assert item.graph_version_id == deployed.json()["graph_version_id"]
        assert item.run_id == started.json()["run_id"]
        assert review.item == item
        assert review.revision == item.revision()
        assert review.evidence is not MISSING
        assert review.evidence.message == MESSAGE
        assert review.evidence.proof == item.proof
        assert MESSAGE not in page.text

        for field, value in (
            ("agent", "vendor"),
            ("step", "accept"),
            ("graph", "bad-name"),
        ):
            invalid = item.model_dump() | {field: value}

            with pytest.raises(ValidationError):
                type(item).model_validate(invalid)

        other = item.model_copy(update={"graph": "support_topic"})
        forged = item.proof.model_copy(update={"report_digest": "0" * 64})
        evidence = review.evidence.model_copy(update={"proof": forged})
        altered = review.model_copy(update={"evidence": evidence})

        with pytest.raises(ValidationError):
            InboxReview.model_validate_json(altered.model_dump_json())

        assert other.revision() != item.revision()

        async def approve(headers: dict[str, str], revision: str) -> Response:
            return await browser.post(
                url + "/respond",
                headers=headers,
                json={"decision": "approve", "revision": revision},
            )

        rename = update(graph).where(graph.c.id == identity)
        async with database.transaction() as writer:
            await writer.execute(rename.values(name="another_notice"))

        unavailable = await browser.get(url, headers=pilot.maker)
        refused = await approve(pilot.maker, review.revision)

        assert unavailable.status_code == refused.status_code == 409
        assert MESSAGE not in unavailable.text + refused.text

        async with database.transaction() as writer:
            await writer.execute(rename.values(name=name))

        denied = await approve(pilot.author, review.revision)
        stale = await approve(pilot.maker, other.revision())
        accepted = await approve(pilot.maker, review.revision)
        replay = await approve(pilot.maker, review.revision)

        assert denied.status_code == 403
        assert stale.status_code == replay.status_code == 409
        assert accepted.status_code == 200
        assert MESSAGE not in denied.text + stale.text + replay.text
        async with database.read_snapshot() as reader:
            owner = await reader.scalar(
                select(approval_request.c.approver["owner"].as_string()).where(
                    approval_request.c.id == item.id
                )
            )
        assert owner == case.colleague

        result = f"{BASE}/runs/{item.run_id}/result"
        original = await browser.get(result, headers=pilot.maker)
        async with database.transaction() as writer:
            await writer.execute(rename.values(name="another_notice"))

        mismatched = await browser.get(result, headers=pilot.maker)

        assert original.status_code == 200
        assert mismatched.status_code == 503
        assert MESSAGE not in mismatched.text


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
