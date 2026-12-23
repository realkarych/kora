import asyncio
from pathlib import Path

import pytest
from sqlalchemy import update

from kora.api.experiment_stats import Counts, summarize
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.experiments import Store
from kora.db.tables import run_inputs
from kora.db.team_authentication import TeamDirectory
from kora.models.experiments import ExperimentReceipt, ExperimentReport
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.db.seed import START
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import api_capture, command, open_pilot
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
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


def test_fixed_horizon_math_and_integrity() -> None:
    def counts(y: int, n: int, unknown: int = 0, unverified: int = 0) -> Counts:
        return Counts(
            correct=y,
            incorrect=n - y - unknown - unverified,
            unknown=unknown,
            unverified=unverified,
            labeled=n - unknown,
        )

    def compare(a: Counts, b: Counts) -> ExperimentReport:
        left, right = (group.result("0" * 26, START) for group in (a, b))
        return summarize(
            left, right, left.assigned + right.assigned, START, "required", "a" * 64, []
        )

    example = compare(counts(14, 20), counts(16, 20))
    bounds = compare(counts(14, 20, 2), counts(16, 20, 1))
    missing = compare(counts(0, 0), counts(0, 5))
    extreme = compare(counts(0, 20), counts(20, 20))
    skew = compare(counts(0, 3), counts(17, 17))
    changed = compare(counts(0, 20, unverified=1), counts(20, 20))
    lost = compare(Counts(cancelled=1, failed=1), Counts(late=2))

    assert example.difference == pytest.approx(0.1)
    assert example.interval95 == pytest.approx((-0.1709037060274, 0.3527218878456))
    assert not example.release_allowed
    assert example.imbalance_p == 1
    assert bounds.baseline.rate_bounds == (0.7, 0.8)
    assert bounds.trial.rate_bounds == (0.8, 0.85)
    assert bounds.difference_bounds == pytest.approx((0, 0.15))
    assert bounds.interval95 is bounds.difference is None
    assert missing.baseline.rate_bounds is missing.difference_bounds is None
    assert missing.interval95 is None
    assert missing.imbalance_p == 0.0625
    assert extreme.interval95 == pytest.approx((0.7859963902752, 1.032185427907))
    assert extreme.recommend_b
    assert extreme.release_allowed
    assert skew.imbalance_p == pytest.approx(0.00257682800293)
    assert not skew.recommend_b
    assert changed.difference is changed.interval95 is changed.difference_bounds is None
    assert not changed.release_allowed
    assert lost.difference == 0
    assert not lost.recommend_b


@pytest.mark.asyncio
async def test_required_complete_effect_still_needs_a_release_decision(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    draw = Draws(0, 1, 1, 0, 0, 1)
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, randomness=draw
    ) as pilot:
        proposal, report = await short_evaluation(pilot)
        owner = await designate(pilot, directory)
        body = approve(proposal, report, owner)
        body.update(role="required", cohort=[INPUT for _ in range(6)])
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )
        clock = case.service.clock
        assert isinstance(clock, AuthorityClock)

        for number in range(6):
            accepted = await post(pilot, delivery(opened, number), operator=True)
            async with asyncio.timeout(20):
                await pilot.worker.run_once()
            await label(pilot, owner, accepted.json()["item"], "billing")
        full = await status_of(pilot)
        assert full.series
        clock.moment = full.series.cutoff
        await renew(pilot)
        seal = action(opened, "finalize")
        saved = await post(pilot, seal)
        replayed = await post(pilot, seal)
        await post(pilot, seal | {"key": "different"}, status=409)
        closed = await status_of(pilot)
        decision = await pilot.report(proposal)
        selected = await pilot.submit(
            pilot.maker, command(proposal, "release", decision)
        )

        assert full.state == "full"
        assert full.report is None
        assert saved.json() == replayed.json()
        assert closed.report
        assert closed.report.baseline.assigned == closed.report.trial.assigned == 3
        assert closed.report.trial.correct == 3
        assert closed.report.baseline.incorrect == 3
        assert closed.report.recommend_b
        assert closed.report.interval95
        assert closed.report.interval95[0] > 0
        assert decision.state == "finished"
        assert (
            decision.experiment_decision
            == selected.experiment_decision
            == "recommended"
        )
        assert selected.selected == proposal.trial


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
