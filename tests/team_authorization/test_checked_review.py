from pathlib import Path

import pytest
from pydantic import MISSING, ValidationError
from sqlalchemy import select

from kora.api.console_routes import CSRF, SESSION
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import (
    approval_request,
    experiment,
    experiment_action,
    experiment_ticket,
    run,
    wait,
)
from kora.db.team_authentication import TeamDirectory
from kora.models.evaluations import (
    Classification,
    EvaluationReceipt,
    EvaluationReport,
    Observation,
    QuotedClassification,
)
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.checked_stand import (
    CANDIDATE,
    FIXED,
    GRAPH,
    RULES,
    drive,
    recording,
    replace_source,
)
from tests.team_authorization.evaluation_stand import (
    EVAL,
    SUITE,
    Pilot,
    api_capture,
    command,
    open_pilot,
)
from tests.team_authorization.experiment_stand import URL, Draws, approve, designate
from tests.team_authorization.test_candidates import BASE, SOURCE, STAGE, document
from tests.team_authorization.test_team_browser import mutation
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


def check_report_bindings(report: EvaluationReport) -> None:
    first, second = report.pairs
    answer = first.candidate
    assert isinstance(answer.output, QuotedClassification)
    evidence = answer.evidence
    assert evidence is not MISSING
    exact = report.plan.rules.model_copy(update={"check": "support_topic.exact.v1"})
    missing = Observation(outcome="unavailable", run_id=answer.run_id)
    incomplete = first.model_copy(update={"candidate": missing, "change": "incomplete"})
    unavailable = report.model_copy(update={"pairs": (incomplete, second)})
    invalid = {
        "exact checker": report.model_copy(
            update={"plan": report.plan.model_copy(update={"rules": exact})}
        ),
        "missing row": report.model_copy(update={"pairs": (first,)}),
        "order": report.model_copy(update={"pairs": (second, first)}),
        "repeat": report.model_copy(
            update={"pairs": (first, second.model_copy(update={"repeat": 2}))}
        ),
        "capacity": report.model_copy(update={"pairs": (first, second) * 5}),
        "runs": report.model_copy(
            update={"plan": report.plan.model_copy(update={"max_runs": 6})}
        ),
        "total": report.model_copy(
            update={"scores": report.scores.model_copy(update={"planned": 1})}
        ),
    }
    bad_answers: dict[str, dict[str, object]] = {
        "topic alone": {
            "output": Classification(topic=answer.output.topic),
            "evidence": MISSING,
        },
        "orphan proof": {"output": Classification(topic=answer.output.topic)},
        "missing proof": {"evidence": MISSING},
        "substituted quote": {
            "output": answer.output.model_copy(update={"quote": "changed"})
        },
        "missing output": {"output": None, "evidence": MISSING},
        "unexpected output": {"outcome": "unavailable"},
        "run": {"run_id": None},
        "attempt": {"attempts": ()},
        "summary": {"summary_id": None},
        "session": {"session_id": None},
        "digest": {"evidence_digest": None},
    }
    for field, value in (
        ("matched", not evidence.matched),
        ("positions", (0, 1)),
        ("message", "different"),
    ):
        bad_answers[field] = {"evidence": evidence.model_copy(update={field: value})}
    for field, value in (
        ("prompt_digest", "0" * 64),
        ("execution_contract", "0" * 64),
        ("receipt_id", evidence.proof.report_id),
    ):
        proof = evidence.proof.model_copy(update={field: value})
        bad_answers[field] = {"evidence": evidence.model_copy(update={"proof": proof})}
    for name, changes in bad_answers.items():
        row = first.model_copy(update={"candidate": answer.model_copy(update=changes)})
        invalid[name] = report.model_copy(update={"pairs": (row, second)})
    for key, other in (("candidate", second.candidate), ("baseline", second.baseline)):
        substituted = first.model_copy(update={key: other})
        invalid[key] = report.model_copy(update={"pairs": (substituted, second)})

    restored = EvaluationReport.model_validate_json(unavailable.model_dump_json())
    accepted: list[str] = []
    for label, altered in invalid.items():
        try:
            EvaluationReport.model_validate_json(altered.model_dump_json())
        except ValidationError:
            continue
        accepted.append(label)

    assert restored.pairs[0].candidate == missing
    assert not accepted, ", ".join(accepted)
    for field in ("source", "quote"):
        raw = evidence.model_dump(mode="json")
        del raw[field]
        with pytest.raises(ValidationError):
            type(evidence).model_validate(raw)


async def check_experiment_refusal(
    pilot: Pilot,
    directory: TeamDirectory,
    proposal: EvaluationReceipt,
    report: EvaluationReport,
    draws: Draws,
) -> None:
    assert "release" in report.actions
    reviewer = await designate(pilot, directory)
    body = approve(proposal, report, reviewer)
    browser = pilot.browser
    session = pilot.team.console.sessions.start_team(pilot.case.colleague)
    assert session is not None
    database = pilot.case.service.database
    async with database.read_snapshot() as reader:
        before = set(await reader.scalars(select(run.c.id)))

    refused = await browser.post(URL, headers=pilot.maker, json=body)
    delivery = await browser.post(
        URL,
        headers=pilot.author,
        json={
            "action": "deliver",
            "key": "checked-delivery",
            "plan_id": proposal.plan_id,
            "digest": proposal.plan_digest,
            "ticket": "1" * 32,
            "source": pilot.suite.cases[0].params.model_dump(),
        },
    )
    browser.cookies.set(SESSION, session[0])
    browser.cookies.set(CSRF, session[1].csrf)
    catalog = await browser.get(
        "/console" + BASE + "/launchable-graphs/support_topic", headers=SAME_ORIGIN
    )
    console = await browser.post("/console" + URL, headers=mutation(browser), json=body)
    browser.cookies.clear()
    unchanged = await pilot.report(proposal)

    assert refused.status_code == console.status_code == delivery.status_code == 409
    assert catalog.status_code == 200
    assert catalog.json()["graph_version_id"] == report.plan.baseline.version
    assert "X-Kora-Start" in catalog.headers
    assert "X-Kora-Experiments" not in catalog.headers
    assert draws.bits == [1]
    assert unchanged == report
    async with database.read_snapshot() as reader:
        assert set(await reader.scalars(select(run.c.id))) == before
        for table in (experiment, experiment_ticket, experiment_action):
            assert await reader.scalar(select(1).select_from(table).limit(1)) is None


@pytest.mark.asyncio
async def test_checked_pairs(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    suite = SUITE.model_copy(update={"cases": SUITE.cases[:2]})
    draws = Draws(1)
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        suite,
        RULES,
        randomness=draws,
        baseline=GRAPH,
        recorded=recording(case),
    ) as pilot:
        incompatible = await pilot.browser.post(
            STAGE,
            headers=pilot.author,
            json=document(tmp_path, SOURCE) | {"expected_revision": 1},
        )
        forged = document(tmp_path, CANDIDATE)
        child(forged, "ir", "graph", "nodes", "route_quote", "config")["else"] = [
            "review"
        ]
        duplicate = await pilot.browser.post(
            STAGE, headers=pilot.author, json=forged | {"expected_revision": 1}
        )

        assert incompatible.status_code in (409, 422), incompatible.text
        assert duplicate.status_code in (400, 409, 422), duplicate.text

        proposal = await pilot.propose(CANDIDATE)
        await pilot.start(proposal)

        await drive(pilot)
        report = await pilot.finish(proposal)

        assert set(report.blockers) == {"wrong_topic", "unmatched_quote"}, (
            report.model_dump_json()
        )
        assert report.scores.regressions == 2
        fabricated, paid = (pair.candidate for pair in report.pairs)
        assert fabricated.evidence is not MISSING
        assert not fabricated.evidence.matched
        assert paid.evidence is not MISSING
        assert paid.evidence.matched
        assert paid.output == QuotedClassification(topic="billing", quote="paid")
        assert report.actions == ("reject",)
        check_report_bindings(report)
        await pilot.submit(pilot.maker, command(proposal, "reject", report))

        proposal = await pilot.propose(FIXED, "repair")
        await pilot.start(proposal)
        await drive(pilot)
        report = await pilot.finish(proposal)

        assert report.eligible, report.model_dump_json()
        check_report_bindings(report)
        await check_experiment_refusal(pilot, directory, proposal, report, draws)
        pair = report.pairs[1]
        assert isinstance(pair.baseline.output, QuotedClassification)
        assert isinstance(pair.candidate.output, QuotedClassification)
        assert pair.baseline.output.quote != pair.candidate.output.quote
        assert pair.candidate.run_id is not None
        release = command(proposal, "release", report)
        original = await replace_source(pilot, pair.candidate.run_id, b"{}")

        refused = await pilot.browser.post(EVAL, headers=pilot.maker, json=release)
        await replace_source(pilot, pair.candidate.run_id, original)
        restored = await pilot.report(proposal)

        assert refused.status_code == 409
        assert restored.report_digest == report.report_digest
        await pilot.submit(pilot.maker, release)
        async with case.service.database.read_snapshot() as reader:
            assert await reader.scalar(select(approval_request.c.id)) is None
            assert (
                await reader.scalar(select(wait.c.id).where(wait.c.kind == "approval"))
                is None
            )
