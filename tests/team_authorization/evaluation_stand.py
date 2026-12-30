import asyncio
import json
import socket
import ssl
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from secrets import token_bytes

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from kora.api.agent_execution import AgentExecutionRefused
from kora.api.console_assets import ConsoleAssets
from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_protection import ProtectGraph
from kora.api.team_routes import TeamRoutes
from kora.client import KoraClient
from kora.conformance.capture import Capture, captured
from kora.db.identifiers import Randomness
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
from kora.models.worker_claims import WorkerClaimRequest, WorkerClaimResponse
from kora.observability import Level, LoggingSettings
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.recorded_topics import RecordedTopics
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_worker import TeamSupervisor, TeamWorker
from tests.api.support import lifespan
from tests.api.test_console_sessions import ORIGIN
from tests.client.support import write_tls_material
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import ISSUER, SUBJECT
from tests.support.ci_progress import progress
from tests.support.parity import uncovered_operations
from tests.team_authorization.test_candidates import (
    BASE,
    GRAPH,
    PATH,
    SOURCE,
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
ACTIVE_CAPTURE = ContextVar[Capture | None]("evaluation_capture", default=None)


def check_diagnostics(records: list[dict[str, object]]) -> None:
    diagnostics = json.dumps(records)
    assert all(
        item.params.message not in diagnostics and item.rule not in diagnostics
        for item in SUITE.cases
    )


async def check_stage(_response: httpx.Response) -> None:
    capture = ACTIVE_CAPTURE.get()
    if capture is not None:
        check_diagnostics(capture.reader.drain_records())


@pytest.fixture
def api_capture() -> Generator[Capture]:
    with captured(
        COMPONENT,
        LoggingSettings(level=Level.DEBUG),
        "evaluation-test",
        AuthorityClock().now,
        max_bytes=4 * 1024 * 1024,
    ) as capture:
        token = ACTIVE_CAPTURE.set(capture)
        try:
            yield capture
        finally:
            ACTIVE_CAPTURE.reset(token)
            check_diagnostics(capture.finish())


def deployment(root: Path, source: str, name: str) -> JsonObject:
    renamed = source.replace(f"def {GRAPH}(", f"def {name}(")
    return document(root, renamed) | {"graph": name}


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


ClaimRequest = tuple[str, WorkerClaimRequest, asyncio.Future[WorkerClaimResponse]]


@dataclass
class StandClaims(KoraClient):
    owner: asyncio.Task[None]
    requests: asyncio.Queue[ClaimRequest | None]

    async def claim_worker(
        self, worker_id: str, request: WorkerClaimRequest
    ) -> WorkerClaimResponse:
        if self.owner.done() or self.owner.cancelling():
            raise AgentExecutionRefused()
        response = asyncio.Future[WorkerClaimResponse]()
        self.requests.put_nowait((worker_id, request, response))
        try:
            await asyncio.wait(
                (response, self.owner), return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            self.owner.cancel()
            raise
        if not response.done():
            raise AgentExecutionRefused()
        return response.result()


@asynccontextmanager
async def stand_worker(
    case: TeamCase, supervisor: TeamSupervisor
) -> AsyncGenerator[tuple[TeamWorker, asyncio.Task[None]]]:
    ready = asyncio.Future[TeamWorker]()
    requests = asyncio.Queue[ClaimRequest | None](maxsize=1)

    async def serve_worker() -> None:
        async with case.service.worker(
            case.credential, case.runner.installation, case.runner.worker, supervisor
        ) as worker:
            ready.set_result(worker)
            while (claim := await requests.get()) is not None:
                worker_id, request, response = claim
                response.set_result(
                    await worker.claims.claim_worker(worker_id, request)
                )

    async with asyncio.TaskGroup() as tasks:
        owner = tasks.create_task(serve_worker())
        try:
            worker = await asyncio.shield(ready)
            yield replace(worker, claims=StandClaims(owner, requests)), owner
        finally:
            if not owner.done() and not owner.cancelling():
                requests.put_nowait(None)


@dataclass
class SchedulerTurns:
    idle: asyncio.Event
    resume: asyncio.Event

    async def wait_until_idle(self) -> None:
        async with asyncio.timeout(15):
            progress.mark("await-progress")
            await self.idle.wait()

    async def advance(self) -> None:
        assert self.idle.is_set()
        progress.mark("evaluation-step")
        self.idle.clear()
        self.resume.set()
        await self.idle.wait()


@dataclass
class Pilot:
    case: TeamCase
    worker: TeamWorker
    worker_owner: asyncio.Task[None]
    browser: httpx.AsyncClient
    author: dict[str, str]
    maker: dict[str, str]
    team: TeamRoutes
    settings: ProtectGraph
    root: Path
    mcp: str
    suite: TopicSuite
    rules: EvaluationRules
    name: str

    @property
    def path(self) -> str:
        return f"{BASE}/graphs/{self.name}"

    @asynccontextmanager
    async def scheduler_turns(
        self, *, run_triggers: bool
    ) -> AsyncGenerator[SchedulerTurns]:
        scheduler = self.case.service.scheduler
        assert scheduler is not None
        trigger = scheduler.triggers
        assert trigger is not None
        turns = SchedulerTurns(asyncio.Event(), asyncio.Event())

        async def controlled_tick() -> bool:
            turns.idle.set()
            await turns.resume.wait()
            turns.resume.clear()
            if not run_triggers or scheduler.triggers is not controlled_tick:
                return False
            fired = await trigger()
            assert fired
            return fired

        scheduler.triggers = controlled_tick
        try:
            yield turns
        finally:
            scheduler.triggers = trigger
            turns.resume.set()

    async def submit(
        self, actor: dict[str, str], action: JsonObject
    ) -> EvaluationReceipt:
        response = await self.browser.post(
            self.path + "/evals", headers=actor, json=action
        )
        assert response.status_code == 200, response.text
        return EvaluationReceipt.model_validate_json(response.content)

    async def propose(
        self, source: str = FIRST, key: str = "plan"
    ) -> EvaluationReceipt:
        staged = await self.browser.post(
            self.path + "/candidates",
            json=deployment(self.root, source, self.name) | {"expected_revision": 1},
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
        report, _ = await self.report_with_response(receipt)
        return report

    async def report_with_response(
        self, receipt: EvaluationReceipt
    ) -> tuple[EvaluationReport, httpx.Response]:
        progress.mark("report")
        response = await self.browser.get(
            self.path + "/evals", params={"plan": receipt.plan_id}, headers=self.maker
        )
        assert response.status_code == 200, response.text
        report = Evaluations.model_validate_json(response.content).report
        assert report is not None
        return report, response

    async def start(self, receipt: EvaluationReceipt) -> None:
        await self.submit(self.maker, command(receipt, "confirm"))
        await self.submit(self.author, command(receipt, "start"))

    async def finish(self, receipt: EvaluationReceipt) -> EvaluationReport:
        runner = self.case.service.evaluations
        assert runner is not None
        async with asyncio.timeout(15):
            while True:
                progress.mark("evaluation-step")
                await runner.step()
                progress.mark("read-snapshot")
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
    randomness: Randomness = token_bytes,
    *,
    name: str = GRAPH,
    baseline: str = SOURCE,
    recorded: RecordedTopics | None = None,
) -> AsyncGenerator[Pilot]:
    service = case.service
    async with service.database.transaction() as writer:
        await writer.execute(
            update(directory.membership)
            .where(directory.membership.c.namespace_id == service.namespace_id)
            .values(editor=True, transcripts=True)
        )
    runner = recorded or (replay(case) if service.harness == "codex" else case.runner)
    source = baseline.replace("Harness.CODEX", f"Harness.{service.harness.upper()}")
    async with stand_worker(case, runner) as (worker, owner):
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
                f"{BASE}/graphs/{name}/versions",
                json=deployment(tmp_path, source, name),
                headers=author,
            )
            assert response.status_code == 201, response.text
        async with service.database.read_snapshot() as reader:
            graph_id = (
                await reader.execute(select(graph.c.id).where(graph.c.name == name))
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
            app = await service.application(
                preparer, team, protection=settings, randomness=randomness
            )
            async with (
                lifespan(app),
                httpx.AsyncClient(
                    event_hooks={"response": [check_stage]},
                    transport=httpx.ASGITransport(app=app),
                    base_url=ORIGIN,
                    trust_env=False,
                ) as browser,
            ):
                yield Pilot(
                    case,
                    worker,
                    owner,
                    browser,
                    author,
                    maker,
                    team,
                    settings,
                    tmp_path,
                    mcp.token,
                    suite,
                    rules,
                    name,
                )


@asynccontextmanager
async def connected(
    pilot: Pilot,
    preparer: DeploymentPreparer,
    client: OidcClient,
    *,
    assets: ConsoleAssets | None = None,
    randomness: Randomness = token_bytes,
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
                assets or ConsoleAssets(b"doc", {}),
                case.service.database,
                case.service.clock,
                replace(client, redirect_uri=origin + CALLBACK),
                transport,
            )
            app = await case.service.application(
                preparer, team, protection=pilot.settings, randomness=randomness
            )

            framework = app.application
            assert isinstance(framework, FastAPI)
            schema = framework.openapi()
            route = "/api/v1/namespaces/{ns}/graphs/{graph}/evals"
            experiment = route.removesuffix("evals") + "experiments"
            operations = schema["paths"][experiment]
            assert set(operations) == {"get", "post"}
            assert not uncovered_operations(
                {experiment: operations}, Path("src").resolve()
            )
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
                    event_hooks={"response": [check_stage]},
                    base_url=origin,
                    verify=ssl.create_default_context(cafile=str(tls.authority)),
                ) as browser,
            ):
                yield replace(pilot, browser=browser, team=team), tls.authority
