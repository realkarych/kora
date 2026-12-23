import asyncio
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import update

from kora.api.evaluations import EvaluationRoutes
from kora.api.experiment_runner import ExperimentRunner
from kora.api.experiments import controls
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.experiments import SeriesRow
from kora.db.team_authentication import CandidateAccess, TeamDirectory
from kora.ir.json import JsonObject
from kora.models.evaluations import Target, fingerprint
from kora.models.experiments import (
    MAX_ACTIONS,
    MAX_TICKETS,
    MAX_TOGGLES,
    ExperimentReceipt,
    Series,
)
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.db.seed import START
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    SUITE,
    api_capture,
    open_pilot,
)
from tests.team_authorization.experiment_stand import (
    INPUT,
    URL,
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


def test_toggle_limit_preserves_stop_delivery_corrections_and_finalization() -> None:
    identity, proof = "1" * 26, "a" * 64
    a = Target(
        version="gv_" + identity,
        number=1,
        ir_digest=proof,
        contract_digest=proof,
        deployment_digest=proof,
        source_digest=proof,
        prompt_digest=proof,
    )
    b = a.model_copy(
        update={"number": 2, "version": "gv_" + "2" * 26, "prompt_digest": "b" * 64}
    )
    series = Series(
        plan_id="ev_" + identity,
        plan_digest=proof,
        report_digest=proof,
        qualification_digest=proof,
        maker_id=identity,
        reviewer_id="3" * 26,
        baseline=a,
        trial=b,
        selection_revision=1,
        account_revision=1,
        profile_digest=proof,
        role="required",
        hypothesis="B improves classification.",
        sources=(proof,) * MAX_TICKETS,
        opened_at=START,
        intake_until=START + timedelta(hours=1),
        cutoff=START + timedelta(hours=25),
        expires_at=START + timedelta(days=2),
    )
    initial = SeriesRow(
        identity,
        identity,
        1,
        b.prompt_digest,
        fingerprint(series),
        series.model_dump_json(),
        "open",
        0,
        1,
        None,
        None,
    )
    rights = CandidateAccess(
        "example", "user", True, True, True, True, series.expires_at
    )

    available = [
        controls(
            replace(initial, state="paused" if n % 2 else "open", sequence=1 + n),
            series,
            START,
            rights,
            maker=True,
            toggles=n,
        )
        for n in range(MAX_TOGGLES + 1)
    ]
    last = 1 + MAX_TOGGLES + MAX_TICKETS * 4 + 1
    stopped = replace(initial, state="stopped", sequence=last)
    finalize = controls(
        stopped, series, series.cutoff, rights, maker=True, toggles=MAX_TOGGLES
    )
    exhausted = controls(
        replace(stopped, sequence=MAX_ACTIONS),
        series,
        series.cutoff,
        rights,
        maker=True,
        toggles=MAX_TOGGLES,
    )

    assert last < MAX_ACTIONS
    for n, actions in enumerate(available[:-1]):
        assert "stop" in actions
        assert ("resume" if n % 2 else "pause") in actions
    assert available[-1] == ["stop", "deliver"]
    assert finalize == ["finalize"]
    assert exhausted == []


@pytest.mark.asyncio
async def test_critical_correction_and_revocation(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        scheduler = case.service.scheduler
        assert scheduler
        scheduler.triggers = None
        proposal, report = await short_evaluation(pilot)
        owner = await designate(pilot, directory)
        other: JsonObject = SUITE.cases[2].params.model_dump()
        body = approve(proposal, report, owner)
        body.update(cohort=[other, INPUT])
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )
        first = delivery(opened, 1, other)
        saved = await post(pilot, first, operator=True)
        await post(pilot, action(opened, "pause"))

        await label(pilot, owner, saved.json()["item"], "billing")
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
        await post(pilot, action(opened, "resume"), status=409)
        settled = await status_of(pilot)
        evaluations = case.service.evaluations
        assert evaluations
        await ExperimentRunner(EvaluationRoutes(evaluations)).step()
        before = await status_of(pilot)
        await label(pilot, owner, saved.json()["item"], "other", 1)
        state = await status_of(pilot)
        await post(pilot, delivery(opened, 2), operator=True, status=409)
        await post(pilot, first, operator=True)
        assert state.series
        clock = case.service.clock
        assert isinstance(clock, AuthorityClock)
        clock.moment = state.series.cutoff
        await renew(pilot)
        await post(pilot, action(opened, "finalize"))
        final = await status_of(pilot)
        gate = await pilot.report(proposal)
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == owner)
                .values(approve=False)
            )
        revoked = await pilot.browser.get(URL, headers=pilot.maker)
        await case.enable(report.plan.graph_id, False)
        after = await pilot.report(proposal)

        assert settled.state == before.state == state.state == "critical"
        assert final.report
        assert final.history
        assert all(entry.action != "resume" for entry in final.history)
        assert "critical" in final.report.blockers
        assert not final.report.release_allowed
        assert "release" not in gate.actions
        assert revoked.status_code == 409
        assert "release" not in after.actions
