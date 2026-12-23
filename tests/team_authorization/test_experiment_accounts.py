import asyncio
from pathlib import Path

import pytest

from kora.api.evaluations import EvaluationRoutes
from kora.api.experiment_runner import ExperimentRunner
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.experiments import Store
from kora.db.team_authentication import TeamDirectory
from kora.models.experiments import ExperimentReceipt, ExperimentView
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    api_capture,
    open_pilot,
)
from tests.team_authorization.experiment_stand import (
    action,
    approve,
    delivery,
    designate,
    paired,
    post,
    renew,
    status_of,
)
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_account_revision_retires_only_the_settled_obsolete_series(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    service = case.service
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        scheduler = service.scheduler
        runner = service.evaluations
        assert scheduler
        assert runner
        scheduler.triggers = None
        proposal, report = await short_evaluation(pilot)
        owner = await designate(pilot, directory)
        body = approve(proposal, report, owner) | {"role": "required"}
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )
        first = delivery(opened, 1)
        await post(pilot, first, operator=True)
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
        await ExperimentRunner(EvaluationRoutes(runner)).step()
        graph = report.plan.graph_id
        async with service.database.read_snapshot() as reader:
            store = Store(reader, graph)
            history = await store.history(proposal.plan_id[3:])
            tickets = await store.tickets(proposal.plan_id[3:])

        await case.enable(graph, True)
        await post(pilot, first, operator=True, status=409)
        fresh = await pilot.propose(key="fresh")
        ready = await paired(pilot, fresh)
        assert ready.eligible, ready.blockers
        approved = approve(fresh, ready, owner) | {"key": "new-series"}
        new = ExperimentReceipt.model_validate_json(
            (await post(pilot, approved)).content
        )
        await post(
            pilot, delivery(new, 1) | {"key": "new-delivery"}, operator=True, status=409
        )
        view = await status_of(pilot)
        async with service.database.read_snapshot() as reader:
            store = Store(reader, graph)
            old = await store.series(identity=proposal.plan_id[3:])
            preserved = await store.history(proposal.plan_id[3:])
            assignments = await store.tickets(proposal.plan_id[3:])

        assert view.plan_id == fresh.plan_id
        assert view.state == "open"
        assert view.assigned == 0
        assert view.series
        assert view.series.baseline == report.plan.baseline
        assert old
        assert old.state == "stale"
        assert old.report is None
        assert preserved == history
        assert assignments == tickets

        clock = service.clock
        assert isinstance(clock, AuthorityClock)
        clock.moment = view.series.expires_at
        await renew(pilot)

        expired = await status_of(pilot)
        await post(pilot, action(new, "finalize"), status=409)
        await post(pilot, approved, status=409)

        assert expired == ExperimentView()
