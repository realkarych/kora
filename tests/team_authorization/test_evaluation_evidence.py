import asyncio
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import (
    artifact_version,
    attempt,
    eval_observation,
    run,
    run_inputs,
    usage_record,
)
from kora.db.team_authentication import TeamDirectory
from kora.models.evaluations import (
    EvaluationReceipt,
    EvaluationReport,
    TopicSuite,
)
from kora.models.worker_claims import WorkerClaim
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.storage.content_files import content_path
from kora.protocols.storage_models import ContentRef
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    FIRST,
    FIXED,
    RULES,
    SUITE,
    Pilot,
    api_capture,
    command,
    connected,
    open_pilot,
    stand_worker,
)
from tests.team_authorization.test_candidates import (
    SOURCE,
)
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


async def short_evaluation(pilot: Pilot) -> tuple[EvaluationReceipt, EvaluationReport]:
    proposal = await pilot.propose(FIXED)
    await pilot.start(proposal)
    runner = pilot.case.service.evaluations
    assert runner is not None
    async with asyncio.timeout(30):
        for _ in range(2 * pilot.rules.repeats):
            await runner.step()
            await pilot.worker.run_once()
    report = await pilot.finish(proposal)
    assert report.eligible
    return proposal, report


ONE = TopicSuite(name="single", cases=SUITE.cases[:1])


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


@pytest.mark.asyncio
async def test_concurrent_opposite_decisions(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        receipt, report = await short_evaluation(pilot)

        results = await asyncio.gather(
            *(
                pilot.browser.post(
                    EVAL, headers=pilot.maker, json=command(receipt, action, report)
                )
                for action in ("reject", "release")
            )
        )
        saved = await pilot.report(receipt)

        assert sorted(item.status_code for item in results) == [200, 409]
        assert len(saved.history) == 4
        assert saved.history[-1].action == next(
            item.json()["action"] for item in results if item.status_code == 200
        )
        assert saved.state in ("rejected", "released")


@pytest.mark.asyncio
async def test_revalidate_original_proof(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
    storage_dir: Path,
) -> None:
    rules = RULES.model_copy(update={"repeats": 2})
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, rules
    ) as pilot:
        receipt, report = await short_evaluation(pilot)
        observation = report.pairs[1].candidate
        assert observation.run_id is not None
        run_id = observation.run_id[4:]
        attempt_id = observation.attempts[0][4:]
        database = case.service.database
        release = command(receipt, "release", report)
        async with database.read_snapshot() as reader:
            original = await reader.scalar(
                select(run_inputs.c.params).where(run_inputs.c.run_id == run_id)
            )
            stored = await reader.scalar(
                select(artifact_version.c.storage_ref).where(
                    artifact_version.c.id == observation.summary_id
                )
            )
        assert isinstance(stored, str)
        ref = ContentRef.model_validate_json(stored)
        path = (storage_dir / "store").joinpath(*content_path(ref.address))

        async with database.transaction() as writer:
            await writer.execute(
                update(run_inputs)
                .where(run_inputs.c.run_id == run_id)
                .values(params=b"{}")
            )
        missing_input = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=release
        )
        async with database.transaction() as writer:
            await writer.execute(
                update(run_inputs)
                .where(run_inputs.c.run_id == run_id)
                .values(params=original)
            )
            await writer.execute(
                update(attempt).where(attempt.c.id == attempt_id).values(number=2)
            )
        mismatch = await pilot.browser.post(EVAL, headers=pilot.maker, json=release)
        async with database.transaction() as writer:
            await writer.execute(
                update(attempt).where(attempt.c.id == attempt_id).values(number=1)
            )
        restored = await pilot.report(receipt)
        path.unlink()
        damaged = await pilot.report(receipt)
        missing_output = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=release
        )
        await case.enable(pilot.settings.graph_id, False)
        await case.enable(pilot.settings.graph_id, True)
        stale = await pilot.report(receipt)

        assert restored.eligible
        assert restored.report_digest == report.report_digest
        assert damaged.pairs[1].candidate.outcome in ("missing", "unavailable")
        assert not damaged.eligible
        assert (
            missing_input.status_code
            == mismatch.status_code
            == missing_output.status_code
            == 409
        )
        assert damaged.actions == ("reject",)
        assert "stale" in stale.blockers
        assert not stale.actions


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
