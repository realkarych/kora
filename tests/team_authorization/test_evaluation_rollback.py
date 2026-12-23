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
from tests.support.ci_progress import progress
from tests.team_authorization.evaluation_stand import (
    EVAL,
    FIXED,
    SUITE,
    api_capture,
    command,
    connected,
    open_pilot,
)
from tests.team_authorization.test_candidates import PATH
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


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
        scheduler = case.service.scheduler
        assert scheduler is not None
        trigger = scheduler.triggers
        assert trigger is not None
        attached = asyncio.Event()
        advanced = asyncio.Event()
        turn = asyncio.Lock()

        async def notify_progress() -> bool:
            attached.set()
            async with turn:
                fired = await trigger()
            if fired:
                advanced.set()
            return fired

        scheduler.triggers = notify_progress
        try:
            async with asyncio.timeout(60):
                progress.mark("await-progress")
                await attached.wait()
                await pilot.start(proposal)
                for _ in range(8):
                    progress.mark("await-progress")
                    await advanced.wait()
                    advanced.clear()
                    progress.mark("claim")
                    claim = await pilot.worker.next_claim()
                    async with turn:
                        progress.mark("execute")
                        await pilot.worker.execute(claim)
                progress.mark("await-progress")
                await advanced.wait()
                report = await pilot.report(proposal)
        finally:
            scheduler.triggers = trigger

        assert report.state == "finished"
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
