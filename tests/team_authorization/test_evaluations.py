import asyncio
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.team_authentication import TeamDirectory
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    api_capture,
    command,
    open_pilot,
)
from tests.team_authorization.test_candidates import BASE
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_recorded_release_journey(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path) as pilot:
        scheduler = case.service.scheduler
        runner = case.service.evaluations
        assert scheduler is not None
        assert runner is not None
        scheduler.triggers = None
        proposal = await pilot.propose()
        await pilot.start(proposal)

        async with asyncio.timeout(60):
            for index in range(8):
                advanced = await runner.step()
                assert advanced
                claim = await pilot.worker.next_claim()
                if index == 6:
                    path = BASE + "/runs/run_" + claim.run_id
                    preview = await pilot.browser.get(
                        path + "/cancel-preview", headers=pilot.author
                    )
                    cancelled = await pilot.browser.post(
                        path + "/cancel",
                        headers=pilot.author,
                        json={"revision": preview.json()["revision"]},
                    )
                    assert cancelled.status_code == 200, cancelled.text
                await pilot.worker.execute(claim)
        report = await pilot.finish(proposal)

        assert report.scores.complete == 3, report.model_dump_json()
        assert report.scores.baseline_paired == report.scores.candidate_paired == 2
        assert report.scores.baseline == 3
        assert report.scores.candidate == 2
        assert report.scores.regressions == 1
        assert report.pairs[1].change == "regressed"
        assert report.pairs[3].candidate.outcome == "cancelled"
        assert report.actions == ("reject",)

        refused = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(proposal, "release", report)
        )
        rejection = await pilot.submit(pilot.maker, command(proposal, "reject", report))
        assert refused.status_code == 409
        assert rejection.selected == rejection.baseline
