import asyncio
from pathlib import Path

import pytest
from sqlalchemy import update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.experiments import Store
from kora.db.tables import run_inputs
from kora.db.team_authentication import TeamDirectory
from kora.models.experiments import ExperimentReceipt
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import api_capture, open_pilot
from tests.team_authorization.experiment_stand import (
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
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_changed_experiment_input_leaves_arm_spend_unknown(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    clock = case.service.clock
    assert isinstance(clock, AuthorityClock)
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, randomness=Draws(1, 0)
    ) as pilot:
        proposal, report = await short_evaluation(pilot)
        owner = await designate(pilot, directory)
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, approve(proposal, report, owner))).content
        )
        trial_id = None
        for number in range(2):
            response = await post(pilot, delivery(opened, number), operator=True)
            receipt = ExperimentReceipt.model_validate_json(response.content)
            assert receipt.item
            if receipt.arm == "B":
                trial_id = receipt.run_id
            async with asyncio.timeout(20):
                await pilot.worker.run_once()
            await label(pilot, owner, receipt.item, "billing")
        full = await status_of(pilot)
        assert full.series
        assert trial_id
        async with case.service.database.read_snapshot() as reader:
            tickets = await Store(reader, report.plan.graph_id).tickets(
                opened.plan_id[3:]
            )
        assert tickets[0].run_id == trial_id[4:]
        assert tickets[0].evidence is not None

        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(run_inputs)
                .where(run_inputs.c.run_id == trial_id[4:])
                .values(params=b'{"message":"changed"}')
            )
        clock.moment = full.series.cutoff
        await renew(pilot)
        await post(pilot, action(opened, "finalize"))
        closed = await status_of(pilot)

        assert closed.report
        assert not closed.report.release_allowed
        assert closed.report.baseline.unverified == 0
        assert closed.report.trial.unverified == 1
        assert closed.report.trial.cost.completeness == "unavailable"
        assert closed.report.trial.cost.missing_report_attempts == 1
        assert closed.report.trial.cost.usd_estimate is None
