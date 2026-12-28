import asyncio

import pytest
from sqlalchemy import select

from kora.db.tables import graph_version
from kora.db.team_authentication import TeamDirectory
from kora.engine.custom_publishers import PublicationPlan
from kora.engine.publication_authority import review_question
from kora.ir.structured_output import parse_structured_output
from kora.models.action_status import ExternalActionPage
from kora.models.inbox import InboxPage
from kora.plugins.publisher.offline import Simulation
from kora.protocols.publisher import Grant, PublicationIntent, PublisherCatalog
from tests.engine.graph_output_cases import child
from tests.engine.test_custom_publishers import PAGE
from tests.plugins.authentication.test_oidc import SUBJECT
from tests.team_authorization.test_inbox import INBOX, configure
from tests.team_authorization.test_team_worker import (
    ANSWER,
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
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_confluence_review_uses_the_inbox_result_and_exact_destination(
    case: TeamCase, directory: TeamDirectory
) -> None:
    await configure(case, directory)
    review = child(case.ir, "graph", "nodes", "review")
    review["description"] = f"Publish to {PAGE.name}?"
    host = Simulation(PAGE)
    async with case.open() as (_, browser):
        operator = await case.login(browser, SUBJECT)
        graph_id, version = await case.publish(browser, operator)
    grant = Grant(
        namespace_id=case.service.namespace_id,
        graph_id=graph_id,
        graph_version_id=version.removeprefix("gv_"),
        step="review",
        destination=PAGE.name,
    )
    async with case.service.database.read_transaction() as reader:
        digest = await reader.scalar(
            select(graph_version.c.deployment_digest).where(
                graph_version.c.id == grant.graph_version_id
            )
        )
    assert isinstance(digest, str)
    content = parse_structured_output(ANSWER).canonical_bytes()

    async def result(run_id: str, node_id: str) -> tuple[PublicationIntent, bytes]:
        return PublicationIntent(
            grant=grant,
            target=PAGE,
            run_id=run_id,
            node_id=node_id,
            approval_id=item.id,
            approval_revision=item.revision(),
            artifact_id=item.result_id,
            artifact_digest=item.result_digest,
            checks={"source": item.source_digest, "schema": item.schema_digest},
        ), content

    case.service.publication = PublicationPlan(
        grant,
        digest,
        PublisherCatalog((host.binding(),), (grant,)),
        result,
    )

    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        reviewer = await case.login(browser, "colleague")
        run = await case.start(browser, operator, version)
        async with asyncio.timeout(30):
            await worker.run_once()
        pending = await browser.get(INBOX, headers=reviewer)
        (item,) = InboxPage.model_validate_json(pending.content).items
        assert item.question == review_question(PAGE)
        assert not host.pages
        approved = await browser.post(
            f"{INBOX}/{item.id}/respond",
            headers=reviewer,
            json={"revision": item.revision(), "decision": "approve"},
        )
        assert approved.status_code == 200, approved.text
        async with asyncio.timeout(10):
            while True:
                response = await browser.get(
                    f"/api/v1/namespaces/default/runs/{run}/actions", headers=reviewer
                )
                page = ExternalActionPage.model_validate_json(response.content)
                if page.items and page.items[0].status == "created":
                    break
                await asyncio.sleep(0.05)

    assert len(host.pages) == 1
    assert host.pages[0].content == content
    assert page.items[0].approval_id == item.id
    assert page.items[0].url == "https://team.atlassian.net/wiki/spaces/OPS/pages/1"
