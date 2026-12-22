import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import run
from kora.db.team_authentication import TeamDirectory
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    FIXED,
    SUITE,
    api_capture,
    command,
    connected,
    open_pilot,
)
from tests.team_authorization.test_candidates import (
    BASE,
    PATH,
)
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_recorded_release_journey(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path) as pilot:
        proposal = await pilot.propose()
        await pilot.start(proposal)
        runner = pilot.case.service.evaluations
        assert runner is not None

        async with asyncio.timeout(60):
            for index in range(8):
                await runner.step()
                claim = await pilot.worker.next_claim()
                if index == 6:
                    path = BASE + "/runs/run_" + claim.run_id
                    preview = await pilot.browser.get(
                        path + "/cancel-preview", headers=pilot.author
                    )
                    cancelled = await pilot.browser.post(
                        path + "/cancel",
                        headers=pilot.author,
                        json={"revision": preview.json()["revision"]},
                    )
                    assert cancelled.status_code == 200, cancelled.text
                await pilot.worker.execute(claim)
        report = await pilot.finish(proposal)

        assert report.scores.complete == 3, report.model_dump_json()
        assert report.scores.baseline_paired == report.scores.candidate_paired == 2
        assert report.scores.baseline == 3
        assert report.scores.candidate == 2
        assert report.scores.regressions == 1
        assert report.pairs[1].change == "regressed"
        assert report.pairs[3].candidate.outcome == "cancelled"
        assert report.actions == ("reject",)

        refused = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(proposal, "release", report)
        )
        rejection = await pilot.submit(pilot.maker, command(proposal, "reject", report))
        assert refused.status_code == 409
        assert rejection.selected == rejection.baseline


@pytest.mark.asyncio
async def test_corrected_release_and_rollback(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with (
        open_pilot(case, directory, client, preparer, tmp_path) as local,
        connected(local, preparer, client) as (pilot, _),
    ):
        older = await pilot.propose()
        await pilot.submit(pilot.maker, command(older, "confirm"))
        proposal = await pilot.propose(FIXED, "corrected")
        await pilot.start(proposal)

        async with asyncio.timeout(60):
            for _ in range(8):
                await pilot.worker.run_once()
            report = await pilot.report(proposal)
            while report.state == "running":
                report = await pilot.report(proposal)

        assert report.eligible, report.model_dump_json()
        assert report.scores.candidate == 4
        assert report.scores.baseline == 3
        assert report.scores.fixed == 1
        assert report.scores.candidate_cost.completeness != "complete"

        release = command(proposal, "release", report)
        promoted, duplicate = await asyncio.gather(
            pilot.submit(pilot.maker, release), pilot.submit(pilot.maker, release)
        )
        conflict = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=release | {"reason": "Changed"}
        )
        resumed = await pilot.browser.get(EVAL, headers=pilot.maker)
        accepted = await pilot.browser.post(
            PATH + "/runs",
            headers=pilot.author | {"idempotency-key": "pinned"},
            json={
                "params": SUITE.cases[0].params.model_dump(),
                "graph_version": proposal.trial,
            },
        )
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == case.colleague)
                .values(transcripts=False)
            )
        incorrect = await pilot.browser.post(
            EVAL,
            headers=pilot.maker,
            json=command(promoted, "rollback") | {"previous_version": proposal.trial},
        )
        restored = await pilot.submit(pilot.maker, command(promoted, "rollback"))
        replayed = await pilot.submit(pilot.maker, command(promoted, "rollback"))
        async with case.service.database.read_snapshot() as reader:
            selected = await reader.scalar(
                select(run.c.graph_version_id).where(
                    run.c.id == accepted.json()["run_id"][4:]
                )
            )
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == case.colleague)
                .values(transcripts=True)
            )
        stale = await pilot.browser.post(
            EVAL, headers=pilot.author, json=command(older, "start")
        )
        history = await pilot.report(proposal)

        assert resumed.json()["selected"] == proposal.trial
        assert accepted.status_code == 201
        assert selected == proposal.trial[3:]
        assert incorrect.status_code == 409
        assert restored == replayed
        assert promoted == duplicate
        assert promoted.selected == proposal.trial
        assert promoted.revision == 2
        assert restored.selected == proposal.baseline
        assert restored.revision == 3
        assert stale.status_code == conflict.status_code == 409
        assert history.state == "rolled_back"
        assert [entry.action for entry in history.history] == [
            "propose",
            "confirm",
            "start",
            "release",
            "rollback",
        ]
