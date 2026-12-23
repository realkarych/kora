import asyncio
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import eval_observation, usage_record
from kora.db.team_authentication import TeamDirectory
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    FIXED,
    api_capture,
    command,
    connected,
    open_pilot,
    stand_worker,
)
from tests.team_authorization.test_evaluation_evidence import ONE
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_client_cancellation_during_final_observation(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with (
        open_pilot(case, directory, client, preparer, tmp_path, ONE) as local,
        connected(local, preparer, client) as (pilot, _),
    ):
        scheduler = case.service.scheduler
        runner = case.service.evaluations
        assert scheduler is not None
        assert runner is not None
        tick = scheduler.triggers
        assert tick is not None
        scheduler.triggers = None
        proposal = await local.propose(FIXED)
        await local.start(proposal)
        async with asyncio.timeout(30):
            for _ in range(2):
                await runner.step()
                await pilot.worker.run_once()
        caller = asyncio.current_task()
        assert caller is not None
        settled = asyncio.Future[bool]()

        async def seal() -> bool:
            scheduler.triggers = None
            settled.set_result(await tick())
            return settled.result()

        async def client_operation() -> None:
            async with asyncio.timeout(0):
                try:
                    await asyncio.Event().wait()
                finally:
                    assert caller.cancelling()
                    assert not pilot.worker.stop.is_set()
                    scheduler.triggers = seal
                    during = await pilot.report(proposal)
                    assert await settled
                    assert "stale" not in during.blockers

        async with asyncio.timeout(30):
            with pytest.raises(TimeoutError):
                await client_operation()
            report = await pilot.report(proposal)

        assert report.state == "finished"
        assert report.scores.complete == report.scores.candidate == 1
        assert report.stop_reason is None
        assert report.eligible
        assert "release" in report.actions
        assert pilot.worker.execution.confirmed()

        release = command(proposal, "release", report)
        owner = pilot.worker_owner
        owner.cancel()
        assert not pilot.worker.execution.confirmed()
        with pytest.raises(asyncio.CancelledError):
            await owner
        stopped = await pilot.report(proposal)
        refused = await pilot.browser.post(EVAL, headers=pilot.maker, json=release)

        assert pilot.worker.stop.is_set()
        assert case.service.execution is case.service.scheduler is None
        assert not stopped.eligible
        assert "stale" in stopped.blockers
        assert "release" not in stopped.actions
        assert refused.status_code == 409

        async with (
            stand_worker(case, pilot.worker.supervisor) as (worker, new_owner),
            connected(
                replace(local, worker=worker, worker_owner=new_owner), preparer, client
            ) as (fresh, _),
        ):
            recovered = await fresh.report(proposal)
            promoted = await fresh.submit(fresh.maker, release)

        assert recovered.eligible
        assert recovered.report_digest == report.report_digest
        assert promoted.selected == proposal.trial
        assert not pilot.worker.execution.confirmed()


@pytest.mark.asyncio
async def test_only_unsealed_active_tail_is_provisional(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        runner = case.service.evaluations
        scheduler = case.service.scheduler
        assert runner is not None
        assert scheduler is not None
        scheduler.triggers = None
        proposal = await pilot.propose(FIXED)
        await pilot.start(proposal)
        database = case.service.database
        async with asyncio.timeout(30):
            await runner.step()
            await pilot.worker.run_once()
            await runner.step()
            claim = await pilot.worker.next_claim()
            await pilot.worker.execute(claim)
        slot = eval_observation.c
        first = (slot.plan_id == proposal.plan_id[3:]) & (slot.slot == 0)
        last = slot.run_id == claim.run_id

        pending = await pilot.report(proposal)
        operator = await pilot.browser.get(
            EVAL, headers=pilot.author, params={"plan": proposal.plan_id}
        )
        early = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(proposal, "release", pending)
        )

        assert pending.state == "running"
        assert pending.pairs[0].candidate.outcome == "pass"
        assert pending.actions == ()
        assert operator.status_code == 200
        assert operator.json()["report"]["actions"] == ["stop"]
        assert "settling" in pending.blockers
        assert "changed" not in pending.blockers
        assert not pending.eligible
        assert early.status_code == 409

        async with database.transaction() as writer:
            original = await writer.scalar(select(slot.evidence).where(first))
            await writer.execute(
                update(eval_observation).where(first).values(evidence=None)
            )
        unsealed = await pilot.report(proposal)
        async with database.transaction() as writer:
            await writer.execute(
                update(eval_observation).where(first).values(evidence=original)
            )
        finished = await pilot.finish(proposal)
        release = command(proposal, "release", finished)
        async with database.read_snapshot() as reader:
            sealed = await reader.scalar(select(slot.evidence).where(last))

        assert sealed is not None
        assert unsealed.pairs[0].baseline.outcome == "changed"
        assert finished.eligible
        assert finished.pairs == pending.pairs

        for evidence in (None, "a" * 64):
            async with database.transaction() as writer:
                await writer.execute(
                    update(eval_observation).where(last).values(evidence=evidence)
                )
            damaged = await pilot.report(proposal)
            refused = await pilot.browser.post(EVAL, headers=pilot.maker, json=release)

            assert damaged.pairs[0].candidate.outcome == "changed"
            assert not damaged.eligible
            assert refused.status_code == 409

        async with database.transaction() as writer:
            await writer.execute(
                update(eval_observation).where(last).values(evidence=sealed)
            )
            await writer.execute(
                update(usage_record)
                .where(usage_record.c.attempt_id == claim.attempt_id)
                .values(observed_at=case.service.clock.now() + timedelta(days=1))
            )
        future = await pilot.report(proposal)

        assert not future.eligible
        assert future.pairs[0].candidate.outcome == "unavailable"
        assert future.actions == ("reject",)
        assert future.pairs[0].candidate.cost is None
        cost = future.scores.candidate_cost
        assert cost.missing_report_attempts == 1
        assert cost.completeness == "unavailable"
        assert cost.pricing_status == "unpriced"
        assert cost.usd_estimate is cost.known_usd_estimate is None
        assert cost.observed_at is None
        assert not cost.models
