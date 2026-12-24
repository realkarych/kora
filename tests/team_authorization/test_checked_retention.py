from pathlib import Path

import pytest
from pydantic import MISSING
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import approval_request, artifact_lineage, artifact_version
from kora.db.team_authentication import TeamDirectory
from kora.models.eval_compare import EvalReport
from kora.models.inbox import InboxPage
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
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
    EVAL,
    SUITE,
    api_capture,
    open_pilot,
)
from tests.team_authorization.test_candidates import BASE
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["report", "result"])
async def test_missing_quote_output_requires_valid_proof_and_lineage(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
    output: str,
) -> None:
    database = case.service.database
    suite = SUITE.model_copy(update={"cases": SUITE.cases[:1]})
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        suite,
        RULES,
        baseline=GRAPH,
        recorded=recording(case),
    ) as pilot:
        proposal = await pilot.propose(FIXED)
        await pilot.start(proposal)
        await drive(pilot)
        report = await pilot.finish(proposal)
        (pair,) = report.pairs
        candidate = pair.candidate
        assert candidate.evidence is not MISSING
        assert candidate.output is not None
        proof = candidate.evidence.proof
        identity, peer = proof.report_id, proof.receipt_id
        if output == "result":
            identity, peer = peer, identity
        path = f"{BASE}/runs/{candidate.run_id}/result"
        comparison = {
            "baseline_version_id": report.plan.baseline.version,
            "candidate_version_id": report.plan.trial.version,
            "cases": [
                {
                    "id": "quote",
                    "baseline_run_id": pair.baseline.run_id,
                    "candidate_run_id": candidate.run_id,
                    "expected": candidate.output.model_dump(),
                }
            ],
        }
        target = update(artifact_version).where(artifact_version.c.id == identity)
        other = update(artifact_version).where(artifact_version.c.id == peer)
        async with database.read_snapshot() as reader:
            sibling = await reader.scalar(
                select(artifact_version.c.inline).where(artifact_version.c.id == peer)
            )

        async def read() -> tuple[int, str, str]:
            result = await pilot.browser.get(path, headers=pilot.maker)
            response = await pilot.browser.post(
                EVAL + "/compare", headers=pilot.maker, json=comparison
            )
            assert response.status_code == 200, response.text
            (row,) = EvalReport.model_validate_json(response.content).cases
            error = result.json().get("error", {})
            return result.status_code, error.get("code", ""), row.candidate

        intact = await read()
        async with database.transaction() as writer:
            await writer.execute(target.values(inline=None))
        lost = await read()
        async with database.transaction() as writer:
            await writer.execute(target.values(payload_state="missing"))
        missing = await read()
        paired = await pilot.report(proposal)
        async with database.transaction() as writer:
            await writer.execute(target.values(payload_state="expired"))
        expired = await read()
        async with database.transaction() as writer:
            await writer.execute(other.values(inline={"invalid": True}))
        damaged = await read()
        async with database.transaction() as writer:
            await writer.execute(other.values(inline=sibling))
            await writer.execute(target.values(payload_digest="0" * 64))
        mismatched = await read()
        async with database.transaction() as writer:
            digest = proof.report_digest if output == "report" else proof.receipt_digest
            await writer.execute(target.values(payload_digest=digest))
            await writer.execute(
                update(artifact_lineage)
                .where(artifact_lineage.c.artifact_version_id == identity)
                .values(consumed_artifact_version_id=pair.baseline.summary_id)
            )
        misbound = await read()

        assert intact == (200, "", "pass")
        assert missing == expired == (404, "API001", "missing")
        assert paired.pairs[0].candidate.outcome == "missing"
        assert paired.pairs[0].candidate.output is None
        assert not paired.eligible
        assert (
            lost == damaged == mismatched == misbound == (503, "API011", "unavailable")
        )


@pytest.mark.asyncio
async def test_missing_quote_receipt_must_match_the_approved_proof(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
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
        run_id = await start(pilot, MESSAGE, "checked")
        page = await pilot.browser.get(INBOX, headers=pilot.maker)
        (item,) = InboxPage.model_validate_json(page.content).items
        assert item.proof is not MISSING
        approved = await pilot.browser.post(
            f"{INBOX}/{item.id}/respond",
            headers=pilot.maker,
            json={"decision": "approve", "revision": item.revision()},
        )
        assert approved.status_code == 200, approved.text
        path = f"{BASE}/runs/{run_id}/result"
        async with database.transaction() as writer:
            await writer.execute(
                update(artifact_version)
                .where(artifact_version.c.id == item.proof.receipt_id)
                .values(payload_state="missing", inline=None)
            )

        missing = await pilot.browser.get(path, headers=pilot.maker)
        form = item.model_dump(mode="json")
        form["proof"]["receipt_id"] = item.proof.report_id
        async with database.transaction() as writer:
            await writer.execute(
                update(approval_request)
                .where(approval_request.c.id == item.id)
                .values(form=form)
            )
        changed = await pilot.browser.get(path, headers=pilot.maker)

        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "API001"
        assert changed.status_code == 503
        assert changed.json()["error"]["code"] == "API011"
