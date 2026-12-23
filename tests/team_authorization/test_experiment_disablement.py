from pathlib import Path

import pytest

from kora.api.console_routes import CSRF, SESSION
from kora.api.evaluations import EvaluationRoutes
from kora.api.experiment_runner import ExperimentRunner
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.team_authentication import TeamDirectory
from kora.models.evaluations import Evaluations
from kora.models.experiments import ExperimentReceipt
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    api_capture,
    command,
    open_pilot,
)
from tests.team_authorization.experiment_stand import (
    approve,
    delivery,
    designate,
    paired,
    post,
)
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_disabled_account_keeps_other_finished_reports_readable(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        runner = case.service.evaluations
        scheduler = case.service.scheduler
        assert runner
        assert scheduler
        scheduler.triggers = None
        proposal, report = await short_evaluation(pilot)
        alternate = await pilot.propose(key="alternate")
        ready = await paired(pilot, alternate)
        assert ready.eligible
        reviewer = await designate(pilot, directory)
        opened = await post(pilot, approve(proposal, report, reviewer))
        series = ExperimentReceipt.model_validate_json(opened.content)
        await post(pilot, delivery(series, 1), operator=True)

        await case.enable(report.plan.graph_id, False)
        pending = await pilot.report(alternate)
        await ExperimentRunner(EvaluationRoutes(runner)).step()
        settled = await pilot.report(alternate)
        session = pilot.team.console.sessions.start_team(case.colleague)
        assert session
        pilot.browser.cookies.set(SESSION, session[0])
        pilot.browser.cookies.set(CSRF, session[1].csrf)
        console = await pilot.browser.get(
            "/console" + EVAL, params={"plan": alternate.plan_id}, headers=SAME_ORIGIN
        )
        pilot.browser.cookies.clear()
        refused = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(alternate, "release", settled)
        )
        await post(
            pilot, approve(alternate, ready, reviewer) | {"key": "second"}, status=409
        )

        assert "experiment_active" in pending.blockers
        assert "experiment_active" not in settled.blockers
        for current in (pending, settled):
            assert current.plan == ready.plan
            assert current.state == "finished"
            assert "stale" in current.blockers
            assert not current.eligible
            assert "release" not in current.actions
        assert console.status_code == 200, console.text
        assert Evaluations.model_validate_json(console.content).report == settled
        assert refused.status_code == 409
