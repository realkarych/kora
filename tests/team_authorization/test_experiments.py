import asyncio
import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from sqlalchemy import insert, select, update

from kora.api.agent_execution import AgentExecutionRefused
from kora.api.console_routes import CSRF, SESSION
from kora.api.evaluations import EvaluationRoutes
from kora.api.experiment_report import exact_classifier
from kora.api.experiment_runner import ExperimentRunner
from kora.api.experiment_stats import Counts, summarize
from kora.api.experiments import controls
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client.transport import KoraClient
from kora.db.experiments import SeriesRow, Store
from kora.db.tables import event, experiment_ticket, run
from kora.db.team_authentication import CandidateAccess, TeamDirectory
from kora.db.types import canonical_json
from kora.engine.cancellation import read_pending_state
from kora.engine.graph_accounts import GraphAccounts
from kora.ir.json import JsonObject
from kora.models.errors import ApiErrorCode
from kora.models.evaluations import (
    EvaluationReceipt,
    EvaluationReport,
    Target,
    fingerprint,
)
from kora.models.experiments import (
    MAX_ACTIONS,
    MAX_TICKETS,
    MAX_TOGGLES,
    BlindQueue,
    ExperimentCommand,
    ExperimentReceipt,
    ExperimentReport,
    ExperimentView,
    Series,
)
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.cli.process import kora
from tests.db.seed import START, Seeder
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import membership
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    SUITE,
    Pilot,
    api_capture,
    command,
    connected,
    open_pilot,
    replay,
)
from tests.team_authorization.test_candidates import BASE, GRAPH, PATH
from tests.team_authorization.test_evaluation_evidence import ONE, short_evaluation
from tests.team_authorization.test_git_release import operate, tools
from tests.team_authorization.test_team_browser import mutation, person
from tests.team_authorization.test_team_clients import pair
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]
URL = PATH + "/experiments"
BLIND = "/console" + URL
INPUT = SUITE.cases[0].params.model_dump()
SAME = SUITE.cases[1].params.model_dump()


async def designate(pilot: Pilot, directory: TeamDirectory) -> str:
    service = pilot.case.service
    owner = await person(service.database, directory, "annotator")
    grant = membership(
        service.namespace_id, viewer=True, approve=True, transcripts=True
    )
    async with service.database.transaction() as writer:
        await writer.execute(
            insert(directory.membership).values(
                owner_id=owner, **grant.model_dump(), **Seeder(writer).stamps()
            )
        )
    return owner


def approve(
    proposal: EvaluationReceipt, report: EvaluationReport, reviewer: str
) -> JsonObject:
    return {
        "action": "authorize",
        "key": "authorize",
        "plan_id": proposal.plan_id,
        "digest": proposal.plan_digest,
        "report_digest": report.report_digest,
        "role": "descriptive",
        "minutes": 30,
        "hypothesis": "B identifies more payment issues.",
        "reviewer_id": reviewer,
        "cohort": [INPUT, INPUT],
    }


def action(receipt: ExperimentReceipt, operation: str) -> JsonObject:
    return {
        "action": operation,
        "key": operation,
        "plan_id": receipt.plan_id,
        "digest": receipt.digest,
    }


def delivery(
    receipt: ExperimentReceipt, index: int, source: JsonObject = INPUT
) -> JsonObject:
    return {
        **action(receipt, "deliver"),
        "key": f"delivery-{index}",
        "source": source,
        "ticket": f"{index:032x}",
    }


async def post(
    pilot: Pilot,
    body: Mapping[str, object],
    *,
    operator: bool = False,
    status: int = 200,
) -> httpx.Response:
    response = await pilot.browser.post(
        URL, headers=pilot.author if operator else pilot.maker, json=body
    )
    assert response.status_code == status, response.text
    return response


async def status_of(pilot: Pilot) -> ExperimentView:
    response = await pilot.browser.get(URL, headers=pilot.maker)
    assert response.status_code == 200, response.text
    return ExperimentView.model_validate_json(response.content)


async def renew(pilot: Pilot) -> None:
    session = pilot.team.console.sessions.start_team(pilot.case.colleague)
    assert session
    pilot.browser.cookies.set(SESSION, session[0])
    pilot.browser.cookies.set(CSRF, session[1].csrf)
    cli, _ = await pair(pilot.browser)
    pilot.browser.cookies.clear()
    pilot.maker = {"authorization": "Bearer " + cli.token}


async def label(
    pilot: Pilot, owner: str, item: str, topic: str, revision: int = 0
) -> None:
    browser = pilot.browser
    session = pilot.team.console.sessions.start_team(owner)
    assert session
    browser.cookies.set(SESSION, session[0])
    browser.cookies.set(CSRF, session[1].csrf)

    denied = await browser.get(BLIND, headers=SAME_ORIGIN)
    queue = await browser.get(BLIND + "?queue=labels", headers=SAME_ORIGIN)
    assert queue.status_code == 200, queue.text
    data = BlindQueue.model_validate_json(queue.content)
    entry = next(value for value in data.items if value.item == item)
    response = await browser.post(
        BLIND,
        headers=mutation(browser),
        json={
            "action": "label",
            "key": item + str(revision),
            "item": item,
            "revision": revision,
            "label": {"topic": topic},
        },
    )
    browser.cookies.clear()

    assert denied.status_code == 403
    assert set(queue.json()) == {"instructions", "items"}
    assert all(
        set(card) == {"item", "revision", "source", "deadline"}
        for card in queue.json()["items"]
    )
    assert entry.revision == revision
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"action", "revision", "item", "at"}


class Draws:
    def __init__(self, *bits: int) -> None:
        self.bits = list(bits)

    def __call__(self, count: int) -> bytes:
        assert count == 1
        return bytes([self.bits.pop(0)])


async def paired(pilot: Pilot, proposal: EvaluationReceipt) -> EvaluationReport:
    await pilot.start(proposal)
    runner = pilot.case.service.evaluations
    assert runner
    async with asyncio.timeout(30):
        for _ in range(2):
            await runner.step()
            await pilot.worker.run_once()
    return await pilot.finish(proposal)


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
        assert final.report.baseline.incorrect == 1
        assert final.report.trial.unknown == 1
        assert final.report.difference_bounds == (0, 1)
        assert final.report.interval95 is None
        assert final.report.difference is None
        assert not final.report.recommend_b
        assert selected.experiment_decision == "descriptive_uncertainty"
        assert selected.selected == proposal.trial


def test_toggle_limit_preserves_stop_delivery_corrections_and_finalization() -> None:
    identity, proof = "1" * 26, "a" * 64
    a = Target(
        version="gv_" + identity,
        number=1,
        ir_digest=proof,
        contract_digest=proof,
        deployment_digest=proof,
        source_digest=proof,
        prompt_digest=proof,
    )
    b = a.model_copy(
        update={"number": 2, "version": "gv_" + "2" * 26, "prompt_digest": "b" * 64}
    )
    series = Series(
        plan_id="ev_" + identity,
        plan_digest=proof,
        report_digest=proof,
        qualification_digest=proof,
        maker_id=identity,
        reviewer_id="3" * 26,
        baseline=a,
        trial=b,
        selection_revision=1,
        account_revision=1,
        profile_digest=proof,
        role="required",
        hypothesis="B improves classification.",
        sources=(proof,) * MAX_TICKETS,
        opened_at=START,
        intake_until=START + timedelta(hours=1),
        cutoff=START + timedelta(hours=25),
        expires_at=START + timedelta(days=2),
    )
    initial = SeriesRow(
        identity,
        identity,
        1,
        b.prompt_digest,
        fingerprint(series),
        series.model_dump_json(),
        "open",
        0,
        1,
        None,
        None,
    )
    rights = CandidateAccess(
        "example", "user", True, True, True, True, series.expires_at
    )

    available = [
        controls(
            replace(initial, state="paused" if n % 2 else "open", sequence=1 + n),
            series,
            START,
            rights,
            maker=True,
            toggles=n,
        )
        for n in range(MAX_TOGGLES + 1)
    ]
    last = 1 + MAX_TOGGLES + MAX_TICKETS * 4 + 1
    stopped = replace(initial, state="stopped", sequence=last)
    finalize = controls(
        stopped, series, series.cutoff, rights, maker=True, toggles=MAX_TOGGLES
    )
    exhausted = controls(
        replace(stopped, sequence=MAX_ACTIONS),
        series,
        series.cutoff,
        rights,
        maker=True,
        toggles=MAX_TOGGLES,
    )

    assert last < MAX_ACTIONS
    for n, actions in enumerate(available[:-1]):
        assert "stop" in actions
        assert ("resume" if n % 2 else "pause") in actions
    assert available[-1] == ["stop", "deliver"]
    assert finalize == ["finalize"]
    assert exhausted == []


def test_fixed_horizon_math_and_integrity() -> None:
    def counts(y: int, n: int, unknown: int = 0, unverified: int = 0) -> Counts:
        return Counts(
            correct=y,
            incorrect=n - y - unknown - unverified,
            unknown=unknown,
            unverified=unverified,
            labeled=n - unknown,
        )

    def compare(a: Counts, b: Counts) -> ExperimentReport:
        left, right = (group.result("0" * 26, START) for group in (a, b))
        return summarize(
            left, right, left.assigned + right.assigned, START, "required", "a" * 64, []
        )

    example = compare(counts(14, 20), counts(16, 20))
    bounds = compare(counts(14, 20, 2), counts(16, 20, 1))
    missing = compare(counts(0, 0), counts(0, 5))
    extreme = compare(counts(0, 20), counts(20, 20))
    skew = compare(counts(0, 3), counts(17, 17))
    changed = compare(counts(0, 20, unverified=1), counts(20, 20))
    lost = compare(Counts(cancelled=1, failed=1), Counts(late=2))

    assert example.difference == pytest.approx(0.1)
    assert example.interval95 == pytest.approx((-0.1709037060274, 0.3527218878456))
    assert not example.release_allowed
    assert example.imbalance_p == 1
    assert bounds.baseline.rate_bounds == (0.7, 0.8)
    assert bounds.trial.rate_bounds == (0.8, 0.85)
    assert bounds.difference_bounds == pytest.approx((0, 0.15))
    assert bounds.interval95 is bounds.difference is None
    assert missing.baseline.rate_bounds is missing.difference_bounds is None
    assert missing.interval95 is None
    assert missing.imbalance_p == 0.0625
    assert extreme.interval95 == pytest.approx((0.7859963902752, 1.032185427907))
    assert extreme.recommend_b
    assert extreme.release_allowed
    assert skew.imbalance_p == pytest.approx(0.00257682800293)
    assert not skew.recommend_b
    assert changed.difference is changed.interval95 is changed.difference_bounds is None
    assert not changed.release_allowed
    assert lost.difference == 0
    assert not lost.recommend_b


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
        service.worker(
            case.credential, case.runner.installation, case.runner.worker, replay(case)
        ) as worker,
        connected(pilot, preparer, client, randomness=draw) as (restored, _),
    ):
        replayed = await post(restored, first, operator=True)
        async with asyncio.timeout(30):
            await worker.run_once()
            await label(restored, owner, saved.item, "delivery")
            other = await post(restored, delivery(opened, 2, SAME), operator=True)
            await worker.run_once()
        await label(restored, owner, other.json()["item"], "delivery")
        third = delivery(opened, 3, SAME)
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
async def test_critical_correction_and_revocation(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        scheduler = case.service.scheduler
        assert scheduler
        scheduler.triggers = None
        proposal, report = await short_evaluation(pilot)
        owner = await designate(pilot, directory)
        other: JsonObject = SUITE.cases[2].params.model_dump()
        body = approve(proposal, report, owner)
        body.update(cohort=[other, INPUT])
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )
        first = delivery(opened, 1, other)
        saved = await post(pilot, first, operator=True)
        await post(pilot, action(opened, "pause"))

        await label(pilot, owner, saved.json()["item"], "billing")
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
        await post(pilot, action(opened, "resume"), status=409)
        settled = await status_of(pilot)
        evaluations = case.service.evaluations
        assert evaluations
        await ExperimentRunner(EvaluationRoutes(evaluations)).step()
        before = await status_of(pilot)
        await label(pilot, owner, saved.json()["item"], "other", 1)
        state = await status_of(pilot)
        await post(pilot, delivery(opened, 2), operator=True, status=409)
        await post(pilot, first, operator=True)
        assert state.series
        clock = case.service.clock
        assert isinstance(clock, AuthorityClock)
        clock.moment = state.series.cutoff
        await renew(pilot)
        await post(pilot, action(opened, "finalize"))
        final = await status_of(pilot)
        gate = await pilot.report(proposal)
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == owner)
                .values(approve=False)
            )
        revoked = await pilot.browser.get(URL, headers=pilot.maker)
        await case.enable(report.plan.graph_id, False)
        after = await pilot.report(proposal)

        assert settled.state == before.state == state.state == "critical"
        assert final.report
        assert final.history
        assert all(entry.action != "resume" for entry in final.history)
        assert "critical" in final.report.blockers
        assert not final.report.release_allowed
        assert "release" not in gate.actions
        assert revoked.status_code == 409
        assert "release" not in after.actions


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


@pytest.mark.asyncio
async def test_required_complete_effect_still_needs_a_release_decision(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    draw = Draws(0, 1, 1, 0, 0, 1)
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, randomness=draw
    ) as pilot:
        proposal, report = await short_evaluation(pilot)
        owner = await designate(pilot, directory)
        body = approve(proposal, report, owner)
        body.update(role="required", cohort=[INPUT for _ in range(6)])
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )
        clock = case.service.clock
        assert isinstance(clock, AuthorityClock)

        for number in range(6):
            accepted = await post(pilot, delivery(opened, number), operator=True)
            async with asyncio.timeout(20):
                await pilot.worker.run_once()
            await label(pilot, owner, accepted.json()["item"], "billing")
        full = await status_of(pilot)
        assert full.series
        clock.moment = full.series.cutoff
        await renew(pilot)
        seal = action(opened, "finalize")
        saved = await post(pilot, seal)
        replayed = await post(pilot, seal)
        await post(pilot, seal | {"key": "different"}, status=409)
        closed = await status_of(pilot)
        decision = await pilot.report(proposal)
        selected = await pilot.submit(
            pilot.maker, command(proposal, "release", decision)
        )

        assert full.state == "full"
        assert full.report is None
        assert saved.json() == replayed.json()
        assert closed.report
        assert closed.report.baseline.assigned == closed.report.trial.assigned == 3
        assert closed.report.trial.correct == 3
        assert closed.report.baseline.incorrect == 3
        assert closed.report.recommend_b
        assert closed.report.interval95
        assert closed.report.interval95[0] > 0
        assert decision.state == "finished"
        assert (
            decision.experiment_decision
            == selected.experiment_decision
            == "recommended"
        )
        assert selected.selected == proposal.trial


@pytest.mark.asyncio
async def test_critical_survives_revocation_and_cancels_the_running_ticket(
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
        experiment = ExperimentRunner(EvaluationRoutes(runner))
        proposal, report = await short_evaluation(pilot)
        fresh = await pilot.propose(key="other")
        alternative = await paired(pilot, fresh)
        owner = await designate(pilot, directory)
        other: JsonObject = SUITE.cases[2].params.model_dump()
        body = approve(proposal, report, owner) | {"cohort": [other, INPUT]}
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )
        first = await post(pilot, delivery(opened, 1, other), operator=True)
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
            await post(pilot, delivery(opened, 2), operator=True)
            claim = await pilot.worker.next_claim()

        await label(pilot, owner, first.json()["item"], "billing")
        critical = await status_of(pilot)
        async with service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == owner)
                .values(
                    approve=False, updated_at=service.clock.now() + timedelta(seconds=1)
                )
            )
        pending = await pilot.report(fresh)
        await post(
            pilot, approve(fresh, alternative, owner) | {"key": "premature"}, status=409
        )
        await experiment.step()
        await pilot.worker.execute(claim)
        await experiment.step()
        gate = await pilot.report(proposal)
        async with service.database.read_snapshot() as reader:
            saved = await Store(reader, report.plan.graph_id).series()
            cancellation = await reader.scalar(
                select(event.c.payload).where(
                    event.c.run_id == claim.run_id,
                    event.c.kind == "run.cancellation_requested",
                )
            )

        assert critical.state == "critical"
        assert "experiment_active" in pending.blockers
        assert saved
        assert saved.state == "critical"
        assert cancellation
        assert cancellation["reason"] == "critical"
        assert "critical" in gate.blockers
        assert "release" not in gate.actions
        assert "reject" not in gate.actions

        ready = await pilot.report(fresh)
        selected = await pilot.submit(pilot.maker, command(fresh, "release", ready))
        after = await status_of(pilot)
        repeated = await pilot.submit(
            pilot.author,
            {
                "key": "same-prompt",
                "action": "propose",
                "candidate_id": report.plan.candidate.candidate_id,
                "expected_revision": selected.revision,
                "suite": pilot.suite.model_dump(mode="json"),
                "rules": pilot.rules.model_dump(mode="json"),
            },
        )
        retry = await paired(pilot, repeated)
        bypass = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(repeated, "release", retry)
        )

        assert ready.eligible
        assert selected.selected == fresh.trial
        assert after == ExperimentView()
        assert repeated.trial != proposal.trial
        assert retry.plan.trial.prompt_digest == report.plan.trial.prompt_digest
        assert retry.blockers == ("experiment_stale",)
        assert "release" not in retry.actions
        assert bypass.status_code == 409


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


async def pending_revision(pilot: Pilot, owner: str, run_id: str) -> str:
    ns, graph = pilot.settings.namespace_id, pilot.settings.graph_id
    async with pilot.case.service.database.read_snapshot() as reader:
        state = await read_pending_state(reader, ns, graph, run_id[4:])
        assert state
        assert state.status == "pending"
        assert not state.has_nodes
        target, updated = (
            await reader.execute(
                select(run.c.target_key, run.c.updated_at).where(run.c.id == run_id[4:])
            )
        ).one()
    fields = canonical_json(
        [
            "cancel",
            True,
            None,
            owner,
            ns,
            run_id[4:],
            graph,
            target,
            updated.isoformat(),
            state.model_dump(mode="json"),
            None,
        ]
    )
    return sha256(fields.encode() + b"nodeattemptwait").hexdigest()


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
