import asyncio
from pathlib import Path

import pytest

from kora.api.console_routes import CSRF, SESSION
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.team_authentication import TeamDirectory
from kora.models.evaluations import Evaluations
from kora.models.experiments import ExperimentReceipt
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    FIXED,
    SUITE,
    api_capture,
    command,
    open_pilot,
)
from tests.team_authorization.experiment_stand import (
    INPUT,
    Draws,
    action,
    approve,
    delivery,
    designate,
    label,
    post,
    renew,
    status_of,
)
from tests.team_authorization.test_team_clients import pair
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_full_recorded_rehearsal_blocks_imbalanced_release(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    arms = "BABBBABBBBBB"
    draw = Draws(*(int(arm == "B") for arm in arms))
    clock = case.service.clock
    assert isinstance(clock, AuthorityClock)
    async with open_pilot(
        case, directory, client, preparer, tmp_path, randomness=draw
    ) as pilot:
        scheduler = case.service.scheduler
        runner = case.service.evaluations
        assert scheduler
        assert runner
        scheduler.triggers = None
        proposal = await pilot.propose(FIXED)
        await pilot.start(proposal)
        for _ in range(2 * len(SUITE.cases)):
            async with asyncio.timeout(15):
                await runner.step()
                await pilot.worker.run_once()
        report = await pilot.finish(proposal)
        assert report.eligible
        assert report.scores.complete == 4
        owner = await designate(pilot, directory)
        body = approve(proposal, report, owner)
        body.update(role="required", cohort=[INPUT for _ in arms])
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )

        for index, arm in enumerate(arms, 1):
            request = delivery(opened, index)
            accepted = await post(pilot, request, operator=True)
            receipt = ExperimentReceipt.model_validate_json(accepted.content)
            assert receipt.item
            assert receipt.arm == arm
            async with asyncio.timeout(20):
                await pilot.worker.run_once()
            if index == 1:
                replay = await post(pilot, request, operator=True)
                assert replay.json() == accepted.json()
                await label(pilot, owner, receipt.item, "delivery")
                await label(pilot, owner, receipt.item, "other", 1)
            await label(pilot, owner, receipt.item, "billing", 2 if index == 1 else 0)
        full = await status_of(pilot)
        assert full.series
        seal = action(opened, "finalize")
        await post(pilot, seal, status=409)
        clock.moment = full.series.cutoff
        await renew(pilot)
        session = pilot.team.console.sessions.start_team(proposal.actor_id)
        assert session
        pilot.browser.cookies.set(SESSION, session[0])
        pilot.browser.cookies.set(CSRF, session[1].csrf)
        cli, _ = await pair(pilot.browser)
        author = {"authorization": "Bearer " + cli.token}
        pilot.browser.cookies.clear()
        saved = await post(pilot, seal)
        repeated = await post(pilot, seal)
        closed = await status_of(pilot)
        decision = await pilot.report(proposal)
        release = command(proposal, "release", decision)
        denied = await pilot.browser.post(EVAL, headers=author, json=release)
        blocked = await pilot.browser.post(EVAL, headers=pilot.maker, json=release)
        listing = await pilot.browser.get(EVAL, headers=pilot.maker)

        assert saved.json() == repeated.json()
        assert closed.report
        assert closed.report.baseline.incorrect == 2
        assert closed.report.trial.correct == 10
        assert closed.report.imbalance_p == 0.03857421875
        assert "imbalance" in closed.report.blockers
        assert not closed.report.release_allowed
        assert "experiment_blocked" in decision.blockers
        assert denied.status_code == 403
        assert blocked.status_code == 409
        assert (
            Evaluations.model_validate_json(listing.content).selected
            == proposal.baseline
        )
