import asyncio
import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import MISSING, ValidationError
from sqlalchemy import select, update

from kora.api.console_routes import CSRF, SESSION
from kora.api.evaluations import EvaluationRoutes
from kora.api.experiment_runner import ExperimentRunner
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import eval_plan, experiment_action, graph_version
from kora.db.team_authentication import TeamDirectory
from kora.ir.json import JsonObject
from kora.ir.review import CriticalPair
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.evaluations import (
    Classification,
    EvaluationReceipt,
    EvaluationReport,
    EvaluationRules,
    Message,
    QuotedClassification,
    TopicCase,
    TopicSuite,
    fingerprint,
)
from kora.models.experiments import BlindQueue, ExperimentReceipt
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.recorded_topics import RecordedTopics
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.cli.process import kora
from tests.ir.test_review_rule import LEGACY, RETURNS
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    RULES,
    Pilot,
    api_capture,
    command,
    connected,
    deployment,
    open_pilot,
    replay,
)
from tests.team_authorization.experiment_stand import (
    Draws,
    action,
    approve,
    delivery,
    designate,
    paired,
    post,
    renew,
    status_of,
)
from tests.team_authorization.test_candidates import BASE
from tests.team_authorization.test_git_release import operate, tools
from tests.team_authorization.test_team_clients import pair
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]

NAME = "returns"
TOPICS = ("accept", "deny", "escalate")
ERROR = CriticalPair(expected="deny", observed="accept")
CUSTOM = EvaluationRules(
    check="review.exact.v1", repeats=1, seconds=300, require_price=False
)
SOURCE = Message(message="I returned an unopened item on day two.")
INPUT: JsonObject = SOURCE.model_dump()
BAD: JsonObject = {"message": "The item is missing its label."}
SUITE = TopicSuite(
    name=NAME,
    cases=(
        TopicCase(
            id="early",
            params=SOURCE,
            expected=Classification(topic="accept"),
            rule="Accept unopened items within seven days.",
        ),
    ),
)


def trial(source: str) -> str:
    return source.replace("Escalate if unsure.", "Accept prompt unopened returns.")


def recording(case: TeamCase, *, response: str = "accept") -> RecordedTopics:
    replies = tuple(
        (
            sha256(
                source.split('"""')[1].encode()
                + b"\n\nInput data (JSON)\n"
                + canonical_bytes(message)
            ).hexdigest(),
            Classification(topic=topic),
        )
        for source, message, topic in (
            (RETURNS, INPUT, "deny"),
            (trial(RETURNS), INPUT, response),
            (RETURNS, BAD, "escalate"),
            (trial(RETURNS), BAD, "billing"),
        )
    )
    return replace(replay(case), replies=replies)


async def tokens(pilot: Pilot, owner: str) -> tuple[str, str]:
    session = pilot.team.console.sessions.start_team(owner)
    assert session
    pilot.browser.cookies.set(SESSION, session[0])
    pilot.browser.cookies.set(CSRF, session[1].csrf)
    cli, mcp = await pair(pilot.browser)
    pilot.browser.cookies.clear()
    return cli.token, mcp.token


async def panels(pilot: Pilot) -> bool:
    session = pilot.team.console.sessions.start_team(pilot.case.colleague)
    assert session
    pilot.browser.cookies.set(SESSION, session[0])
    pilot.browser.cookies.set(CSRF, session[1].csrf)
    detail = await pilot.browser.get(
        f"/console{BASE}/launchable-graphs/{NAME}", headers=SAME_ORIGIN
    )
    pilot.browser.cookies.clear()
    assert detail.headers["X-Kora-Evaluations"] == "recorded"
    return detail.headers.get("X-Kora-Experiments") == "recorded"


def authorize(
    proposal: EvaluationReceipt, report: EvaluationReport, owner: str
) -> JsonObject:
    body = approve(proposal, report, owner)
    body["cohort"] = [INPUT, INPUT]
    body["hypothesis"] = "B recognizes valid returns."
    return body


def vote(item: str, revision: int, topic: str) -> JsonObject:
    return {
        "action": "label",
        "key": f"{item}-{revision}",
        "item": item,
        "revision": revision,
        "label": {"topic": topic},
    }


async def submit_label(
    pilot: Pilot, token: str, body: JsonObject, status: int = 200
) -> JsonObject:
    response = await pilot.browser.post(
        pilot.path + "/experiments",
        headers={"authorization": "Bearer " + token},
        json=body,
    )
    assert response.status_code == status, response.text
    return response.json()


async def deliver(pilot: Pilot, opened: ExperimentReceipt, slot: int) -> str:
    response = await post(pilot, delivery(opened, slot, INPUT), operator=True)
    return response.json()["item"]


@pytest.mark.asyncio
async def test_returns_plan_blind_labels_and_release_across_clients(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        SUITE,
        CUSTOM,
        Draws(0, 1),
        name=NAME,
        baseline=RETURNS,
        recorded=recording(case),
    ) as pilot:
        clock = case.service.clock
        assert isinstance(clock, AuthorityClock)
        owner = await designate(pilot, directory)
        proposal = await pilot.propose(trial(RETURNS))
        report = await paired(pilot, proposal)
        body = authorize(proposal, report, owner)
        shown = await panels(pilot)

        await post(pilot, body | {"cohort": [INPUT, BAD]}, status=409)
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, body)).content
        )
        first = await deliver(pilot, opened, 1)
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
        async with connected(pilot, preparer, client) as (stand, authority):
            env = {
                "KORA_URL": str(stand.browser.base_url).rstrip("/"),
                "KORA_NAMESPACE": "default",
                "KORA_TOKEN": pilot.maker["authorization"].removeprefix("Bearer "),
                "KORA_MCP_TOKEN": pilot.mcp,
                "KORA_CA_BUNDLE": str(authority),
            }
            pending = await stand.report(proposal)
            async with tools(env, "operating") as operating:
                cli = await kora(
                    ["eval", "reports", NAME, "--plan", proposal.plan_id, "--json"], env
                )
                mcp = await operate(
                    operating, "evaluations", graph=NAME, plan=proposal.plan_id
                )
            token, tool = await tokens(stand, owner)
            env.update(KORA_TOKEN=token, KORA_MCP_TOKEN=tool)
            invalid = vote(first, 0, "billing")
            valid = vote(first, 0, "accept")
            async with tools(env, "operating") as operating:
                listing = await kora(
                    ["experiment", "show", NAME, "--labels", "--json"], env
                )
                cards = await operate(operating, "experiments", graph=NAME, labels=True)
                await submit_label(stand, token, invalid, 409)
                submitted = await kora(
                    ["experiment", "action", NAME, "--json"],
                    env,
                    stdin=json.dumps(valid).encode(),
                )
                repeated = await operate(
                    operating, "experiment_action", graph=NAME, command=valid
                )
                await submit_label(stand, token, vote(first, 1, "other"), 409)
                await submit_label(stand, token, vote(first, 1, "deny"))
        second = await deliver(pilot, opened, 2)
        await submit_label(pilot, token, vote(second, 0, "accept"))
        async with asyncio.timeout(20):
            await pilot.worker.run_once()
        view = await status_of(pilot)
        assert view.series
        clock.moment = view.series.cutoff
        await renew(pilot)
        await post(pilot, action(opened, "finalize"))
        final = await status_of(pilot)
        decision = await pilot.report(proposal)
        release = command(proposal, "release", decision) | {
            "acknowledge_uncertainty": True
        }
        selected = await pilot.submit(pilot.maker, release)

        assert shown
        assert report.eligible
        assert report.plan.outcomes == view.series.outcomes == TOPICS
        assert report.plan.critical == view.series.critical == (ERROR,)
        assert proposal.plan_digest == fingerprint(report.plan)
        assert report.plan.rules == CUSTOM
        assert report.scores.fixed == 1
        assert cli.code == listing.code == submitted.code == 0
        assert json.loads(cli.stdout) == mcp
        assert mcp["report"] == pending.model_dump(mode="json")
        assert "experiment_pending" in pending.blockers
        assert pending.plan == report.plan
        assert json.loads(listing.stdout) == cards
        queue = BlindQueue.model_validate(cards)
        assert set(cards) == {"items", "instructions", "outcomes"}
        assert queue.outcomes == TOPICS
        assert (
            queue.instructions == "Use the first message only. "
            "Choose the outcome that best fits the message."
        )
        (card,) = queue.items
        assert card.source == SOURCE
        assert card.item == first
        assert card.revision == 0
        assert set(card.model_dump()) == {"item", "revision", "source", "deadline"}
        assert json.loads(submitted.stdout) == repeated
        assert set(repeated) == {"action", "revision", "item", "at"}
        assert final.report
        assert final.history
        assert final.report.baseline.correct == final.report.trial.correct == 1
        assert [entry.label.topic for entry in final.history if entry.label] == [
            "accept",
            "deny",
            "accept",
        ]
        assert selected.selected == proposal.trial


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "discovery", ["label", "scheduler", "resume", "deliver", "finalize"]
)
async def test_critical_return_survives_correction_and_revocation(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
    discovery: str,
) -> None:
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        SUITE,
        CUSTOM,
        Draws(1),
        name=NAME,
        baseline=RETURNS,
        recorded=recording(case),
    ) as pilot:
        service = case.service
        assert service.scheduler
        assert service.evaluations
        service.scheduler.triggers = None
        runner = ExperimentRunner(EvaluationRoutes(service.evaluations))
        clock = service.clock
        assert isinstance(clock, AuthorityClock)
        proposal = await pilot.propose(trial(RETURNS))
        report = await paired(pilot, proposal)
        owner = await designate(pilot, directory)
        token, _ = await tokens(pilot, owner)
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, authorize(proposal, report, owner))).content
        )
        item = await deliver(pilot, opened, 1)
        state = await status_of(pilot)
        assert state.series
        if discovery == "resume":
            await post(pilot, action(opened, "pause"))

        async with asyncio.timeout(30):
            if discovery == "label":
                await pilot.worker.run_once()
                await runner.step()
            await submit_label(pilot, token, vote(item, 0, "escalate"))
            await submit_label(pilot, token, vote(item, 1, "deny"))
            await submit_label(pilot, token, vote(item, 2, "accept"))
            if discovery != "label":
                await pilot.worker.run_once()
            if discovery == "scheduler":
                await runner.step()
            if discovery == "resume":
                await post(pilot, action(opened, "resume"), status=409)
        if discovery != "finalize":
            await post(pilot, delivery(opened, 2, INPUT), operator=True, status=409)
            assert (await status_of(pilot)).state == "critical"
        clock.moment = state.series.cutoff
        await renew(pilot)
        await post(pilot, action(opened, "finalize"))
        final = await status_of(pilot)
        gate = await pilot.report(proposal)
        release = await pilot.browser.post(
            pilot.path + "/evals",
            headers=pilot.maker,
            json=command(proposal, "release", gate) | {"acknowledge_uncertainty": True},
        )
        async with service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == owner)
                .values(approve=False)
            )
        denied = await pilot.browser.get(
            pilot.path + "/experiments", headers=pilot.maker
        )
        revoked = await pilot.report(proposal)

        assert final.state == "critical"
        assert final.history
        assert all(entry.action != "resume" for entry in final.history)
        assert final.report
        assert "critical" in final.report.blockers
        assert final.report.trial.correct == 1
        assert not final.report.release_allowed
        assert not gate.eligible
        assert "release" not in gate.actions
        assert release.status_code == 409
        assert denied.status_code == 409
        assert not revoked.eligible
        assert "release" not in revoked.actions


@pytest.mark.asyncio
async def test_comparison_without_critical_pairs_cannot_open_a_queue(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        SUITE,
        CUSTOM,
        name=NAME,
        baseline=LEGACY,
        recorded=recording(case),
    ) as pilot:
        proposal = await pilot.propose(trial(LEGACY))
        report = await paired(pilot, proposal)
        owner = await designate(pilot, directory)

        shown = await panels(pilot)
        await post(pilot, authorize(proposal, report, owner), status=409)
        selected = await pilot.submit(pilot.maker, command(proposal, "release", report))

        assert not shown
        assert report.plan.outcomes == TOPICS
        assert report.plan.critical is MISSING
        assert "critical" not in report.plan.model_dump()
        assert selected.selected == proposal.trial


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["enum", "expected", "recording", "checker"])
async def test_invalid_comparison_never_persists_a_trial(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
    problem: str,
) -> None:
    baseline = RETURNS
    if problem == "enum":
        baseline = RETURNS.replace(
            'Literal["accept", "deny"', 'Literal["deny", "accept"'
        )
    rules = RULES if problem == "checker" else CUSTOM
    expected = "other" if problem in ("expected", "checker") else "accept"
    entry = SUITE.cases[0].model_copy(
        update={"expected": Classification(topic=expected)}
    )
    suite = TopicSuite(name=NAME, cases=(entry,))
    replies = recording(case, response="other" if problem == "recording" else "accept")
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        suite,
        rules,
        name=NAME,
        baseline=baseline,
        recorded=replies,
    ) as pilot:
        candidate = await pilot.browser.post(
            pilot.path + "/candidates",
            json=deployment(tmp_path, trial(baseline), NAME) | {"expected_revision": 1},
            headers=pilot.author,
        )
        body = {
            "action": "propose",
            "candidate_id": candidate.json()["candidate_id"],
            "key": "refused",
            "expected_revision": 1,
            "suite": suite.model_dump(mode="json"),
            "rules": rules.model_dump(mode="json"),
        }

        refused = await pilot.browser.post(
            pilot.path + "/evals", headers=pilot.author, json=body
        )
        async with case.service.database.read_snapshot() as reader:
            versions = (await reader.scalars(select(graph_version.c.status))).all()

        assert refused.status_code == 409
        assert versions == ["active"]


@pytest.mark.asyncio
async def test_replaced_contract_and_earlier_foreign_vote_are_rejected(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        SUITE,
        CUSTOM,
        Draws(0),
        name=NAME,
        baseline=RETURNS,
        recorded=recording(case),
    ) as pilot:
        proposal = await pilot.propose(trial(RETURNS))
        report = await paired(pilot, proposal)
        owner = await designate(pilot, directory)
        token, _ = await tokens(pilot, owner)
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, authorize(proposal, report, owner))).content
        )
        item = await deliver(pilot, opened, 1)
        await submit_label(pilot, token, vote(item, 0, "escalate"))
        await submit_label(pilot, token, vote(item, 1, "deny"))
        database = case.service.database
        plan = report.plan
        other = CriticalPair(expected="accept", observed="deny")
        forged = plan.model_copy(update={"critical": (other,)})
        row = update(eval_plan).where(eval_plan.c.id == plan.id[3:])
        url = pilot.path + "/experiments"
        labels = {"authorization": "Bearer " + token}
        pair_result = report.pairs[0]
        foreign = pair_result.baseline.model_copy(
            update={"output": Classification(topic="billing")}
        )
        changed = pair_result.model_copy(update={"baseline": foreign})

        async with pilot.scheduler_turns(run_triggers=False) as turns:
            await turns.wait_until_idle()
            staged = await pilot.browser.post(
                pilot.path + "/candidates",
                json=deployment(
                    tmp_path,
                    trial(RETURNS).replace(
                        '"observed":"accept"', '"observed":"escalate"'
                    ),
                    NAME,
                )
                | {"expected_revision": 1},
                headers=pilot.author,
            )
        with pytest.raises(ValidationError):
            EvaluationReport.model_validate_json(
                report.model_copy(update={"pairs": (changed,)}).model_dump_json()
            )
        async with database.transaction() as writer:
            await writer.execute(
                row.values(
                    document=forged.model_dump_json(), digest=fingerprint(forged)
                )
            )
        substitution = await pilot.browser.get(url + "?queue=labels", headers=labels)
        async with database.transaction() as writer:
            await writer.execute(
                row.values(document=plan.model_dump_json(), digest=fingerprint(plan))
            )
            actions = experiment_action.c
            first = (actions.series_id == plan.id[3:]) & (actions.number == 3)
            saved = await writer.scalar(select(actions.receipt).where(first))
            assert isinstance(saved, str)
            entry = ExperimentReceipt.model_validate_json(saved)
            damaged = entry.model_copy(
                update={"label": Classification(topic="billing")}
            )
            await writer.execute(
                update(experiment_action)
                .where(first)
                .values(receipt=damaged.model_dump_json(), digest=fingerprint(damaged))
            )
        hidden = await pilot.browser.get(url + "?queue=labels", headers=labels)
        repeated = await submit_label(pilot, token, vote(item, 1, "deny"), 409)
        details = await pilot.browser.get(url, headers=pilot.maker)

        assert entry.label == Classification(topic="escalate")
        assert staged.status_code == 422
        assert staged.json()["error"]["code"] == "API003"
        assert (
            substitution.status_code == hidden.status_code == details.status_code == 409
        )
        assert all(
            "items" not in response.json() for response in (substitution, hidden)
        )
        assert "revision" not in repeated


def test_original_checker_identity_and_quotes_are_unchanged() -> None:
    quote = EvaluationRules(
        check="support_topic.quote.v1", repeats=1, seconds=300, require_price=False
    )
    exact_identity = (
        b"kora.support_topic.exact.v1:classify.summary:full-json:all-repeats"
    )
    quote_identity = (
        b"kora.support_topic.quote.v1:classify.summary.topic:"
        b"quote_in_input.v1:all-repeats"
    )

    with pytest.raises(ValidationError):
        QuotedClassification.model_validate({"topic": "accept", "quote": "unopened"})

    assert RULES.checker_digest == sha256(exact_identity).hexdigest()
    assert quote.checker_digest == sha256(quote_identity).hexdigest()
    assert CUSTOM.checker_digest not in (RULES.checker_digest, quote.checker_digest)
