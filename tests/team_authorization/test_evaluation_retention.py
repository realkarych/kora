import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, select, update

from kora.api.console_routes import CSRF, SESSION
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import artifact_version, eval_plan, namespace, run
from kora.db.team_authentication import TeamDirectory
from kora.ir.cost import timestamp_wire
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.support.ci_progress import progress
from tests.team_authorization.evaluation_stand import (
    EVAL,
    FIXED,
    api_capture,
    open_pilot,
)
from tests.team_authorization.test_evaluation_evidence import ONE
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_output_expires_from_run_finish_independently_of_plan(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    service = case.service
    clock = service.clock
    assert isinstance(clock, AuthorityClock)
    async with service.database.transaction() as writer:
        policy = await writer.scalar(
            select(namespace.c.policy).where(namespace.c.id == service.namespace_id)
        )
        assert isinstance(policy, dict)
        await writer.execute(
            update(namespace)
            .where(namespace.c.id == service.namespace_id)
            .values(policy=policy | {"retention": {"artifact_payloads": "1d"}})
        )
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        runner = service.evaluations
        assert runner is not None
        scheduler = service.scheduler
        assert scheduler is not None
        trigger = scheduler.triggers
        assert trigger is not None
        idle = asyncio.Event()
        resume = asyncio.Event()

        async def controlled_tick() -> bool:
            idle.set()
            await resume.wait()
            resume.clear()
            if scheduler.triggers is not controlled_tick:
                return False
            fired = await trigger()
            assert fired
            return fired

        async def advance() -> None:
            progress.mark("evaluation-step")
            idle.clear()
            resume.set()
            await idle.wait()

        scheduler.triggers = controlled_tick
        try:
            proposal = await pilot.propose(FIXED)
            async with asyncio.timeout(15):
                progress.mark("await-progress")
                await idle.wait()
            clock.moment += timedelta(minutes=2)
            await pilot.start(proposal)
            for _ in range(2 * pilot.rules.repeats):
                async with asyncio.timeout(15):
                    await advance()
                    progress.mark("claim")
                    claim = await pilot.worker.claim()
                    assert claim is not None
                    progress.mark("execute")
                    await pilot.worker.execute(claim)
            async with asyncio.timeout(15):
                await advance()
                progress.mark("read-snapshot")
                async with service.database.read_snapshot() as reader:
                    state = await reader.scalar(
                        select(eval_plan.c.state).where(
                            eval_plan.c.id == proposal.plan_id[3:]
                        )
                    )
                report = await pilot.report(proposal)
            assert state == report.state == "finished"
        finally:
            scheduler.triggers = trigger
            resume.set()
        answer = report.pairs[0].candidate
        assert answer.run_id is not None
        assert answer.summary_id is not None
        assert answer.output is not None
        async with service.database.read_snapshot() as reader:
            finished_at = await reader.scalar(
                select(run.c.finished_at).where(run.c.id == answer.run_id[4:])
            )
        assert finished_at
        cutoff = finished_at + timedelta(days=1)
        assert cutoff == report.plan.expires_at + timedelta(minutes=2)
        clock.moment = report.plan.expires_at - timedelta(microseconds=1)
        session = pilot.team.console.sessions.start_team(proposal.actor_id)
        assert session is not None
        browser = pilot.browser
        browser.cookies.set(SESSION, session[0])
        browser.cookies.set(CSRF, session[1].csrf)
        base = "/console/api/v1/namespaces/default"
        path = f"{base}/runs/{answer.run_id}"
        artifact = f"{base}/artifacts/art_{answer.summary_id}"
        engine = service.database.reader_engine.sync_engine

        def finish_read(
            conn: object, cursor: object, statement: str, *args: object
        ) -> None:
            if "WHERE artifact_version.node_instance_id =" in statement:
                clock.moment = report.plan.expires_at

        event.listen(engine, "after_cursor_execute", finish_read)
        try:
            crossing = await browser.get(
                "/console" + EVAL,
                params={"plan": proposal.plan_id},
                headers=SAME_ORIGIN,
            )
        finally:
            event.remove(engine, "after_cursor_execute", finish_read)
        observed = clock.now()
        closed = await browser.get(
            "/console" + EVAL, params={"plan": proposal.plan_id}, headers=SAME_ORIGIN
        )
        clock.moment = cutoff - timedelta(microseconds=1)
        early = await browser.get(path + "/result", headers=SAME_ORIGIN)
        preview = await browser.get(artifact, headers=SAME_ORIGIN)
        cost = await browser.get(path + "/cost", headers=SAME_ORIGIN)
        clock.moment = cutoff
        late = await browser.get(path + "/result", headers=SAME_ORIGIN)
        detail = await browser.get(artifact, headers=SAME_ORIGIN)
        page = await browser.get(path + "/artifacts", headers=SAME_ORIGIN)
        retained = await browser.get(path + "/cost", headers=SAME_ORIGIN)
        async with service.database.read_snapshot() as reader:
            saved = (
                await reader.execute(
                    select(
                        artifact_version.c.inline, artifact_version.c.payload_state
                    ).where(artifact_version.c.id == answer.summary_id)
                )
            ).one()
        async with service.database.transaction() as writer:
            membership = directory.membership
            await writer.execute(
                update(membership)
                .where(
                    membership.c.owner_id == proposal.actor_id,
                    membership.c.namespace_id == service.namespace_id,
                )
                .values(transcripts=False)
            )
        denied = await browser.get(path + "/result", headers=SAME_ORIGIN)
        redacted = await browser.get(artifact, headers=SAME_ORIGIN)

        assert observed == report.plan.expires_at
        assert crossing.status_code == closed.status_code == 409
        assert early.status_code == preview.status_code == 200
        assert (
            early.json()["output"]
            == preview.json()["preview"]
            == answer.output.model_dump()
        )
        assert late.status_code == 404
        assert late.json()["error"]["code"] == "API001"
        assert detail.status_code == page.status_code == 200
        assert detail.json() == preview.json() | {
            "payload_state": "expired",
            "preview": None,
            "preview_source": None,
        }
        assert {
            item["output_name"]: item["payload_state"] for item in page.json()["items"]
        } == {
            "session": "present",
            "summary": "expired",
        }
        assert saved == (answer.output.model_dump(), "present")
        assert cost.status_code == retained.status_code == 200
        assert retained.json()["cost"] == cost.json()["cost"] | {
            "as_of": timestamp_wire(clock.now())
        }
        assert retained.json()["token_totals"] == cost.json()["token_totals"]
        assert denied.status_code == 403
        assert redacted.status_code == 200
        assert redacted.json()["preview_redacted"] is True
        assert redacted.json()["preview"] is None
