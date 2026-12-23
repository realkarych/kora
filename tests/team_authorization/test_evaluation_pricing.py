import asyncio
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.team_authentication import TeamDirectory
from kora.models.evaluations import TopicSuite
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    FIRST,
    RULES,
    SUITE,
    api_capture,
    command,
    open_pilot,
)
from tests.team_authorization.test_candidates import SOURCE
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False])
async def test_every_repeat_and_missing_price_block_release(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
    known: bool,
) -> None:
    suite = TopicSuite(name="late-courier", cases=(SUITE.cases[1],))
    rules = RULES.model_copy(
        update={"require_price": True, "repeats": 2 if known else 1}
    )
    source = FIRST if known else SOURCE.replace("Return", "New recording. Return")
    async with open_pilot(
        case, directory, client, preparer, tmp_path, suite, rules
    ) as pilot:
        receipt = await pilot.propose(source)
        await pilot.start(receipt)
        running = await pilot.report(receipt)
        runner = case.service.evaluations
        assert runner is not None

        early = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(receipt, "release", running)
        )
        async with asyncio.timeout(30):
            for _ in range(2 * rules.repeats):
                await runner.step()
                await pilot.worker.run_once()
        report = await pilot.finish(receipt)
        refused = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(receipt, "release", report)
        )
        attempts = {
            side.attempts[0]
            for row in report.pairs
            for side in (row.baseline, row.candidate)
        }

        assert early.status_code == refused.status_code == 409
        assert len(attempts) == 2 * rules.repeats
        assert report.actions == ("reject",)
        assert "price_incomplete" in report.blockers
        assert ("wrong_topic" if known else "failed") in report.blockers
        assert all(
            row.candidate.outcome == ("fail" if known else "failed")
            for row in report.pairs
        )
        assert report.scores.complete == (2 if known else 0)
        assert report.scores.regressions == (2 if known else 0)
