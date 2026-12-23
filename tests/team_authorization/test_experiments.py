import asyncio
import json
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.console_routes import CSRF, SESSION
from kora.api.evaluations import EvaluationRoutes
from kora.api.experiment_report import exact_classifier
from kora.api.experiment_runner import ExperimentRunner
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client.transport import KoraClient
from kora.db.tables import experiment_ticket, run
from kora.db.team_authentication import TeamDirectory
from kora.ir.json import JsonObject
from kora.models.evaluations import fingerprint
from kora.models.experiments import ExperimentCommand, ExperimentReceipt, ExperimentView
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.cli.process import kora
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    api_capture,
    command,
    connected,
    open_pilot,
)
from tests.team_authorization.experiment_stand import (
    INPUT,
    SAME,
    Draws,
    action,
    approve,
    delivery,
    designate,
    label,
    paired,
    post,
    renew,
    status_of,
)
from tests.team_authorization.test_candidates import BASE, GRAPH
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_git_release import operate, tools
from tests.team_authorization.test_team_clients import pair
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


@pytest.mark.asyncio
async def test_ab_repeated_text_replay_blinding_and_release(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    draw = Draws(0, 1)
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, randomness=draw
    ) as pilot:
        proposal, report = await short_evaluation(pilot)
        alternate = await pilot.propose(key="alternate")
        alternative = await paired(pilot, alternate)
        assert alternative.eligible
        owner = await designate(pilot, directory)
        body = approve(proposal, report, owner)
        clock = case.service.clock
        assert isinstance(clock, AuthorityClock)

        await post(pilot, body, operator=True, status=409)
        await post(
            pilot, body | {"cohort": [INPUT, {"message": "unrecorded"}]}, status=409
        )
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )
        blocked = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(proposal, "release", report)
        )
        await post(pilot, action(opened, "finalize"), status=409)
        one, two = delivery(opened, 1), delivery(opened, 2)
        first, duplicate = await asyncio.gather(
            post(pilot, one, operator=True), post(pilot, one, operator=True)
        )
        await post(pilot, one | {"key": "different"}, operator=True, status=409)
        await post(pilot, one | {"source": SAME}, operator=True, status=409)
        await post(pilot, one | {"ticket": two["ticket"]}, operator=True, status=409)
        await post(pilot, two, operator=True, status=409)
        await post(pilot, action(opened, "pause"), operator=True)
        await post(pilot, two, operator=True, status=409)
        await post(pilot, action(opened, "resume"))
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
        await label(pilot, owner, first.json()["item"], "delivery")
        await label(pilot, owner, first.json()["item"], "billing", 1)
        second = await post(pilot, two, operator=True)
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
        hidden = await pilot.browser.get(
            BASE + "/runs/" + first.json()["run_id"] + "/result", headers=pilot.maker
        )
        view = await status_of(pilot)
        assert view.series
        clock.moment = view.series.cutoff
        await renew(pilot)
        blocked_other = await pilot.report(alternate)
        blocked_original = await pilot.report(proposal)
        await post(
            pilot,
            approve(alternate, alternative, owner) | {"key": "second-series"},
            status=409,
        )
        await post(pilot, action(opened, "finalize"))
        final = await status_of(pilot)
        decision = await pilot.report(proposal)
        release = command(proposal, "release", decision)
        refused = await pilot.browser.post(EVAL, headers=pilot.maker, json=release)
        async with case.service.database.transaction() as writer:
            ticket = experiment_ticket.c
            check = ticket.id == first.json()["item"]
            original = await writer.scalar(select(ticket.evidence).where(check))
            await writer.execute(
                update(experiment_ticket).where(check).values(evidence="0" * 64)
            )
        damaged = await pilot.report(proposal)
        refused_damage = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=release | {"acknowledge_uncertainty": True}
        )
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(experiment_ticket).where(check).values(evidence=original)
            )
        selected = await pilot.submit(
            pilot.maker, release | {"acknowledge_uncertainty": True}
        )
        after = await status_of(pilot)

        assert after == ExperimentView()
        assert exact_classifier(report.plan)
        assert not exact_classifier(
            report.plan.model_copy(update={"checker_digest": "0" * 64})
        )
        assert "release" not in blocked_other.actions
        assert "reject" not in blocked_original.actions
        assert "release" not in damaged.actions
        assert "experiment_stale" in damaged.blockers
        assert blocked_original.actions == ()
        assert damaged.actions == ("reject",)
        assert decision.actions == ("reject", "release")
        assert decision.eligible
        for withheld in (blocked_original, damaged):
            assert not withheld.eligible
            assert "experiment_decision" not in withheld.model_fields_set
            assert "stop_reason" in withheld.model_fields_set
            assert withheld.stop_reason is None
            assert withheld.pairs == decision.pairs == report.pairs
            assert withheld.scores == decision.scores
            assert withheld.history == decision.history == report.history
        assert (
            blocked.status_code
            == refused.status_code
            == refused_damage.status_code
            == 409
        )
        assert hidden.status_code == 404
        assert first.json() == duplicate.json()
        assert first.json()["arm"] == "A"
        assert second.json()["arm"] == "B"
        assert not draw.bits
        assert view.report is None
        assert final.report
        assert final.history
        delivered = [entry for entry in final.history if entry.action == "deliver"]
        assert [entry.model_dump(mode="json") for entry in delivered] == [
            first.json(),
            second.json(),
        ]
        assert [entry.version for entry in delivered] == [
            proposal.baseline,
            proposal.trial,
        ]
        assert [entry.source_digest for entry in delivered] == list(view.series.sources)
        assert [entry.ticket_digest for entry in delivered] == [
            sha256(f"{index:032x}".encode()).hexdigest() for index in (1, 2)
        ]
        votes = [entry for entry in final.history if entry.action == "label"]
        assert [entry.revision for entry in votes] == [1, 2]
        assert [entry.label.topic for entry in votes if entry.label] == [
            "delivery",
            "billing",
        ]
        assert all(
            entry.item == delivered[0].item
            and entry.actor_id == owner
            and entry.source_digest == delivered[0].source_digest
            and entry.run_id
            is entry.arm
            is entry.version
            is entry.ticket_digest
            is None
            for entry in votes
        )
        proof = fingerprint(final.report)
        assert final.history[-1].report_digest == proof
        combined = sha256((report.report_digest + opened.digest + proof).encode())
        assert decision.report_digest == selected.report_digest == combined.hexdigest()
        assert final.report.baseline.incorrect == 1
        assert final.report.trial.unknown == 1
        assert final.report.difference_bounds == (0, 1)
        assert final.report.interval95 is None
        assert final.report.difference is None
        assert not final.report.recommend_b
        assert selected.experiment_decision == "descriptive_uncertainty"
        assert selected.selected == proposal.trial


@pytest.mark.asyncio
async def test_experiment_parity_timeout_and_revoked_intake(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        proposal, report = await short_evaluation(pilot)
        owner = await designate(pilot, directory)
        body = approve(proposal, report, owner)
        clock = case.service.clock
        assert isinstance(clock, AuthorityClock)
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
                direct = await python.experiment_action(
                    "default", GRAPH, ExperimentCommand.model_validate(body)
                )
                cli = await kora(
                    ["experiment", "action", GRAPH, "--json"],
                    env,
                    stdin=json.dumps(body).encode(),
                )
                mcp = await operate(operating, "experiment_action", command=body)
                saved = await python.experiments("default", GRAPH)
                listing = await kora(["experiment", "show", GRAPH, "--json"], env)
                repeated = await operate(operating, "experiments")

            assert cli.code == listing.code == 0
            assert direct.document == json.loads(cli.stdout) == mcp
            assert saved.document == json.loads(listing.stdout) == repeated
            opened = ExperimentReceipt.model_validate(direct.document)
            first = delivery(opened, 1)
            accepted = await post(stand, first, operator=True)
            session = stand.team.console.sessions.start_team(owner)
            assert session
            stand.browser.cookies.set(SESSION, session[0])
            stand.browser.cookies.set(CSRF, session[1].csrf)
            reader_token, tool_token = await pair(stand.browser)
            stand.browser.cookies.clear()
            env.update(KORA_TOKEN=reader_token.token, KORA_MCP_TOKEN=tool_token.token)
            vote: JsonObject = {
                "action": "label",
                "item": accepted.json()["item"],
                "key": "blind",
                "revision": 0,
                "label": {"topic": "billing"},
            }
            async with (
                tools(env, "operating") as operating,
                KoraClient(origin, reader_token.token, ca_bundle=authority) as python,
            ):
                inbox = await python.experiments("default", GRAPH, labels=True)
                blind = await kora(
                    ["experiment", "show", GRAPH, "--labels", "--json"], env
                )
                cards = await operate(operating, "experiments", labels=True)
                answer = await python.experiment_action(
                    "default", GRAPH, ExperimentCommand.model_validate(vote)
                )
                voted = await kora(
                    ["experiment", "action", GRAPH, "--json"],
                    env,
                    stdin=json.dumps(vote).encode(),
                )
                corrected = await operate(operating, "experiment_action", command=vote)
            assert blind.code == voted.code == 0
            assert inbox.document == json.loads(blind.stdout) == cards
            assert answer.document == json.loads(voted.stdout) == corrected
            assert set(answer.document) == {"action", "item", "revision", "at"}
            clock.moment += timedelta(minutes=11)
            runner = case.service.evaluations
            assert runner

            experiment = ExperimentRunner(EvaluationRoutes(runner))
            await experiment.step()
            await experiment.step()
            duplicate = await post(stand, first, operator=True)
            await case.enable(report.plan.graph_id, False)
            await post(stand, first, operator=True, status=409)
            await post(stand, delivery(opened, 2), operator=True, status=409)
            async with case.service.database.read_snapshot() as reader:
                statuses = (
                    await reader.scalars(
                        select(run.c.status).join(
                            experiment_ticket, experiment_ticket.c.run_id == run.c.id
                        )
                    )
                ).all()

            assert accepted.json() == duplicate.json()
            assert statuses == ["cancelled"]
