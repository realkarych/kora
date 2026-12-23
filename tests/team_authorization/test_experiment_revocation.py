import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.evaluations import EvaluationRoutes
from kora.api.experiment_runner import ExperimentRunner
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.experiments import Store
from kora.db.tables import event
from kora.db.team_authentication import TeamDirectory
from kora.ir.json import JsonObject
from kora.models.experiments import (
    ExperimentReceipt,
    ExperimentView,
)
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    SUITE,
    api_capture,
    command,
    open_pilot,
)
from tests.team_authorization.experiment_stand import (
    INPUT,
    approve,
    delivery,
    designate,
    label,
    paired,
    post,
    status_of,
)
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_critical_survives_revocation_and_cancels_the_running_ticket(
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
        experiment = ExperimentRunner(EvaluationRoutes(runner))
        proposal, report = await short_evaluation(pilot)
        fresh = await pilot.propose(key="other")
        alternative = await paired(pilot, fresh)
        owner = await designate(pilot, directory)
        other: JsonObject = SUITE.cases[2].params.model_dump()
        body = approve(proposal, report, owner) | {"cohort": [other, INPUT]}
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )
        first = await post(pilot, delivery(opened, 1, other), operator=True)
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
            await post(pilot, delivery(opened, 2), operator=True)
            claim = await pilot.worker.next_claim()

        await label(pilot, owner, first.json()["item"], "billing")
        critical = await status_of(pilot)
        async with service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == owner)
                .values(
                    approve=False, updated_at=service.clock.now() + timedelta(seconds=1)
                )
            )
        pending = await pilot.report(fresh)
        await post(
            pilot, approve(fresh, alternative, owner) | {"key": "premature"}, status=409
        )
        await experiment.step()
        await pilot.worker.execute(claim)
        await experiment.step()
        gate = await pilot.report(proposal)
        async with service.database.read_snapshot() as reader:
            saved = await Store(reader, report.plan.graph_id).series()
            cancellation = await reader.scalar(
                select(event.c.payload).where(
                    event.c.run_id == claim.run_id,
                    event.c.kind == "run.cancellation_requested",
                )
            )

        assert critical.state == "critical"
        assert "experiment_active" in pending.blockers
        assert saved
        assert saved.state == "critical"
        assert cancellation
        assert cancellation["reason"] == "critical"
        assert "critical" in gate.blockers
        assert "release" not in gate.actions
        assert "reject" not in gate.actions

        ready = await pilot.report(fresh)
        selected = await pilot.submit(pilot.maker, command(fresh, "release", ready))
        after = await status_of(pilot)
        repeated = await pilot.submit(
            pilot.author,
            {
                "key": "same-prompt",
                "action": "propose",
                "candidate_id": report.plan.candidate.candidate_id,
                "expected_revision": selected.revision,
                "suite": pilot.suite.model_dump(mode="json"),
                "rules": pilot.rules.model_dump(mode="json"),
            },
        )
        retry = await paired(pilot, repeated)
        bypass = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(repeated, "release", retry)
        )

        assert ready.eligible
        assert selected.selected == fresh.trial
        assert after == ExperimentView()
        assert repeated.trial != proposal.trial
        assert retry.plan.trial.prompt_digest == report.plan.trial.prompt_digest
        assert retry.blockers == ("experiment_stale",)
        assert "release" not in retry.actions
        assert bypass.status_code == 409
