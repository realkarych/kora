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
    RULES,
    SUITE,
    api_capture,
    command,
    connected,
    open_pilot,
    replay,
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
async def test_grant_dispatch_and_stop(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path) as pilot:
        proposal = await pilot.propose()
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
        runner = case.service.evaluations
        assert runner is not None
        await runner.step()

        with pytest.raises(AgentExecutionRefused):
            await swapped.claim()
        with pytest.raises(AgentExecutionRefused):
            await other.claim()
        with pytest.raises(AgentExecutionRefused):
            await wrong_harness.claim()
        async with asyncio.timeout(20):
            claim = await pilot.worker.next_claim()
            with pytest.raises(AgentExecutionRefused):
                await swapped.execute(claim)
            with pytest.raises(AgentExecutionRefused):
                await other.execute(claim)
            with pytest.raises(AgentExecutionRefused):
                await wrong_harness.execute(claim)
            await pilot.worker.execute(claim)
            await runner.step()
            second = await pilot.worker.next_claim()
            await pilot.submit(pilot.author, command(proposal, "stop"))
            await runner.step()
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

            assert cli.code == listing.code == 0
            assert json.loads(cli.stdout) == direct.document == mcp
            assert json.loads(listing.stdout) == saved.document == repeated
            assert saved.response.report is not None
            assert saved.response.report.state == "confirmed"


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
