import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import Connection, event, select
from sqlalchemy.util import await_

from kora.api.agent_execution import AgentExecutionRefused
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import experiment_ticket, run
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.models.experiments import ExperimentReceipt
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.support.ci_progress import progress
from tests.team_authorization.evaluation_stand import (
    api_capture,
    connected,
    open_pilot,
    replay,
    stand_worker,
)
from tests.team_authorization.experiment_stand import (
    SAME,
    URL,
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


@pytest.mark.asyncio
async def test_aa_fence_recovery_stop_race_and_required_gate(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    service = case.service
    clock = service.clock
    assert isinstance(clock, AuthorityClock)
    draw = Draws(0, 1, 0)
    async with (
        AsyncExitStack() as cleanup,
        asyncio.TaskGroup() as tasks,
        open_pilot(
            case, directory, client, preparer, tmp_path, ONE, randomness=draw
        ) as pilot,
    ):
        proposal, report = await short_evaluation(pilot)
        owner = await designate(pilot, directory)
        body = approve(proposal, report, owner)
        body.update(role="required", cohort=[SAME, SAME, SAME, SAME])
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )
        first = delivery(opened, 1, SAME)
        saved = ExperimentReceipt.model_validate_json(
            (await post(pilot, first, operator=True)).content
        )
        assert saved.run_id
        assert saved.item
        assert saved.arm == "A"
        async with service.database.read_snapshot() as reader:
            for identity in (
                saved.run_id,
                report.pairs[0].baseline.run_id,
                report.pairs[0].candidate.run_id,
            ):
                assert identity
                for team in (True, False):
                    assert not await GraphAccounts().permits_claim(
                        reader,
                        service.namespace_id,
                        report.plan.graph_id,
                        identity[4:],
                        team=team,
                        lock=False,
                    )
        wrong = replace(pilot.worker, supervisor=case.runner)
        with pytest.raises(AgentExecutionRefused):
            await wrong.claim()
        engine = service.database.reader_engine.sync_engine
        reading = asyncio.Event()

        def wait_for_exit(
            connection: Connection, cursor: object, statement: str, *args: object
        ) -> None:
            if asyncio.current_task() is tick and "FROM experiment_ticket" in statement:
                reading.set()
                await_(pilot.worker.stop.wait())

        async def trigger() -> bool:
            scheduler = service.scheduler
            assert scheduler is not None
            assert scheduler.triggers is not None
            return await scheduler.triggers()

        tick = tasks.create_task(trigger())
        event.listen(engine, "after_cursor_execute", wait_for_exit)
        cleanup.callback(event.remove, engine, "after_cursor_execute", wait_for_exit)
        async with asyncio.timeout(10):
            progress.mark("worker-stop")
            await reading.wait()

    assert not tick.result()
    async with case.open() as (fallback, _):
        refused = await fallback.claim()

        assert refused is None
        assert case.runner.turns == 0
    async with (
        stand_worker(case, replay(case)) as (worker, new_owner),
        connected(
            replace(pilot, worker=worker, worker_owner=new_owner),
            preparer,
            client,
            randomness=draw,
        ) as (restored, _),
    ):
        restored.browser.headers["Connection"] = "close"

        replayed = await post(restored, first, operator=True)
        async with asyncio.timeout(30):
            progress.mark("worker-turn")
            await worker.run_once()
            await label(restored, owner, saved.item, "delivery")
            other = await post(restored, delivery(opened, 2, SAME), operator=True)
            progress.mark("worker-turn")
            await worker.run_once()
        await label(restored, owner, other.json()["item"], "delivery")
        third = delivery(opened, 3, SAME)
        stopped_at = clock.now()
        stopped, accepted = await asyncio.gather(
            post(restored, action(opened, "stop")),
            restored.browser.post(URL, headers=pilot.author, json=third),
        )
        duplicate = await post(restored, first, operator=True)
        await post(restored, delivery(opened, 4, SAME), operator=True, status=409)
        refused_resume = await post(restored, action(opened, "resume"), status=409)
        if accepted.status_code == 200:
            async with asyncio.timeout(20):
                progress.mark("worker-turn")
                await worker.run_once()
        state = await status_of(restored)
        assert state.series
        clock.moment = state.series.cutoff
        await renew(restored)
        await post(restored, action(opened, "finalize"))
        final = await status_of(restored)
        gate = await restored.report(proposal)
        async with service.database.read_snapshot() as reader:
            assignments = (
                await reader.scalars(select(experiment_ticket.c.run_id))
            ).all()
            runs = (await reader.scalars(select(run.c.id))).all()

        for response in (replayed, other, refused_resume):
            assert response.headers.get("connection") == "close"
        assert replayed.json() == duplicate.json() == saved.model_dump(mode="json")
        assert stopped.status_code == 200
        assert final.history
        stop = next(item for item in final.history if item.action == "stop")
        assert stop.model_dump(mode="json") == stopped.json()
        assert stop.model_dump(exclude_none=True) == {
            "action": "stop",
            "plan_id": opened.plan_id,
            "digest": opened.digest,
            "actor_id": opened.actor_id,
            "at": stopped_at,
        }
        assert accepted.status_code in (200, 409)
        assert len(runs) == len(assignments) + 2
        assert len(assignments) == 2 + int(accepted.status_code == 200)
        assert len(draw.bits) == int(accepted.status_code == 409)
        assert other.json()["arm"] == "B"
        assert final.report
        assert not final.report.release_allowed
        assert final.report.baseline.correct == final.report.trial.correct == 1
        assert "release" not in gate.actions
        assert not gate.eligible
