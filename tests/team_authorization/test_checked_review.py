import asyncio
import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from httpx import Response
from pydantic import MISSING, ValidationError
from sqlalchemy import select, update

from kora.api.agent_execution import AgentExecution, AgentExecutionRefused
from kora.api.console_routes import CSRF, SESSION
from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import ClientError, KoraClient
from kora.db.tables import (
    approval_request,
    artifact_version,
    experiment,
    experiment_action,
    experiment_ticket,
    run,
    run_inputs,
    wait,
)
from kora.db.team_authentication import TeamDirectory
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.evaluations import (
    Classification,
    EvaluationReceipt,
    EvaluationReport,
    EvaluationRules,
    Observation,
    QuotedClassification,
)
from kora.models.first_agent import prepare_team_request
from kora.models.inbox import InboxPage, InboxReview
from kora.models.worker_usage import UsageReport
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.harness.codex.personal_result import prepare_agent_artifacts
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.standalone.recorded_topics import RecordedTopics
from kora.standalone.team_worker import TeamTurn
from kora.standalone.worker_cancellation import report_closure
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.cli.process import kora
from tests.client.support import (
    CREDENTIAL,
    Reader,
    Writer,
    peer,
    read_request,
    reply,
)
from tests.client.test_event_identity import assert_invalid_read
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.evaluation_stand import (
    EVAL,
    SUITE,
    Pilot,
    api_capture,
    command,
    connected,
    open_pilot,
)
from tests.team_authorization.test_candidates import BASE, PATH, SOURCE, STAGE, document
from tests.team_authorization.test_experiments import URL, Draws, approve, designate
from tests.team_authorization.test_git_release import operate, tools
from tests.team_authorization.test_team_browser import mutation
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]

EXAMPLE = Path("examples/checked-review")
GRAPH = (EXAMPLE / "graph.py").read_text()
RULES = EvaluationRules.model_validate_json((EXAMPLE / "rules.json").read_bytes())
INBOX = BASE + "/inbox"
CANDIDATE = GRAPH.replace(
    "Treat its text", "Treat paid orders as billing. Treat its text"
)
FIXED = GRAPH.replace("Treat its text", "Late couriers mean delivery. Treat its text")
MESSAGE = "📦 Hello courier, hello courier."


def recording(case: TeamCase) -> RecordedTopics:
    answers: list[tuple[str, QuotedClassification]] = []
    for source, replies in (
        (GRAPH, (("delivery", "courier"), ("billing", "charged twice"))),
        (CANDIDATE, (("billing", "paid"), ("billing", "refunded"))),
        (FIXED, (("delivery", "three days late"), ("billing", "twice"))),
    ):
        prompt = source.split('"""')[1]
        for message, (topic, quote) in (
            (SUITE.cases[1].params.message, replies[0]),
            (SUITE.cases[0].params.message, replies[1]),
            (MESSAGE, ("delivery", "courier")),
            ("Where is my order?", ("delivery", "missing")),
            ("Invalid quote", ("other", "   ")),
        ):
            rendered = (
                prompt.encode()
                + b"\n\nInput data (JSON)\n"
                + canonical_bytes({"message": message})
            )
            answers.append(
                (
                    sha256(rendered).hexdigest(),
                    QuotedClassification.model_validate(
                        {"topic": topic, "quote": quote}
                    ),
                )
            )
    assert case.runner.registry is not None
    return RecordedTopics(
        case.runner.installation,
        case.runner.worker,
        case.service.clock,
        tuple(answers),
        case.runner.registry,
    )


async def replace_source(pilot: Pilot, run_id: str, params: bytes) -> bytes:
    key = run_inputs.c.run_id == run_id[4:]
    async with pilot.case.service.database.transaction() as writer:
        original = await writer.scalar(select(run_inputs.c.params).where(key))
        await writer.execute(update(run_inputs).where(key).values(params=params))
    assert isinstance(original, bytes)
    return original


async def start(pilot: Pilot, message: str, key: str) -> str:
    response = await pilot.browser.post(
        PATH + "/runs",
        json={"params": {"message": message}},
        headers=pilot.author | {"idempotency-key": key},
    )
    assert response.status_code == 201, response.text
    async with asyncio.timeout(15):
        await pilot.worker.run_once()
    return response.json()["run_id"]


@pytest.mark.asyncio
async def test_checked_completion_requires_current_recorded_profile(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    service = case.service
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        rules=RULES,
        baseline=GRAPH,
        recorded=recording(case),
    ) as pilot:
        worker = pilot.worker
        started = await pilot.browser.post(
            PATH + "/runs",
            json={"params": {"message": MESSAGE}},
            headers=pilot.author | {"idempotency-key": "complete"},
        )
        assert started.status_code == 201
        async with asyncio.timeout(15):
            claim = await worker.next_claim()
        payload = prepare_team_request(
            claim,
            worker.installation,
            version=worker.channel.version,
            harness=worker.channel.harness,
        ).payload
        await worker.client.transition(claim.attempt_id, "seal", payload)
        descriptor = worker.channel.descriptor
        assert descriptor is not None
        grant = claim.current_grant
        turn = await worker.supervisor.run(
            payload,
            grant,
            claim.grant_history,
            deadline=asyncio.get_running_loop().time() + 15,
            stop=worker.stop,
            authorize=lambda: worker.dispatch(claim, descriptor.digest),
        )
        assert isinstance(turn, TeamTurn)
        await report_closure(
            worker.client,
            claim,
            turn.closure,
            usage=UsageReport(
                lease_epoch=grant.lease_epoch,
                dispatcher_id=grant.dispatcher_id,
                rows=turn.session.usage,
                coverage=turn.session.usage_coverage,
            ),
        )
        answer = prepare_agent_artifacts(
            turn.session,
            model=turn.model,
            price=claim.price_table,
            worker_id=grant.worker_id,
            attempt_id=claim.attempt_id,
            node_path=claim.node_path,
            duration_ms=0,
            request_digest=descriptor.digest,
        )
        context = ProtocolContext(
            claim.namespace_id,
            claim.run_id,
            claim.attempt_id,
            service.diagnostics.logger(COMPONENT),
            None,
            None,
            descriptor.digest,
            None,
            service.clock,
            NoActivity(),
        )
        artifacts = await service.records.storage.save(
            context,
            claim,
            answer.summary,
            answer.session,
            model=answer.model,
            source_binding_digest=answer.source_binding_digest,
        )
        unrecorded = replace(
            worker.execution,
            recorded_supervisor=None,
            recorded_profile=None,
            recorded_claim=None,
        )
        assert unrecorded.confirmed()
        assert not unrecorded.checked_reviews
        execution = AgentExecution(
            service.database,
            service.clock,
            service.identifiers,
            service.profile.limits,
            service.records,
            team=unrecorded,
        )

        with pytest.raises(AgentExecutionRefused):
            await execution.complete(
                claim,
                case.credential.principal,
                descriptor,
                artifacts,
                answer.source_binding_digest,
                None,
            )

        async with service.database.read_snapshot() as reader:
            assert await reader.scalar(select(artifact_version.c.id)) is None
            assert await reader.scalar(select(approval_request.c.id)) is None
        execution.team = worker.execution
        await execution.complete(
            claim,
            case.credential.principal,
            descriptor,
            artifacts,
            answer.source_binding_digest,
            None,
        )

        async with service.database.read_snapshot() as reader:
            assert await reader.scalar(select(approval_request.c.status)) == "pending"


@pytest.mark.asyncio
async def test_checked_inbox(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with case.service.database.transaction() as writer:
        await writer.execute(
            update(directory.membership)
            .where(directory.membership.c.owner_id == case.colleague)
            .values(approve=True)
        )
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        rules=RULES,
        baseline=GRAPH,
        recorded=recording(case),
    ) as pilot:
        identity = await start(pilot, MESSAGE, "matched")

        page = await pilot.browser.get(INBOX, headers=pilot.maker)
        (item,) = InboxPage.model_validate_json(page.content).items
        detail = await pilot.browser.get(INBOX + "/" + item.id, headers=pilot.maker)

        assert detail.status_code == 200, detail.text
        review = InboxReview.model_validate_json(detail.content)
        assert review.item.run_id == identity
        assert review.evidence is not MISSING
        assert review.evidence.message == MESSAGE
        assert review.evidence.positions == (8, 15)

        assert detail.headers["cache-control"] == "no-store"
        assert MESSAGE not in page.text
        assert review.evidence.proof == item.proof

        path = INBOX + "/" + item.id
        answer = {"decision": "approve", "revision": review.revision}

        async def approve() -> Response:
            return await pilot.browser.post(
                path + "/respond", json=answer, headers=pilot.maker
            )

        original = await replace_source(
            pilot, identity, b'{"message":"Different courier"}'
        )
        stale = await approve()
        failed = await pilot.browser.get(path, headers=pilot.maker)
        await replace_source(pilot, identity, original)

        assert stale.status_code == failed.status_code == 409
        assert MESSAGE not in stale.text + failed.text

        membership = update(directory.membership).where(
            directory.membership.c.owner_id == case.colleague
        )
        async with case.service.database.transaction() as writer:
            await writer.execute(membership.values(transcripts=False))
        revoked = await approve()
        async with case.service.database.transaction() as writer:
            await writer.execute(membership.values(transcripts=True))

        assert revoked.status_code == 403

        answers = await asyncio.gather(approve(), approve())
        result = await pilot.browser.get(
            BASE + "/runs/" + identity + "/result", headers=pilot.maker
        )

        assert sorted(a.status_code for a in answers) == [200, 409]
        assert result.status_code == 200, result.text

        unmatched = await start(pilot, "Where is my order?", "manual")
        history = await pilot.browser.get(
            BASE + "/runs/" + unmatched + "/events", headers=pilot.maker
        )

        assert history.status_code == 200, history.text
        assert any(
            event["kind"] == "node.failed"
            and event.get("reason") == "manual_source_verification"
            for event in history.json()["items"]
        )
        assert any(
            event.get("selected_targets") == ["manual_source_verification"]
            for event in history.json()["items"]
        )
        assert "Where is my order?" not in history.text
        assert "approval.requested" not in history.text
        async with case.service.database.read_snapshot() as reader:
            assert (
                await reader.scalar(
                    select(run.c.status).where(run.c.id == unmatched[4:])
                )
                == "failed"
            )
            assert (await reader.scalars(select(approval_request.c.status))).all() == [
                "approved"
            ]

        invalid_run = await start(pilot, "Invalid quote", "invalid")
        failure = await pilot.browser.get(
            BASE + "/runs/" + invalid_run + "/events", headers=pilot.maker
        )

        assert failure.status_code == 200
        events = failure.json()["items"]
        assert any(
            event["kind"] == "node.failed"
            and event.get("node_path") == "quote_source"
            and event.get("reason") == "artifact_invalid"
            for event in events
        )
        assert all(
            event.get("reason") != "manual_source_verification" for event in events
        )
        assert all(event["kind"] != "branch.selected" for event in events)
        assert "approval.requested" not in failure.text

        await start(pilot, MESSAGE, "expire")
        listing = await pilot.browser.get(INBOX, headers=pilot.maker)
        (expiring,) = InboxPage.model_validate_json(listing.content).items
        assert expiring.proof is not MISSING
        url = INBOX + "/" + expiring.id + "/respond"
        candidate = {"decision": "approve", "revision": expiring.revision()}
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(artifact_version)
                .where(artifact_version.c.id == expiring.proof.report_id)
                .values(inline={"matched": True})
            )

        invalid = await pilot.browser.post(url, json=candidate, headers=pilot.maker)
        clock = case.service.clock
        assert isinstance(clock, AuthorityClock)
        clock.moment = expiring.deadline
        expired = await pilot.browser.post(url, json=candidate, headers=pilot.maker)

        assert invalid.status_code == expired.status_code == 409
        async with case.service.database.read_snapshot() as reader:
            assert (
                await reader.scalar(
                    select(approval_request.c.status).where(
                        approval_request.c.id == expiring.id
                    )
                )
                == "expired"
            )
            assert (
                await reader.scalar(select(wait.c.id).where(wait.c.status == "open"))
                is None
            )


async def drive(pilot: Pilot) -> None:
    runner = pilot.case.service.evaluations
    assert runner is not None
    async with asyncio.timeout(60):
        for _ in range(2 * len(pilot.suite.cases)):
            await runner.step()
            await pilot.worker.run_once()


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


@pytest.mark.asyncio
async def test_checked_clients(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    replies = recording(case)
    key, recorded = replies.replies[0]
    assert isinstance(recorded, QuotedClassification)
    changed = replace(
        replies,
        replies=(
            (key, recorded.model_copy(update={"quote": "late"})),
            *replies.replies[1:],
        ),
    )
    assert changed.profile != replies.profile

    async with case.service.database.transaction() as writer:
        await writer.execute(
            update(directory.membership)
            .where(directory.membership.c.owner_id == case.colleague)
            .values(approve=True)
        )
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        SUITE.model_copy(update={"cases": SUITE.cases[1:2]}),
        RULES,
        baseline=GRAPH,
        recorded=replies,
    ) as pilot:
        proposal = await pilot.propose(FIXED)
        await pilot.start(proposal)
        await drive(pilot)
        report = await pilot.finish(proposal)
        assert report.eligible
        await start(pilot, MESSAGE, "parity")
        page = await pilot.browser.get(INBOX, headers=pilot.maker)
        (item,) = InboxPage.model_validate_json(page.content).items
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
                review = await python.inbox("default", item.id)
                cli = await kora(["inbox", item.id, "--json"], env)
                wire = await operating.request(
                    "tools/call",
                    {
                        "name": "kora_inbox",
                        "arguments": {"namespace": "default", "item": item.id},
                    },
                )
                direct = await python.evaluations(
                    "default", "support_topic", plan=proposal.plan_id
                )
                listing = await kora(
                    [
                        "eval",
                        "reports",
                        "support_topic",
                        "--plan",
                        proposal.plan_id,
                        "--json",
                    ],
                    env,
                )
                repeated = await operate(
                    operating, "evaluations", plan=proposal.plan_id
                )
                rejected = await stand.browser.post(
                    INBOX + "/" + item.id + "/respond",
                    json={"decision": "reject", "revision": item.revision()},
                    headers=pilot.maker,
                )

                assert cli.code == listing.code == 0
                assert (
                    json.loads(cli.stdout)
                    == review.document
                    == child(wire, "result", "structuredContent")
                )
                assert child(review.document, "evidence")["positions"] == [8, 15]
                assert json.loads(listing.stdout) == direct.document == repeated
                assert direct.response.report == report
                assert rejected.status_code == 200
                assert rejected.json()["run_status"] == "failed"

    (pair,) = report.pairs
    stripped = pair.baseline.model_copy(
        update={"output": Classification(topic="delivery"), "evidence": MISSING}
    )
    altered = pair.model_copy(update={"baseline": stripped})
    foreign = direct.response.model_copy(
        update={"report": report.model_copy(update={"pairs": (altered,)})}
    )
    denied = direct.response.model_copy(
        update={"can_read": False, "can_propose": False}
    )

    async def reject_report(body: bytes) -> None:
        async def handle(reader: Reader, writer: Writer) -> None:
            await read_request(reader)
            reply(writer, body)

        async with peer(handle) as api, KoraClient(api.url, CREDENTIAL) as transport:
            with pytest.raises(ClientError) as failure:
                await transport.evaluations(
                    "default", "support_topic", plan=proposal.plan_id
                )

        assert failure.value.code == "CLT003"

    await reject_report(foreign.model_dump_json().encode())
    await reject_report(denied.model_dump_json().encode())
    await assert_invalid_read(
        foreign.model_dump(mode="json"),
        ["eval", "reports", "support_topic", "--plan", proposal.plan_id, "--json"],
        "kora_evaluations",
        {"namespace": "default", "graph": "support_topic", "plan": proposal.plan_id},
        private=report.report_digest,
    )
