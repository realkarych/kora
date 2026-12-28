import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from textwrap import dedent
from typing import Literal

import pytest
import pytest_asyncio
from sqlalchemy import select

from kora.api.exchange import COMPONENT, ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import MAX_CAPTURE_BYTES, Capture, captured
from kora.db.connection import Database
from kora.db.tables import node_instance, run
from kora.graph import CompiledGraph, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.agent_workspace import PersonalHarness
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.observability import Level, LoggingSettings
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.agent_artifacts import AgentArtifacts
from kora.standalone.agent_records import AgentRecords
from kora.standalone.personal_exchange import PersonalClient
from kora.standalone.personal_worker import PersonalWorker
from tests.api.deployment_cases import DEFAULT_POLICY, preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import lifespan, storage_dir
from tests.api.test_compare_matches import no_result
from tests.api.test_report_scenario import recorded_service

__all__ = ["preparer", "storage_dir"]

RUN_TIMEOUT_SECONDS = 180
RECORDED_INPUT_TOKENS = 50

HEADER = """from kora.graph import (
    PARAMS, Case, Coalesce, CompareSets, Constant, Copy, Harness, Input, JsonType,
    Merge, MergeMode, PickWinner, Project, Property, Runtime, Schema,
    StructuredOutput, branch, graph, node, optional, select,
)
from kora.policy import TriggerRule
from pydantic import BaseModel

class Ids(BaseModel):
    ids: list[str]

class Conflict(BaseModel):
    id: str
    source: str

class Comparison(BaseModel):
    both: list[str]
    left_only: list[str]
    right_only: list[str]
    conflicts: list[Conflict]

class Change(BaseModel):
    field: str

class Message(BaseModel):
    id: str
    customer_id: str
    language: str

class Batch(BaseModel):
    items: list[Message]

class Score(BaseModel):
    score: int

class Winner(BaseModel):
    winner: str
    score: int

class Note(BaseModel):
    text: str

@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow():
"""


@dataclass
class Scenario:
    path: Path
    client: KoraClient
    database: Database
    delivered: asyncio.Queue[WorkerClaim]
    answers: dict[str, JsonObject]
    prompts: dict[str, JsonObject]
    states: dict[str, str]
    credential: str = field(repr=False)
    harness: Literal["codex", "pi"]
    application: ApiExchange
    run_id: str = ""
    version: str = ""
    number: int = 0

    async def execute(
        self,
        body: str,
        params: JsonObject,
        answers: dict[str, JsonObject],
        *,
        fails: bool = False,
    ) -> JsonObject:
        version = await self.deploy(body)
        return await self.run_version(version, params, answers, fails=fails)

    async def deploy(self, body: str) -> str:
        self.path.write_text(
            HEADER
            + "".join(
                "    " + line + "\n" for line in dedent(body).strip().splitlines()
            )
        )
        compiled = compile_graph(self.path)
        assert isinstance(compiled, CompiledGraph), compiled
        team = check_deployment_document(
            GraphDocument.model_validate(compiled.document),
            DeploymentSelection(self.harness, UNENFORCED, team_agent=True),
            DEFAULT_POLICY,
        )
        assert not team.deployable
        deploy = DeployRequest(
            graph="workflow", ir=OpaqueObject(compiled.document), resources=()
        )
        release = (await self.client.deploy("default", deploy)).response
        return release.graph_version_id

    async def run_version(
        self,
        version: str,
        params: JsonObject,
        answers: dict[str, JsonObject],
        *,
        fails: bool = False,
    ) -> JsonObject:
        self.answers.clear()
        self.answers.update(answers)
        self.prompts.clear()
        self.number += 1
        self.version = version
        request = TriggerRequest(params=OpaqueObject(params), graph_version=version)

        accepted = (
            await self.client.trigger(
                "default", "workflow", request, f"dag-{self.number}"
            )
        ).response
        assert isinstance(accepted, AcceptedRun)
        self.run_id = accepted.run_id
        async with asyncio.timeout(RUN_TIMEOUT_SECONDS):
            status = await self._wait_for_completion()

        if fails:
            assert status == "failed", self.states
            await no_result(self.client, self.run_id)
            return {}
        assert status == "succeeded", self.states
        result = (await self.client.get_run_result("default", self.run_id)).response
        assert (
            result
            == (await self.client.get_run_result("default", self.run_id)).response
        )
        assert result.graph_version_id == version
        assert len(result.usage) == len(self.prompts)
        cost = (await self.client.get_run_cost("default", self.run_id)).response
        expected_tokens = RECORDED_INPUT_TOKENS * len(self.prompts)
        assert cost.token_totals.input_tokens == expected_tokens
        return dict(result.output)

    async def _wait_for_completion(self) -> str | None:
        claims: list[str] = []
        while True:
            claim = await self.delivered.get()
            claims.append(claim.node_path)
            async with self.database.read_transaction() as reader:
                status = await reader.scalar(
                    select(run.c.status).where(run.c.id == claim.run_id)
                )
                if status == "running":
                    continue
                nodes = select(
                    node_instance.c.node_path,
                    node_instance.c.status,
                    node_instance.c.attempt_count,
                ).where(node_instance.c.run_id == claim.run_id)
                rows = (await reader.execute(nodes)).all()
            break

        assert len(set(claims)) == len(claims)
        assert all(row.attempt_count == 0 for row in rows if row.status == "skipped")
        self.states = {row.node_path: row.status for row in rows}
        return status


@pytest.fixture
def api_capture() -> Generator[Capture, None, None]:
    with captured(
        COMPONENT,
        LoggingSettings(level=Level.DEBUG),
        "dag-test",
        SystemClock().now,
        max_bytes=8 * MAX_CAPTURE_BYTES,
    ) as capture:
        yield capture


@pytest_asyncio.fixture
async def scenario(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> AsyncGenerator[Scenario, None]:
    async with running_scenario(storage_dir, api_capture, preparer) as active:
        yield active


@asynccontextmanager
async def running_scenario(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    *,
    records: type[AgentRecords] = AgentRecords,
    codex_frames: bytes | None = None,
    storage: type[AgentArtifacts] = AgentArtifacts,
    slots: int = 1,
    additional_agents: dict[PersonalHarness, Path] | None = None,
    harness: Literal["codex", "pi"] = "codex",
    before_execute: Callable[[WorkerClaim], Awaitable[None]] | None = None,
) -> AsyncGenerator[Scenario, None]:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    database = Database(settings, observe_sqlite_serving=True)
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    answers: dict[str, JsonObject] = {}
    prompts: dict[str, JsonObject] = {}

    def reply(prompt: str) -> tuple[str, None]:
        name = prompt.splitlines()[0]
        prompts[name] = json.loads(prompt.split("Input data (JSON)\n")[1])
        return json.dumps(answers[name]), None

    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        reply,
        [],
        delivered,
        codex_frames=codex_frames,
        slots=slots,
        additional_agents=additional_agents,
        harness=harness,
    )
    service.records = records(
        database, storage(service.root / "artifacts"), clock, service.identifiers
    )
    if before_execute is not None:
        inner = service.worker_type

        class GatedWorker(PersonalWorker):
            capacity = inner.capacity
            turn = inner.turn
            pi_turn = inner.pi_turn

            async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
                await before_execute(claim)
                delegate = inner(
                    self.executable,
                    self.registry,
                    self.installation,
                    self.registration,
                    self.channel,
                    self.clock,
                    self.stop,
                    self.recovery,
                )
                await delegate.execute(client, claim)

        service.worker_type = GatedWorker
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            await service.recover()
            async with running_worker(service):
                yield Scenario(
                    storage_dir / "graph.py",
                    client,
                    database,
                    delivered,
                    answers,
                    prompts,
                    {},
                    issued.cli_credential,
                    harness,
                    app,
                )
    finally:
        await database.close_sqlite_serving()
