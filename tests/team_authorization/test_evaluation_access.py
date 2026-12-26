import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.agent_execution import AgentExecutionRefused
from kora.api.console_routes import CSRF, SESSION
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client.transport import KoraClient
from kora.db.tables import eval_plan
from kora.db.team_authentication import TeamDirectory
from kora.models.evaluations import (
    Classification,
    EvaluationCommand,
    Evaluations,
)
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.cli.process import kora
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    FIRST,
    FIXED,
    RULES,
    SUITE,
    api_capture,
    command,
    connected,
    open_pilot,
    replay,
    stand_worker,
)
from tests.team_authorization.test_candidates import (
    GRAPH,
    PATH,
    STAGE,
    document,
)
from tests.team_authorization.test_git_release import operate, tools
from tests.team_authorization.test_team_browser import mutation
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_stand_worker_reopens_after_failed_setup(case: TeamCase) -> None:
    unknown = replace(case.credential, token=case.service.identifiers.new())
    invalid = replace(case, credential=unknown)
    supervisor = replay(case)

    with pytest.RaisesGroup(AgentExecutionRefused):
        async with stand_worker(invalid, supervisor):
            pytest.fail("An unregistered credential opened the worker")
    async with stand_worker(case, supervisor) as (worker, owner):
        claim = await worker.claim()

    assert claim is None
    assert owner.done()
    assert not owner.cancelled()
    assert worker.stop.is_set()
    assert not worker.execution.confirmed()
    assert case.service.scheduler is None


@pytest.mark.asyncio
async def test_grant_dispatch_and_stop(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with (
        open_pilot(case, directory, client, preparer, tmp_path) as pilot,
        pilot.scheduler_turns(run_triggers=True) as turns,
    ):
        proposal = await pilot.propose()
        await turns.wait_until_idle()
        await pilot.start(proposal)
        original = replay(case)
        key, _ = original.replies[0]
        changed = replace(
            original,
            replies=((key, Classification(topic="billing")),) + original.replies[1:],
        )
        swapped = replace(pilot.worker, supervisor=changed)
        other = replace(pilot.worker, supervisor=case.runner)
        wrong_harness = replace(
            pilot.worker, execution=replace(pilot.worker.execution, harness="pi")
        )

        async with asyncio.timeout(20):
            await turns.advance()
            with pytest.raises(AgentExecutionRefused):
                await swapped.claim()
            with pytest.raises(AgentExecutionRefused):
                await other.claim()
            with pytest.raises(AgentExecutionRefused):
                await wrong_harness.claim()
            claim = await pilot.worker.claim()
            assert claim is not None
            with pytest.raises(AgentExecutionRefused):
                await swapped.execute(claim)
            with pytest.raises(AgentExecutionRefused):
                await other.execute(claim)
            with pytest.raises(AgentExecutionRefused):
                await wrong_harness.execute(claim)
            await pilot.worker.execute(claim)
            await turns.advance()
            second = await pilot.worker.claim()
            assert second is not None
            await pilot.submit(pilot.author, command(proposal, "stop"))
            await turns.advance()
            await pilot.worker.execute(second)
        report = await pilot.finish(proposal)

        assert original.profile != changed.profile
        assert report.stop_reason == "cancelled"
        assert report.pairs[0].baseline.outcome == "fail"
        assert report.pairs[0].candidate.outcome == "cancelled"
        assert report.pairs[1].baseline.outcome == "unstarted"
        assert report.actions == ("reject",)
        assert await pilot.worker.claim() is None


@pytest.mark.asyncio
async def test_frozen_config_and_web_authority(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path) as pilot:
        proposal = await pilot.propose()
        report = await pilot.report(proposal)
        session = pilot.team.console.sessions.start_team(case.colleague)
        assert session is not None
        browser = pilot.browser
        browser.cookies.set(SESSION, session[0])
        browser.cookies.set(CSRF, session[1].csrf)
        path = "/console" + EVAL
        query = {"plan": proposal.plan_id}
        body = command(proposal, "confirm")

        untrusted = await browser.get(path, params=query)
        no_csrf = await browser.post(path, headers=SAME_ORIGIN, json=body)
        self_review = await browser.post(EVAL, headers=pilot.author, json=body)
        multiline = await browser.post(
            EVAL, headers=pilot.maker, json=body | {"reason": "Reviewed\ntwice"}
        )
        control = await browser.post(
            EVAL, headers=pilot.maker, json=body | {"reason": "Reviewed\ttwice"}
        )
        wrong = await browser.post(
            EVAL,
            headers=pilot.author,
            json={
                "action": "propose",
                "candidate_id": report.plan.candidate.candidate_id,
                "key": "wrong",
                "suite": SUITE.model_dump(mode="json"),
                "rules": RULES.model_dump() | {"seconds": 10},
                "expected_revision": 1,
            },
        )
        explicit = await browser.post(
            PATH + "/runs",
            json={
                "params": SUITE.cases[0].params.model_dump(),
                "graph_version": proposal.trial,
            },
            headers=pilot.author | {"idempotency-key": "trial"},
        )
        first = await browser.post(path, headers=mutation(browser), json=body)
        status = await browser.get(path, headers=SAME_ORIGIN, params=query)
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == case.colleague)
                .values(transcripts=False)
            )
        listing = await browser.get(path, headers=SAME_ORIGIN)
        revoked = await browser.get(path, params=query, headers=SAME_ORIGIN)
        repeated = await browser.post(EVAL, headers=pilot.maker, json=body)
        start = await browser.post(
            EVAL, headers=pilot.author, json=command(proposal, "start")
        )
        pilot.team.console.sessions.sessions.clear()
        expired = await browser.get(path, params=query, headers=SAME_ORIGIN)

        assert first.status_code == status.status_code == listing.status_code == 200
        assert multiline.status_code == control.status_code == 422
        assert (
            untrusted.status_code
            == no_csrf.status_code
            == self_review.status_code
            == 403
        )
        assert revoked.status_code == repeated.status_code == 403
        assert start.status_code == wrong.status_code == 409
        assert expired.status_code == 401
        assert status.headers["cache-control"] == "no-store"
        assert listing.json()["report"] is None
        assert explicit.status_code == 404
        assert all(
            "charged twice" not in response.text
            and "Duplicate charges" not in response.text
            for response in (revoked, repeated, expired, listing, self_review)
        )


@pytest.mark.asyncio
async def test_operator_controls_without_transcripts(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path) as pilot:
        scheduler = case.service.scheduler
        runner = case.service.evaluations
        assert scheduler is not None
        assert runner is not None
        scheduler.triggers = None
        waiting = await pilot.propose(FIXED, "waiting")
        await pilot.submit(pilot.maker, command(waiting, "confirm"))
        proposal = await pilot.propose()
        await pilot.submit(pilot.maker, command(proposal, "confirm"))
        browser = pilot.browser
        path = "/console" + EVAL
        start = command(proposal, "start")
        stop = command(proposal, "stop")

        def sign_in() -> None:
            session = pilot.team.console.sessions.start_team(proposal.actor_id)
            assert session is not None
            browser.cookies.set(SESSION, session[0])
            browser.cookies.set(CSRF, session[1].csrf)

        async def grant(*, operator: bool, viewer: bool = True) -> None:
            membership = directory.membership
            async with case.service.database.transaction() as writer:
                await writer.execute(
                    update(membership)
                    .where(
                        membership.c.owner_id == proposal.actor_id,
                        membership.c.namespace_id == case.service.namespace_id,
                    )
                    .values(
                        operator=operator,
                        viewer=viewer,
                        transcripts=False,
                        editor=False,
                    )
                )

        async def listing() -> Evaluations:
            response = await browser.get(path, headers=SAME_ORIGIN)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert all(
                field not in response.json()["items"][0]
                for field in (
                    "suite",
                    "rules",
                    "reason",
                    "history",
                    "pairs",
                    "reviewer_id",
                )
            )
            assert all(
                item.params.message not in response.text
                and item.rule not in response.text
                for item in SUITE.cases
            )
            data = Evaluations.model_validate_json(response.content)
            assert data.report is None
            assert not data.can_read
            assert not data.can_propose
            return data

        await grant(operator=True)
        sign_in()
        confirmed = await listing()
        reviewer = await browser.get(EVAL, headers=pilot.maker)
        detail = await browser.get(
            path, params={"plan": proposal.plan_id}, headers=SAME_ORIGIN
        )
        await grant(operator=False)
        revoked = await listing()
        denied = await browser.post(path, headers=mutation(browser), json=start)
        await grant(operator=True)
        wrong = await browser.post(
            path, headers=mutation(browser), json=start | {"plan_digest": "a" * 64}
        )
        accepted = await browser.post(path, headers=mutation(browser), json=start)

        assert confirmed.items[0].operator_action == "start"
        assert confirmed.items[0].plan_id == proposal.plan_id
        assert confirmed.items[0].plan_digest == proposal.plan_digest
        assert reviewer.json()["items"][0]["operator_action"] is None
        assert detail.status_code == denied.status_code == 403
        assert revoked.items[0].operator_action is None
        assert wrong.status_code == 409
        assert accepted.status_code == 200

        await runner.step()
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
        running = await listing()
        reviewer = await browser.get(EVAL, headers=pilot.maker)
        await grant(operator=False)
        revoked = await listing()
        denied = await browser.post(path, headers=mutation(browser), json=stop)
        await grant(operator=True)
        stopped = await browser.post(path, headers=mutation(browser), json=stop)
        stopping = await listing()
        report = await pilot.finish(proposal)
        await grant(operator=True, viewer=False)
        hidden = await browser.get(path, headers=SAME_ORIGIN)

        assert running.items[0].operator_action == "stop"
        assert running.items[1].operator_action is None
        assert reviewer.json()["items"][0]["operator_action"] is None
        assert revoked.items[0].operator_action is None
        assert denied.status_code == hidden.status_code == 403
        assert stopped.status_code == 200
        assert stopping.items[0].operator_action is None
        assert report.pairs[0].baseline.outcome == "fail"
        assert report.stop_reason == "cancelled"

        await grant(operator=True)
        idle = await listing()
        clock = case.service.clock
        assert isinstance(clock, AuthorityClock)
        clock.moment += timedelta(days=31)
        signed_out = await browser.get(path, headers=SAME_ORIGIN)
        sign_in()
        expired = await listing()
        refused = await browser.post(
            path, headers=mutation(browser), json=command(waiting, "start")
        )

        assert idle.items[1].plan_id == waiting.plan_id
        assert idle.items[1].operator_action == "start"
        assert signed_out.status_code == 401
        assert expired.items[1].operator_action is None
        assert refused.status_code == 409


@pytest.mark.asyncio
async def test_timeout_releases_pending_capacity(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path) as pilot:
        proposal = await pilot.propose()
        await pilot.start(proposal)
        runner = case.service.evaluations
        clock = case.service.clock
        assert runner is not None
        assert isinstance(clock, AuthorityClock)
        await runner.step()

        clock.moment += timedelta(seconds=RULES.seconds + 1)
        report = await pilot.finish(proposal)

        assert report.stop_reason == "timeout"
        assert report.pairs[0].baseline.outcome == "cancelled"
        assert report.pairs[0].candidate.outcome == "unstarted"
        assert not report.eligible
        assert await pilot.worker.claim() is None


@pytest.mark.asyncio
async def test_evaluation_parity(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path) as pilot:
        proposal = await pilot.propose()
        body = command(proposal, "confirm")
        async with connected(pilot, preparer, client) as (stand, authority):
            origin = str(stand.browser.base_url).rstrip("/")
            token = pilot.maker["authorization"].removeprefix("Bearer ")
            env = {
                "KORA_URL": origin,
                "KORA_NAMESPACE": "default",
                "KORA_TOKEN": token,
                "KORA_MCP_TOKEN": pilot.mcp,
                "KORA_CA_BUNDLE": str(authority),
            }

            async with (
                tools(env, "operating") as operating,
                KoraClient(origin, token, ca_bundle=authority) as python,
            ):
                direct = await python.evaluation_action(
                    "default", GRAPH, EvaluationCommand.model_validate(body)
                )
                cli = await kora(
                    ["eval", "action", GRAPH, "--json"],
                    env,
                    stdin=json.dumps(body).encode(),
                )
                mcp = await operate(operating, "evaluation_action", command=body)
                saved = await python.evaluations(
                    "default", GRAPH, plan=proposal.plan_id
                )
                listing = await kora(
                    [
                        "eval",
                        "reports",
                        GRAPH,
                        "--plan",
                        proposal.plan_id,
                        "--json",
                    ],
                    env,
                )
                repeated = await operate(
                    operating, "evaluations", plan=proposal.plan_id
                )
                metadata = await python.evaluations("default", GRAPH)
                summaries = await kora(["eval", "reports", GRAPH, "--json"], env)
                overview = await operate(operating, "evaluations")

            assert cli.code == listing.code == 0
            assert json.loads(cli.stdout) == direct.document == mcp
            assert json.loads(listing.stdout) == saved.document == repeated
            assert saved.response.report is not None
            assert saved.response.report.state == "confirmed"
            assert summaries.code == 0
            assert json.loads(summaries.stdout) == metadata.document == overview
            assert metadata.response.report is None
            assert metadata.response.items[0].operator_action is None


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["pi"])
async def test_recorded_profile_is_codex_only(case: TeamCase) -> None:
    service = case.service
    supervisor = replay(case)
    assert service.harness == "pi"

    with pytest.raises(AgentExecutionRefused):
        async with service.worker(
            case.credential,
            supervisor.installation,
            supervisor.registration,
            supervisor,
        ):
            pytest.fail("A recorded Codex worker was attached to a Pi installation")

    assert service.execution is None
    assert service.evaluations is None


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["pi"])
async def test_pi_candidate_stages_without_evaluation_routes(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path) as pilot:
        source = FIRST.replace('harness="codex"', 'harness="pi"')
        staged = await pilot.browser.post(
            STAGE,
            headers=pilot.author,
            json=document(tmp_path, source) | {"expected_revision": 1},
        )
        assert staged.status_code == 200
        command = {
            "action": "propose",
            "key": "pi-plan",
            "expected_revision": 1,
            "candidate_id": staged.json()["candidate_id"],
            "suite": SUITE.model_dump(mode="json"),
            "rules": RULES.model_dump(mode="json"),
        }

        listing = await pilot.browser.get(EVAL, headers=pilot.maker)
        proposal = await pilot.browser.post(EVAL, headers=pilot.author, json=command)
        current = await pilot.browser.get(STAGE, headers=pilot.maker)
        async with case.service.database.read_snapshot() as reader:
            saved = await reader.scalar(
                select(eval_plan.c.id).where(
                    eval_plan.c.graph_id == pilot.settings.graph_id
                )
            )

        assert listing.status_code == proposal.status_code == 404
        assert current.json()["candidates"] == [staged.json()]
        assert (
            current.json()["default_version"] == pilot.settings.expected_graph_version
        )
        assert current.json()["mode"] == "protected"
        assert saved is None
        assert case.service.evaluations is None
