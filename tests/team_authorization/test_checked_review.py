import asyncio
import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from httpx import Response
from pydantic import MISSING
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.db.tables import approval_request, artifact_version, run, run_inputs, wait
from kora.db.team_authentication import TeamDirectory
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.evaluations import EvaluationRules, QuotedClassification
from kora.models.inbox import InboxPage, InboxReview
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.recorded_topics import RecordedTopics
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.cli.process import kora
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
from tests.team_authorization.test_git_release import operate, tools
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


@pytest.mark.asyncio
async def test_checked_pairs(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    suite = SUITE.model_copy(update={"cases": SUITE.cases[:2]})
    async with open_pilot(
        case,
        directory,
        client,
        preparer,
        tmp_path,
        suite,
        RULES,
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
        await pilot.submit(pilot.maker, command(proposal, "reject", report))

        proposal = await pilot.propose(FIXED, "repair")
        await pilot.start(proposal)
        await drive(pilot)
        report = await pilot.finish(proposal)

        assert report.eligible, report.model_dump_json()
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
    key, reply = replies.replies[0]
    assert isinstance(reply, QuotedClassification)
    changed = replace(
        replies,
        replies=(
            (key, reply.model_copy(update={"quote": "late"})),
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
