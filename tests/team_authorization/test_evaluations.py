import asyncio
import json
import socket
import ssl
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from kora.api.agent_execution import AgentExecutionRefused
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import CSRF, SESSION
from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_protection import ProtectGraph
from kora.api.team_routes import TeamRoutes
from kora.client.transport import KoraClient
from kora.conformance.capture import Capture, captured
from kora.db.tables import artifact_version, attempt, eval_plan, graph, run, run_inputs
from kora.db.team_authentication import TeamDirectory
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.evaluations import (
    Classification,
    EvaluationCommand,
    EvaluationReceipt,
    EvaluationReport,
    EvaluationRules,
    Evaluations,
    TopicSuite,
    fingerprint,
)
from kora.models.team_admin import IdentityAllowlistEntry
from kora.observability import Level, LoggingSettings
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.storage.content_files import content_path
from kora.protocols.storage_models import ContentRef
from kora.standalone.recorded_topics import RecordedTopics
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_worker import TeamWorker
from tests.api.deployment_cases import preparer
from tests.api.support import lifespan, storage_dir
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.cli.process import kora
from tests.client.support import write_tls_material
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import ISSUER, SUBJECT, client, signer
from tests.support.parity import uncovered_operations
from tests.team_authorization.test_candidates import (
    BASE,
    GRAPH,
    PATH,
    SOURCE,
    STAGE,
    document,
)
from tests.team_authorization.test_git_release import operate, tools
from tests.team_authorization.test_team_browser import CALLBACK, mutation
from tests.team_authorization.test_team_clients import pair, serve
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]
EVAL = PATH + "/evals"
EXAMPLES = Path("examples/support-topic/evals")
SUITE = TopicSuite.model_validate_json((EXAMPLES / "suite.json").read_bytes())
RULES = EvaluationRules.model_validate_json((EXAMPLES / "rules.json").read_bytes())
FIRST = SOURCE.replace("Return", "Treat paid orders as billing. Return")
FIXED = SOURCE.replace(
    "Return", "Duplicate payments mean billing. Late couriers mean delivery. Return"
)


@pytest.fixture
def api_capture() -> Generator[Capture]:
    with captured(
        COMPONENT,
        LoggingSettings(level=Level.DEBUG),
        "evaluation-test",
        AuthorityClock().now,
        max_bytes=4 * 1024 * 1024,
    ) as capture:
        yield capture
        diagnostics = json.dumps(capture.finish())
        assert all(
            item.params.message not in diagnostics and item.rule not in diagnostics
            for item in SUITE.cases
        )


def replay(case: TeamCase) -> RecordedTopics:
    answers: list[tuple[str, Classification]] = []
    for source, topics in (
        (SOURCE, ("delivery", "delivery", "other", "delivery")),
        (FIRST, ("billing", "billing", "other", "delivery")),
        (FIXED, ("billing", "delivery", "other", "delivery")),
    ):
        prompt = source.split('"""')[1]
        for topic, example in zip(topics, SUITE.cases, strict=True):
            rendered = (
                prompt.encode()
                + b"\n\nInput data (JSON)\n"
                + canonical_bytes(example.params.model_dump())
            )
            answers.append(
                (
                    sha256(rendered).hexdigest(),
                    Classification.model_validate({"topic": topic}),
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


@dataclass
class Pilot:
    case: TeamCase
    worker: TeamWorker
    browser: httpx.AsyncClient
    author: dict[str, str]
    maker: dict[str, str]
    team: TeamRoutes
    settings: ProtectGraph
    root: Path
    mcp: str
    suite: TopicSuite
    rules: EvaluationRules

    async def submit(
        self, actor: dict[str, str], action: JsonObject
    ) -> EvaluationReceipt:
        response = await self.browser.post(EVAL, headers=actor, json=action)
        assert response.status_code == 200, response.text
        return EvaluationReceipt.model_validate_json(response.content)

    async def propose(
        self, source: str = FIRST, key: str = "plan"
    ) -> EvaluationReceipt:
        staged = await self.browser.post(
            STAGE,
            json=document(self.root, source) | {"expected_revision": 1},
            headers=self.author,
        )
        assert staged.status_code == 200, staged.text
        return await self.submit(
            self.author,
            {
                "key": key,
                "action": "propose",
                "candidate_id": staged.json()["candidate_id"],
                "expected_revision": 1,
                "suite": self.suite.model_dump(mode="json"),
                "rules": self.rules.model_dump(mode="json"),
            },
        )

    async def report(self, receipt: EvaluationReceipt) -> EvaluationReport:
        response = await self.browser.get(
            EVAL, params={"plan": receipt.plan_id}, headers=self.maker
        )
        assert response.status_code == 200, response.text
        report = Evaluations.model_validate_json(response.content).report
        assert report is not None
        return report

    async def start(self, receipt: EvaluationReceipt) -> None:
        await self.submit(self.maker, command(receipt, "confirm"))
        await self.submit(self.author, command(receipt, "start"))

    async def finish(self, receipt: EvaluationReceipt) -> EvaluationReport:
        runner = self.case.service.evaluations
        assert runner is not None
        async with asyncio.timeout(15):
            while True:
                await runner.step()
                async with self.case.service.database.read_snapshot() as reader:
                    state = await reader.scalar(
                        select(eval_plan.c.state).where(
                            eval_plan.c.id == receipt.plan_id[3:]
                        )
                    )
                if state == "finished":
                    return await self.report(receipt)


def command(
    receipt: EvaluationReceipt, action: str, report: EvaluationReport | None = None
) -> JsonObject:
    body: JsonObject = {
        "plan_id": receipt.plan_id,
        "plan_digest": receipt.plan_digest,
        "expected_revision": receipt.revision,
        "action": action,
        "key": receipt.plan_id + "-" + action,
    }
    if action != "start":
        body["reason"] = "Checked the recorded examples."
    if report:
        body["report_digest"] = report.report_digest
    if action == "rollback":
        body["previous_version"] = receipt.baseline
    return body


@asynccontextmanager
async def open_pilot(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
    suite: TopicSuite = SUITE,
    rules: EvaluationRules = RULES,
) -> AsyncGenerator[Pilot]:
    service = case.service
    async with service.database.transaction() as writer:
        await writer.execute(
            update(directory.membership)
            .where(directory.membership.c.namespace_id == service.namespace_id)
            .values(editor=True, transcripts=True)
        )
    runner = replay(case) if service.harness == "codex" else case.runner
    source = SOURCE.replace('harness="codex"', f'harness="{service.harness}"')
    async with service.worker(
        case.credential, case.runner.installation, case.runner.worker, runner
    ) as worker:
        bootstrap = await case.routes(service)
        async with (
            lifespan(bootstrap),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=bootstrap), base_url=ORIGIN
            ) as http,
        ):
            author = await case.login(http, SUBJECT)
            maker = await case.login(http, "colleague")
            _, mcp = await pair(http)
            response = await http.post(
                PATH + "/versions", json=document(tmp_path, source), headers=author
            )
            assert response.status_code == 201, response.text
        async with service.database.read_snapshot() as reader:
            graph_id = (
                await reader.execute(select(graph.c.id).where(graph.c.name == GRAPH))
            ).scalar_one()
        await case.enable(graph_id, True)
        settings = ProtectGraph(
            action="protect",
            namespace_id=service.namespace_id,
            graph_id=graph_id,
            expected_revision=0,
            expected_graph_version=response.json()["graph_version_id"],
            suite_digest=fingerprint(suite),
            rules_digest=fingerprint(rules),
            decision_makers=tuple(
                IdentityAllowlistEntry(issuer=ISSUER, subject=person)
                for person in (SUBJECT, "colleague")
            ),
        )
        async with httpx.AsyncClient(trust_env=False) as transport:
            team = team_routes(
                ORIGIN,
                ConsoleAssets(b"doc", {}),
                service.database,
                service.clock,
                replace(client, redirect_uri=ORIGIN + CALLBACK),
                transport,
            )
            app = await service.application(preparer, team, protection=settings)
            async with (
                lifespan(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url=ORIGIN,
                    trust_env=False,
                ) as browser,
            ):
                yield Pilot(
                    case,
                    worker,
                    browser,
                    author,
                    maker,
                    team,
                    settings,
                    tmp_path,
                    mcp.token,
                    suite,
                    rules,
                )


@asynccontextmanager
async def connected(
    pilot: Pilot, preparer: DeploymentPreparer, client: OidcClient
) -> AsyncGenerator[tuple[Pilot, Path]]:
    case = pilot.case
    tmp_path = pilot.root
    tls = write_tls_material(tmp_path)
    async with httpx.AsyncClient(trust_env=False) as transport:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
            team = team_routes(
                origin,
                ConsoleAssets(b"doc", {}),
                case.service.database,
                case.service.clock,
                replace(client, redirect_uri=origin + CALLBACK),
                transport,
            )
            app = await case.service.application(
                preparer, team, protection=pilot.settings
            )

            framework = app.application
            assert isinstance(framework, FastAPI)
            schema = framework.openapi()
            route = "/api/v1/namespaces/{ns}/graphs/{graph}/evals"
            entry = schema["paths"][route]
            assert set(entry) == {"get", "post"}
            assert not uncovered_operations({route: entry}, Path("src").resolve())
            for name in ("TopicSuite", "EvaluationRules"):
                assert name in schema["components"]["schemas"]
                assert "#/components/schemas/" + name in json.dumps(entry)
            async with (
                serve(app, listener, tls),
                httpx.AsyncClient(
                    trust_env=False,
                    base_url=origin,
                    verify=ssl.create_default_context(cafile=str(tls.authority)),
                ) as browser,
            ):
                yield replace(pilot, browser=browser, team=team), tls.authority


@pytest.mark.asyncio
async def test_recorded_release_journey(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path) as pilot:
        proposal = await pilot.propose()
        await pilot.start(proposal)
        runner = pilot.case.service.evaluations
        assert runner is not None

        async with asyncio.timeout(60):
            for index in range(8):
                await runner.step()
                claim = await pilot.worker.next_claim()
                if index == 6:
                    path = BASE + "/runs/run_" + claim.run_id
                    preview = await pilot.browser.get(
                        path + "/cancel-preview", headers=pilot.author
                    )
                    cancelled = await pilot.browser.post(
                        path + "/cancel",
                        headers=pilot.author,
                        json={"revision": preview.json()["revision"]},
                    )
                    assert cancelled.status_code == 200, cancelled.text
                await pilot.worker.execute(claim)
        report = await pilot.finish(proposal)

        assert report.scores.complete == 3, report.model_dump_json()
        assert report.scores.baseline_paired == report.scores.candidate_paired == 2
        assert report.scores.baseline == 3
        assert report.scores.candidate == 2
        assert report.scores.regressions == 1
        assert report.pairs[1].change == "regressed"
        assert report.pairs[3].candidate.outcome == "cancelled"
        assert report.actions == ("reject",)

        refused = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(proposal, "release", report)
        )
        rejection = await pilot.submit(pilot.maker, command(proposal, "reject", report))
        assert refused.status_code == 409
        assert rejection.selected == rejection.baseline


@pytest.mark.asyncio
async def test_corrected_release_and_rollback(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with (
        open_pilot(case, directory, client, preparer, tmp_path) as local,
        connected(local, preparer, client) as (pilot, _),
    ):
        older = await pilot.propose()
        await pilot.submit(pilot.maker, command(older, "confirm"))
        proposal = await pilot.propose(FIXED, "corrected")
        await pilot.start(proposal)

        async with asyncio.timeout(60):
            for _ in range(8):
                await pilot.worker.run_once()
            report = await pilot.report(proposal)
            while report.state == "running":
                report = await pilot.report(proposal)

        assert report.eligible, report.model_dump_json()
        assert report.scores.candidate == 4
        assert report.scores.baseline == 3
        assert report.scores.fixed == 1
        assert report.scores.candidate_cost.completeness != "complete"

        release = command(proposal, "release", report)
        promoted, duplicate = await asyncio.gather(
            pilot.submit(pilot.maker, release), pilot.submit(pilot.maker, release)
        )
        conflict = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=release | {"reason": "Changed"}
        )
        resumed = await pilot.browser.get(EVAL, headers=pilot.maker)
        accepted = await pilot.browser.post(
            PATH + "/runs",
            headers=pilot.author | {"idempotency-key": "pinned"},
            json={
                "params": SUITE.cases[0].params.model_dump(),
                "graph_version": proposal.trial,
            },
        )
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == case.colleague)
                .values(transcripts=False)
            )
        incorrect = await pilot.browser.post(
            EVAL,
            headers=pilot.maker,
            json=command(promoted, "rollback") | {"previous_version": proposal.trial},
        )
        restored = await pilot.submit(pilot.maker, command(promoted, "rollback"))
        replayed = await pilot.submit(pilot.maker, command(promoted, "rollback"))
        async with case.service.database.read_snapshot() as reader:
            selected = await reader.scalar(
                select(run.c.graph_version_id).where(
                    run.c.id == accepted.json()["run_id"][4:]
                )
            )
        async with case.service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == case.colleague)
                .values(transcripts=True)
            )
        stale = await pilot.browser.post(
            EVAL, headers=pilot.author, json=command(older, "start")
        )
        history = await pilot.report(proposal)

        assert resumed.json()["selected"] == proposal.trial
        assert accepted.status_code == 201
        assert selected == proposal.trial[3:]
        assert incorrect.status_code == 409
        assert restored == replayed
        assert promoted == duplicate
        assert promoted.selected == proposal.trial
        assert promoted.revision == 2
        assert restored.selected == proposal.baseline
        assert restored.revision == 3
        assert stale.status_code == conflict.status_code == 409
        assert history.state == "rolled_back"
        assert [entry.action for entry in history.history] == [
            "propose",
            "confirm",
            "start",
            "release",
            "rollback",
        ]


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


async def short_evaluation(pilot: Pilot) -> tuple[EvaluationReceipt, EvaluationReport]:
    proposal = await pilot.propose(FIXED)
    await pilot.start(proposal)
    runner = pilot.case.service.evaluations
    assert runner is not None
    async with asyncio.timeout(30):
        for _ in range(2 * pilot.rules.repeats):
            await runner.step()
            await pilot.worker.run_once()
    report = await pilot.finish(proposal)
    assert report.eligible
    return proposal, report


ONE = TopicSuite(name="single", cases=SUITE.cases[:1])


@pytest.mark.asyncio
async def test_concurrent_opposite_decisions(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with open_pilot(case, directory, client, preparer, tmp_path, ONE) as pilot:
        receipt, report = await short_evaluation(pilot)

        results = await asyncio.gather(
            *(
                pilot.browser.post(
                    EVAL, headers=pilot.maker, json=command(receipt, action, report)
                )
                for action in ("reject", "release")
            )
        )
        saved = await pilot.report(receipt)

        assert sorted(item.status_code for item in results) == [200, 409]
        assert len(saved.history) == 4
        assert saved.history[-1].action == next(
            item.json()["action"] for item in results if item.status_code == 200
        )
        assert saved.state in ("rejected", "released")


@pytest.mark.asyncio
async def test_revalidate_original_proof(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
    storage_dir: Path,
) -> None:
    rules = RULES.model_copy(update={"repeats": 2})
    async with open_pilot(
        case, directory, client, preparer, tmp_path, ONE, rules
    ) as pilot:
        receipt, report = await short_evaluation(pilot)
        observation = report.pairs[1].candidate
        assert observation.run_id is not None
        run_id = observation.run_id[4:]
        attempt_id = observation.attempts[0][4:]
        database = case.service.database
        release = command(receipt, "release", report)
        async with database.read_snapshot() as reader:
            original = await reader.scalar(
                select(run_inputs.c.params).where(run_inputs.c.run_id == run_id)
            )
            stored = await reader.scalar(
                select(artifact_version.c.storage_ref).where(
                    artifact_version.c.id == observation.summary_id
                )
            )
        assert isinstance(stored, str)
        ref = ContentRef.model_validate_json(stored)
        path = (storage_dir / "store").joinpath(*content_path(ref.address))

        async with database.transaction() as writer:
            await writer.execute(
                update(run_inputs)
                .where(run_inputs.c.run_id == run_id)
                .values(params=b"{}")
            )
        missing_input = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=release
        )
        async with database.transaction() as writer:
            await writer.execute(
                update(run_inputs)
                .where(run_inputs.c.run_id == run_id)
                .values(params=original)
            )
            await writer.execute(
                update(attempt).where(attempt.c.id == attempt_id).values(number=2)
            )
        mismatch = await pilot.browser.post(EVAL, headers=pilot.maker, json=release)
        async with database.transaction() as writer:
            await writer.execute(
                update(attempt).where(attempt.c.id == attempt_id).values(number=1)
            )
        restored = await pilot.report(receipt)
        path.unlink()
        damaged = await pilot.report(receipt)
        missing_output = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=release
        )
        await case.enable(pilot.settings.graph_id, False)
        await case.enable(pilot.settings.graph_id, True)
        stale = await pilot.report(receipt)

        assert restored.eligible
        assert restored.report_digest == report.report_digest
        assert damaged.pairs[1].candidate.outcome in ("missing", "unavailable")
        assert not damaged.eligible
        assert (
            missing_input.status_code
            == mismatch.status_code
            == missing_output.status_code
            == 409
        )
        assert damaged.actions == ("reject",)
        assert "stale" in stale.blockers
        assert not stale.actions


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False])
async def test_every_repeat_and_missing_price_block_release(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
    known: bool,
) -> None:
    suite = TopicSuite(name="late-courier", cases=(SUITE.cases[1],))
    rules = RULES.model_copy(
        update={"require_price": True, "repeats": 2 if known else 1}
    )
    source = FIRST if known else SOURCE.replace("Return", "New recording. Return")
    async with open_pilot(
        case, directory, client, preparer, tmp_path, suite, rules
    ) as pilot:
        receipt = await pilot.propose(source)
        await pilot.start(receipt)
        running = await pilot.report(receipt)
        runner = case.service.evaluations
        assert runner is not None

        early = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(receipt, "release", running)
        )
        async with asyncio.timeout(30):
            for _ in range(2 * rules.repeats):
                await runner.step()
                await pilot.worker.run_once()
        report = await pilot.finish(receipt)
        refused = await pilot.browser.post(
            EVAL, headers=pilot.maker, json=command(receipt, "release", report)
        )
        attempts = {
            side.attempts[0]
            for row in report.pairs
            for side in (row.baseline, row.candidate)
        }

        assert early.status_code == refused.status_code == 409
        assert len(attempts) == 2 * rules.repeats
        assert report.actions == ("reject",)
        assert "price_incomplete" in report.blockers
        assert ("wrong_topic" if known else "failed") in report.blockers
        assert all(
            row.candidate.outcome == ("fail" if known else "failed")
            for row in report.pairs
        )
        assert report.scores.complete == (2 if known else 0)
        assert report.scores.regressions == (2 if known else 0)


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
