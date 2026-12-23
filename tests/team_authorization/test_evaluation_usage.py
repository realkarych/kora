import asyncio
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import run
from kora.db.team_authentication import TeamDirectory
from kora.models.evaluations import EvaluationReport
from kora.models.worker_claims import WorkerClaim
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    FIXED,
    api_capture,
    command,
    open_pilot,
)
from tests.team_authorization.test_evaluation_evidence import ONE
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_cancelled_usage_after_run_finishes(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        runner = case.service.evaluations
        scheduler = case.service.scheduler
        clock = case.service.clock
        assert runner is not None
        assert scheduler is not None
        assert isinstance(clock, AuthorityClock)
        scheduler.triggers = None
        proposal = await pilot.propose(FIXED)
        await pilot.start(proposal)
        settling: list[EvaluationReport] = []
        started = clock.now()
        stopped = started + timedelta(seconds=1)
        closed = stopped + timedelta(seconds=1)

        async def stop_after_dispatch(claim: WorkerClaim, digest: str) -> None:
            await pilot.worker.dispatch(claim, digest)
            clock.moment = stopped
            await pilot.submit(pilot.author, command(proposal, "stop"))
            await runner.step()
            settling.append(await pilot.report(proposal))
            clock.moment = closed

        async with asyncio.timeout(30):
            await runner.step()
            await pilot.worker.run_once()
            await runner.step()
            claim = await pilot.worker.next_claim()
            await replace(pilot.worker, dispatch=stop_after_dispatch).execute(claim)
        report = await pilot.finish(proposal)
        clock.moment += timedelta(seconds=3)
        later = await pilot.report(proposal)
        async with case.service.database.read_snapshot() as reader:
            finished = await reader.scalar(
                select(run.c.finished_at).where(run.c.id == claim.run_id)
            )

        observed = report.pairs[0].candidate
        assert finished == stopped
        assert observed.outcome == "cancelled"
        assert observed.attempts == ("att_" + claim.attempt_id,)
        assert observed.events > 0
        assert observed.cost is not None
        assert observed.cost.as_of == observed.cost.observed_at == closed
        assert observed.cost.models[0].input_tokens == 10
        assert observed.cost.models[0].output_tokens == 1
        assert observed.cost == report.scores.candidate_cost
        assert later.scores.candidate_cost.models == observed.cost.models
        assert later.pairs == report.pairs
        assert later.report_digest == report.report_digest
        assert report.actions == ("reject",)
        assert settling[0].state == "stopping"
        assert settling[0].pairs[0].candidate.outcome == "cancelled"
        assert "settling" in settling[0].blockers
        assert "changed" not in settling[0].blockers
        assert not settling[0].eligible
        assert not settling[0].actions
