from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.console_routes import CSRF, SESSION
from kora.api.evaluations import EvaluationRoutes
from kora.api.experiment_runner import ExperimentRunner
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import event
from kora.db.team_authentication import TeamDirectory
from kora.models.errors import ApiErrorCode
from kora.models.experiments import ExperimentReceipt
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    api_capture,
    open_pilot,
)
from tests.team_authorization.experiment_stand import (
    INPUT,
    Draws,
    approve,
    delivery,
    designate,
    pending_revision,
    post,
)
from tests.team_authorization.test_candidates import BASE, PATH
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_team_browser import mutation
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_operator_cannot_cancel_an_assigned_baseline_ticket(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    service = case.service
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, randomness=Draws(0)
    ) as pilot:
        proposal, report = await short_evaluation(pilot)
        assert service.scheduler
        service.scheduler.stop()
        reviewer = await designate(pilot, directory)
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, approve(proposal, report, reviewer))).content
        )
        ordinary = await pilot.browser.post(
            PATH + "/runs",
            headers=pilot.author | {"idempotency-key": "ordinary"},
            json={"params": INPUT, "graph_version": proposal.baseline},
        )
        assert ordinary.status_code == 201, ordinary.text
        standard = ordinary.json()["run_id"]
        operator = report.plan.submitted_by
        revision = await pending_revision(pilot, operator, standard)
        normal = BASE + "/runs/" + standard
        allowed = await pilot.browser.get(
            normal + "/cancel-preview", headers=pilot.author
        )
        assert allowed.status_code == 200
        assert allowed.json()["revision"] == revision
        cancelled = await pilot.browser.post(
            normal + "/cancel", headers=pilot.author, json={"revision": revision}
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        request = delivery(opened, 1)
        assigned = await post(pilot, request, operator=True)
        receipt = ExperimentReceipt.model_validate_json(assigned.content)
        assert receipt.arm == "A"
        assert receipt.actor_id == operator
        assert receipt.run_id
        target = BASE + "/runs/" + receipt.run_id
        current = await pending_revision(pilot, operator, receipt.run_id)

        preview = await pilot.browser.get(
            target + "/cancel-preview", headers=pilot.author
        )
        stale = await pilot.browser.post(
            target + "/cancel", headers=pilot.author, json={"revision": revision}
        )
        apply = await pilot.browser.post(
            target + "/cancel", headers=pilot.author, json={"revision": current}
        )
        session = pilot.team.console.sessions.start_team(operator)
        assert session
        pilot.browser.cookies.set(SESSION, session[0])
        pilot.browser.cookies.set(CSRF, session[1].csrf)
        console_preview = await pilot.browser.get(
            "/console" + target + "/cancel-preview", headers=SAME_ORIGIN
        )
        console_apply = await pilot.browser.post(
            "/console" + target + "/cancel",
            headers=mutation(pilot.browser),
            json={"revision": current},
        )
        pilot.browser.cookies.clear()
        async with service.database.read_snapshot() as reader:
            effects = await reader.scalar(
                select(event.c.id).where(
                    event.c.run_id == receipt.run_id[4:],
                    event.c.kind == "run.cancellation_requested",
                )
            )

        for response in (preview, stale, apply, console_preview, console_apply):
            assert response.status_code == 404, response.text
            assert set(response.json()) == {"error"}
            assert response.json()["error"]["code"] == ApiErrorCode.NOT_FOUND
        assert effects is None
        assert await pending_revision(pilot, operator, receipt.run_id) == current
        assert (await post(pilot, request, operator=True)).json() == assigned.json()

        runner = service.evaluations
        assert runner
        await case.enable(report.plan.graph_id, False)

        await ExperimentRunner(EvaluationRoutes(runner)).step()
        async with service.database.read_snapshot() as reader:
            reason = await reader.scalar(
                select(event.c.payload).where(
                    event.c.run_id == receipt.run_id[4:],
                    event.c.kind == "run.cancellation_requested",
                )
            )

        assert reason
        assert reason["reason"] == "stale"
