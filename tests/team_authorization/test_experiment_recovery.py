import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.agent_execution import AgentExecutionRefused
from kora.api.console_routes import CSRF, SESSION
from kora.api.evaluations import EvaluationRoutes
from kora.api.experiment_runner import ExperimentRunner
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.experiments import Store
from kora.db.tables import event, experiment_ticket, run
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.models.errors import ApiErrorCode
from kora.models.experiments import ExperimentReceipt, ExperimentView
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    api_capture,
    connected,
    open_pilot,
    replay,
    stand_worker,
)
from tests.team_authorization.experiment_stand import (
    INPUT,
    SAME,
    URL,
    Draws,
    action,
    approve,
    delivery,
    designate,
    label,
    paired,
    pending_revision,
    post,
    renew,
    status_of,
)
from tests.team_authorization.test_candidates import BASE, PATH
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_team_browser import mutation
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
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, randomness=draw
    ) as pilot:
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
        replayed = await post(restored, first, operator=True)
        async with asyncio.timeout(30):
            await worker.run_once()
            await label(restored, owner, saved.item, "delivery")
            other = await post(restored, delivery(opened, 2, SAME), operator=True)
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
        await post(restored, action(opened, "resume"), status=409)
        if accepted.status_code == 200:
            async with asyncio.timeout(20):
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


@pytest.mark.asyncio
async def test_account_revision_retires_only_the_settled_obsolete_series(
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
        proposal, report = await short_evaluation(pilot)
        owner = await designate(pilot, directory)
        body = approve(proposal, report, owner) | {"role": "required"}
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )
        first = delivery(opened, 1)
        await post(pilot, first, operator=True)
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
        await ExperimentRunner(EvaluationRoutes(runner)).step()
        graph = report.plan.graph_id
        async with service.database.read_snapshot() as reader:
            store = Store(reader, graph)
            history = await store.history(proposal.plan_id[3:])
            tickets = await store.tickets(proposal.plan_id[3:])

        await case.enable(graph, True)
        await post(pilot, first, operator=True, status=409)
        fresh = await pilot.propose(key="fresh")
        ready = await paired(pilot, fresh)
        assert ready.eligible, ready.blockers
        approved = approve(fresh, ready, owner) | {"key": "new-series"}
        new = ExperimentReceipt.model_validate_json(
            (await post(pilot, approved)).content
        )
        await post(
            pilot, delivery(new, 1) | {"key": "new-delivery"}, operator=True, status=409
        )
        view = await status_of(pilot)
        async with service.database.read_snapshot() as reader:
            store = Store(reader, graph)
            old = await store.series(identity=proposal.plan_id[3:])
            preserved = await store.history(proposal.plan_id[3:])
            assignments = await store.tickets(proposal.plan_id[3:])

        assert view.plan_id == fresh.plan_id
        assert view.state == "open"
        assert view.assigned == 0
        assert view.series
        assert view.series.baseline == report.plan.baseline
        assert old
        assert old.state == "stale"
        assert old.report is None
        assert preserved == history
        assert assignments == tickets

        clock = service.clock
        assert isinstance(clock, AuthorityClock)
        clock.moment = view.series.expires_at
        await renew(pilot)

        expired = await status_of(pilot)
        await post(pilot, action(new, "finalize"), status=409)
        await post(pilot, approved, status=409)

        assert expired == ExperimentView()


@pytest.mark.asyncio
async def test_operator_cannot_cancel_an_assigned_baseline_ticket(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    service = case.service
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, randomness=Draws(0)
    ) as pilot:
        proposal, report = await short_evaluation(pilot)
        assert service.scheduler
        service.scheduler.stop()
        reviewer = await designate(pilot, directory)
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, approve(proposal, report, reviewer))).content
        )
        ordinary = await pilot.browser.post(
            PATH + "/runs",
            headers=pilot.author | {"idempotency-key": "ordinary"},
            json={"params": INPUT, "graph_version": proposal.baseline},
        )
        assert ordinary.status_code == 201, ordinary.text
        standard = ordinary.json()["run_id"]
        operator = report.plan.submitted_by
        revision = await pending_revision(pilot, operator, standard)
        normal = BASE + "/runs/" + standard
        allowed = await pilot.browser.get(
            normal + "/cancel-preview", headers=pilot.author
        )
        assert allowed.status_code == 200
        assert allowed.json()["revision"] == revision
        cancelled = await pilot.browser.post(
            normal + "/cancel", headers=pilot.author, json={"revision": revision}
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        request = delivery(opened, 1)
        assigned = await post(pilot, request, operator=True)
        receipt = ExperimentReceipt.model_validate_json(assigned.content)
        assert receipt.arm == "A"
        assert receipt.actor_id == operator
        assert receipt.run_id
        target = BASE + "/runs/" + receipt.run_id
        current = await pending_revision(pilot, operator, receipt.run_id)

        preview = await pilot.browser.get(
            target + "/cancel-preview", headers=pilot.author
        )
        stale = await pilot.browser.post(
            target + "/cancel", headers=pilot.author, json={"revision": revision}
        )
        apply = await pilot.browser.post(
            target + "/cancel", headers=pilot.author, json={"revision": current}
        )
        session = pilot.team.console.sessions.start_team(operator)
        assert session
        pilot.browser.cookies.set(SESSION, session[0])
        pilot.browser.cookies.set(CSRF, session[1].csrf)
        console_preview = await pilot.browser.get(
            "/console" + target + "/cancel-preview", headers=SAME_ORIGIN
        )
        console_apply = await pilot.browser.post(
            "/console" + target + "/cancel",
            headers=mutation(pilot.browser),
            json={"revision": current},
        )
        pilot.browser.cookies.clear()
        async with service.database.read_snapshot() as reader:
            effects = await reader.scalar(
                select(event.c.id).where(
                    event.c.run_id == receipt.run_id[4:],
                    event.c.kind == "run.cancellation_requested",
                )
            )

        for response in (preview, stale, apply, console_preview, console_apply):
            assert response.status_code == 404, response.text
            assert set(response.json()) == {"error"}
            assert response.json()["error"]["code"] == ApiErrorCode.NOT_FOUND
        assert effects is None
        assert await pending_revision(pilot, operator, receipt.run_id) == current
        assert (await post(pilot, request, operator=True)).json() == assigned.json()

        runner = service.evaluations
        assert runner
        await case.enable(report.plan.graph_id, False)

        await ExperimentRunner(EvaluationRoutes(runner)).step()
        async with service.database.read_snapshot() as reader:
            reason = await reader.scalar(
                select(event.c.payload).where(
                    event.c.run_id == receipt.run_id[4:],
                    event.c.kind == "run.cancellation_requested",
                )
            )

        assert reason
        assert reason["reason"] == "stale"
