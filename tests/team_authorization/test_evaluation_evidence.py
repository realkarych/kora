import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import artifact_version, attempt, run_inputs
from kora.db.team_authentication import TeamDirectory
from kora.models.evaluations import (
    EvaluationReceipt,
    EvaluationReport,
    TopicSuite,
)
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.storage.content_files import content_path
from kora.protocols.storage_models import ContentRef
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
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
    open_pilot,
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
