import asyncio
import json
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.console_routes import CSRF, SESSION
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.db.tables import artifact_version, usage_record
from kora.db.team_authentication import TeamDirectory
from kora.models.evaluations import EvaluationRules, Evaluations
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.storage.content_files import content_path
from kora.protocols.storage_models import ContentRef
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.cli.process import kora
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    FIXED,
    RULES,
    Pilot,
    api_capture,
    command,
    connected,
    open_pilot,
)
from tests.team_authorization.test_candidates import GRAPH, SOURCE
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_git_release import operate, tools
from tests.team_authorization.test_team_clients import pair
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


def environment(pilot: Pilot, ca: Path) -> dict[str, str]:
    return {
        "KORA_URL": str(pilot.browser.base_url).rstrip("/"),
        "KORA_NAMESPACE": "default",
        "KORA_TOKEN": pilot.maker["authorization"].removeprefix("Bearer "),
        "KORA_MCP_TOKEN": pilot.mcp,
        "KORA_CA_BUNDLE": str(ca),
    }


async def reports(env: dict[str, str], plan: str | None) -> tuple[Evaluations, str]:
    args = ["eval", "reports", GRAPH]
    if plan:
        args.extend(["--plan", plan])
    async with (
        tools(env, "operating") as operating,
        KoraClient(
            env["KORA_URL"], env["KORA_TOKEN"], ca_bundle=Path(env["KORA_CA_BUNDLE"])
        ) as python,
    ):
        direct = await python.evaluations("default", GRAPH, plan=plan)
        cli = await kora([*args, "--json"], env)
        plain = await kora(args, env)
        mcp = await operate(operating, "evaluations", plan=plan)

    assert cli.code == plain.code == 0
    assert json.loads(cli.stdout) == direct.document == mcp
    return direct.response, plain.stdout.decode()


@pytest.mark.asyncio
async def test_unreadable_attempt_preserves_only_the_verified_subtotal(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    rules = EvaluationRules.model_validate(RULES.model_dump() | {"repeats": 2})
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, rules
    ) as pilot:
        db = case.service.database
        proposal, original = await short_evaluation(pilot)
        good, bad = (row.candidate for row in original.pairs)
        async with db.transaction() as writer:
            await writer.execute(
                update(usage_record)
                .where(usage_record.c.attempt_id == bad.attempts[0][4:])
                .values(observed_at=case.service.clock.now() + timedelta(days=1))
            )

        mixed = await pilot.report(proposal)
        async with db.transaction() as writer:
            await writer.execute(
                update(usage_record)
                .where(usage_record.c.attempt_id == good.attempts[0][4:])
                .values(usd_estimate="0.25")
            )
        async with connected(pilot, preparer, client) as (stand, ca):
            env = environment(stand, ca)
            status, plain = await reports(env, proposal.plan_id)
            async with db.transaction() as writer:
                await writer.execute(
                    update(usage_record)
                    .where(usage_record.c.attempt_id == good.attempts[0][4:])
                    .values(known_token_fields=["invalid"])
                )
            unreadable, _ = await reports(env, proposal.plan_id)
        blocked = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(proposal, "release", original)
        )

        assert status.report
        report = status.report
        assert not report.eligible
        assert blocked.status_code == 409
        assert mixed.pairs[0].candidate == good
        assert good.cost
        assert mixed.scores.candidate_cost.models == good.cost.models
        assert mixed.scores.candidate_cost.missing_report_attempts == 1
        assert mixed.scores.candidate_cost.completeness == "unavailable"
        assert mixed.scores.candidate_cost.usd_estimate is None
        assert report.pairs[1].candidate.outcome == "unavailable"
        assert report.pairs[1].candidate.cost is None
        assert report.pairs[1].candidate.attempts == bad.attempts
        assert f"kora cost {bad.run_id} --namespace default" in plain
        assert report.scores.baseline_cost == original.scores.baseline_cost
        cost = report.scores.candidate_cost
        assert cost.missing_report_attempts == 1
        assert cost.completeness == "unavailable"
        assert cost.pricing_status == "partially_priced"
        assert cost.observed_at is cost.usd_estimate is None
        assert cost.known_usd_estimate == "0.25"
        priced = report.pairs[0].candidate
        assert priced.cost
        assert cost.models == priced.cost.models
        assert cost.models[0].input_tokens == 10
        assert unreadable.report
        assert unreadable.report.pairs[0].candidate.cost is None
        assert unreadable.report.pairs[0].candidate.attempts == ()
        missing = unreadable.report.scores.candidate_cost
        assert missing.missing_report_attempts == 2
        assert missing.completeness == "unavailable"
        assert missing.pricing_status == "unpriced"
        assert missing.known_usd_estimate is missing.usd_estimate is None
        assert not missing.models


@pytest.mark.asyncio
async def test_report_points_to_recording_and_evidence_checks(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
    storage_dir: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        proposal = await pilot.propose(SOURCE.replace("Return", "New prompt. Return"))
        await pilot.start(proposal)
        runner = case.service.evaluations
        assert runner
        for _ in range(2):
            async with asyncio.timeout(15):
                await runner.step()
                await pilot.worker.run_once()
        report = await pilot.finish(proposal)
        original = report.pairs[0].baseline
        async with case.service.database.read_snapshot() as reader:
            stored = await reader.scalar(
                select(artifact_version.c.storage_ref).where(
                    artifact_version.c.id == original.summary_id
                )
            )
        assert isinstance(stored, str)
        ref = ContentRef.model_validate_json(stored)
        path = (storage_dir / "store").joinpath(*content_path(ref.address))
        data = path.read_bytes()
        path.write_bytes(bytes([data[0] ^ 1]) + data[1:])

        async with connected(pilot, preparer, client) as (stand, ca):
            status, plain = await reports(environment(stand, ca), proposal.plan_id)

        assert status.report
        assert not status.report.eligible
        row = status.report.pairs[0]
        assert row.baseline.outcome == "unavailable"
        assert row.baseline.cost == original.cost
        assert status.report.scores.baseline_cost == report.scores.baseline_cost
        assert row.candidate.outcome == "failed"
        assert f"A  {original.run_id}  {original.attempts[0]}" in plain
        assert f"B  {row.candidate.run_id}  {row.candidate.attempts[0]}" in plain
        assert f"kora result {original.run_id}" in plain
        assert f"kora artifacts {original.run_id}" in plain
        assert f"kora events {row.candidate.run_id}" in plain
        assert "harness_error" in plain
        assert "recorded reply" in plain
        assert "summary and session integrity" in plain
        assert ONE.cases[0].params.message not in plain
        assert ONE.cases[0].rule not in plain


@pytest.mark.asyncio
async def test_replaced_account_hides_start_and_guides_operator_without_transcripts(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        proposal = await pilot.propose(FIXED)
        await pilot.submit(pilot.maker, command(proposal, "confirm"))
        start = command(proposal, "start")
        session = pilot.team.console.sessions.start_team(proposal.actor_id)
        assert session
        pilot.browser.cookies.set(SESSION, session[0])
        pilot.browser.cookies.set(CSRF, session[1].csrf)
        cli, mcp = await pair(pilot.browser)
        pilot.browser.cookies.clear()
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(
                    directory.membership.c.owner_id == proposal.actor_id,
                    directory.membership.c.namespace_id == case.service.namespace_id,
                )
                .values(transcripts=False, editor=False)
            )
        ready = await pilot.browser.get(EVAL, headers=pilot.author)
        assert ready.json()["items"][0]["operator_action"] == "start"

        await case.enable(pilot.settings.graph_id, False)
        disabled = await pilot.browser.get(EVAL, headers=pilot.author)
        await case.enable(pilot.settings.graph_id, True)
        async with connected(pilot, preparer, client) as (stand, ca):
            env = environment(stand, ca)
            env.update(KORA_TOKEN=cli.token, KORA_MCP_TOKEN=mcp.token)
            status, plain = await reports(env, None)
            detail = await kora(
                ["eval", "reports", GRAPH, "--plan", proposal.plan_id], env
            )
            refused = await kora(
                ["eval", "action", GRAPH], env, stdin=json.dumps(start).encode()
            )
            async with tools(env, "operating") as operating:
                error = await operate(operating, "evaluation_action", command=start)
        blocked = await pilot.browser.post(EVAL, headers=pilot.author, json=start)
        report = await pilot.report(proposal)

        assert disabled.json()["items"][0]["operator_action"] is None
        assert status.items[0].operator_action is None
        assert not status.can_read
        assert status.report is None
        assert detail.code == refused.code == 1
        assert b"API005" in detail.stderr
        assert blocked.status_code == 409
        failure = blocked.json()["error"]
        assert failure["code"] == "API002"
        assert failure["details"] == {}
        assert isinstance(error["error"], dict)
        assert error["error"]["message"] == failure["message"]
        assert failure["message"].encode() in refused.stderr
        for text in (plain, failure["message"]):
            assert "graph owner" in text
            assert "new plan" in text
            assert ONE.cases[0].params.message not in text
            assert ONE.cases[0].rule not in text
            assert "run_" not in text
            assert "att_" not in text
        assert report.blockers.count("stale") == 1
        assert not report.actions


@pytest.mark.asyncio
async def test_inflight_account_change_reports_stale_once(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        scheduler = case.service.scheduler
        runner = case.service.evaluations
        assert scheduler
        assert runner
        scheduler.triggers = None
        proposal = await pilot.propose(FIXED)
        await pilot.start(proposal)
        await runner.step()

        await case.enable(pilot.settings.graph_id, False)
        await case.enable(pilot.settings.graph_id, True)
        report = await pilot.finish(proposal)

        assert report.stop_reason == "stale"
        assert report.blockers.count("stale") == 1
        assert report.pairs[0].baseline.outcome == "cancelled"
        assert report.pairs[0].candidate.outcome == "unstarted"
        assert report.scores.candidate_cost.completeness == "complete"
        assert report.scores.candidate_cost.usd_estimate == "0"
        assert not report.actions
        assert await pilot.worker.claim() is None
