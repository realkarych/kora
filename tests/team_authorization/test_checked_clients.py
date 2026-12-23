import json
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import MISSING
from sqlalchemy import update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import ClientError, KoraClient
from kora.db.team_authentication import TeamDirectory
from kora.models.evaluations import Classification, QuotedClassification
from kora.models.inbox import InboxPage
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.client.test_event_identity import assert_invalid_read
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.checked_stand import (
    FIXED,
    GRAPH,
    INBOX,
    MESSAGE,
    RULES,
    drive,
    recording,
    start,
)
from tests.team_authorization.evaluation_stand import (
    SUITE,
    api_capture,
    connected,
    open_pilot,
)
from tests.team_authorization.test_git_release import operate, tools
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_checked_clients(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    replies = recording(case)
    key, recorded = replies.replies[0]
    assert isinstance(recorded, QuotedClassification)
    changed = replace(
        replies,
        replies=(
            (key, recorded.model_copy(update={"quote": "late"})),
            *replies.replies[1:],
        ),
    )
    assert changed.profile != replies.profile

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
        SUITE.model_copy(update={"cases": SUITE.cases[1:2]}),
        RULES,
        baseline=GRAPH,
        recorded=replies,
    ) as pilot:
        proposal = await pilot.propose(FIXED)
        await pilot.start(proposal)
        await drive(pilot)
        report = await pilot.finish(proposal)
        assert report.eligible
        await start(pilot, MESSAGE, "parity")
        page = await pilot.browser.get(INBOX, headers=pilot.maker)
        (item,) = InboxPage.model_validate_json(page.content).items
        async with connected(pilot, preparer, client) as (stand, authority):
            origin = str(stand.browser.base_url).rstrip("/")
            token = pilot.maker["authorization"].removeprefix("Bearer ")
            env = {
                "KORA_URL": origin,
                "KORA_NAMESPACE": "default",
                "KORA_TOKEN": token,
                "KORA_MCP_TOKEN": pilot.mcp,
                "KORA_CA_BUNDLE": str(authority),
            }
            async with (
                tools(env, "operating") as operating,
                KoraClient(origin, token, ca_bundle=authority) as python,
            ):
                review = await python.inbox("default", item.id)
                cli = await kora(["inbox", item.id, "--json"], env)
                wire = await operating.request(
                    "tools/call",
                    {
                        "name": "kora_inbox",
                        "arguments": {"namespace": "default", "item": item.id},
                    },
                )
                direct = await python.evaluations(
                    "default", "support_topic", plan=proposal.plan_id
                )
                listing = await kora(
                    [
                        "eval",
                        "reports",
                        "support_topic",
                        "--plan",
                        proposal.plan_id,
                        "--json",
                    ],
                    env,
                )
                repeated = await operate(
                    operating, "evaluations", plan=proposal.plan_id
                )
                rejected = await stand.browser.post(
                    INBOX + "/" + item.id + "/respond",
                    json={"decision": "reject", "revision": item.revision()},
                    headers=pilot.maker,
                )

                assert cli.code == listing.code == 0
                assert (
                    json.loads(cli.stdout)
                    == review.document
                    == child(wire, "result", "structuredContent")
                )
                assert child(review.document, "evidence")["positions"] == [8, 15]
                assert json.loads(listing.stdout) == direct.document == repeated
                assert direct.response.report == report
                assert rejected.status_code == 200
                assert rejected.json()["run_status"] == "failed"

    (pair,) = report.pairs
    stripped = pair.baseline.model_copy(
        update={"output": Classification(topic="delivery"), "evidence": MISSING}
    )
    altered = pair.model_copy(update={"baseline": stripped})
    foreign = direct.response.model_copy(
        update={"report": report.model_copy(update={"pairs": (altered,)})}
    )
    denied = direct.response.model_copy(
        update={"can_read": False, "can_propose": False}
    )

    async def reject_report(body: bytes) -> None:
        async def handle(reader: Reader, writer: Writer) -> None:
            await read_request(reader)
            reply(writer, body)

        async with peer(handle) as api, KoraClient(api.url, CREDENTIAL) as transport:
            with pytest.raises(ClientError) as failure:
                await transport.evaluations(
                    "default", "support_topic", plan=proposal.plan_id
                )

        assert failure.value.code == "CLT003"

    await reject_report(foreign.model_dump_json().encode())
    await reject_report(denied.model_dump_json().encode())
    await assert_invalid_read(
        foreign.model_dump(mode="json"),
        ["eval", "reports", "support_topic", "--plan", proposal.plan_id, "--json"],
        "kora_evaluations",
        {"namespace": "default", "graph": "support_topic", "plan": proposal.plan_id},
        private=report.report_digest,
    )
