import asyncio
import json
import socket
import ssl
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from kora.api.console_assets import ConsoleAssets
from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_protection import ProtectGraph
from kora.api.team_routes import TeamRoutes
from kora.conformance.capture import Capture, captured
from kora.db.tables import eval_plan, graph
from kora.db.team_authentication import TeamDirectory
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.evaluations import (
    Classification,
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
from kora.standalone.recorded_topics import RecordedTopics
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_worker import TeamWorker
from tests.api.support import lifespan
from tests.api.test_console_sessions import ORIGIN
from tests.client.support import write_tls_material
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import ISSUER, SUBJECT
from tests.support.parity import uncovered_operations
from tests.team_authorization.test_candidates import (
    GRAPH,
    PATH,
    SOURCE,
    STAGE,
    document,
)
from tests.team_authorization.test_team_browser import CALLBACK
from tests.team_authorization.test_team_clients import pair, serve
from tests.team_authorization.test_team_worker import TeamCase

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
