import asyncio
import json
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy import select

from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture, captured
from kora.db.connection import Database
from kora.db.tables import attempt, node_instance, run, worker
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.observability import LoggingSettings
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_repositories import PersonalRepositories
from tests.api.personal_mcp import running_worker
from tests.api.support import lifespan
from tests.api.test_report_scenario import RecordedPair, recorded_service
from tests.support.ci_progress import progress
from tests.support.observability import run_python

LOOP = """from kora.graph import (
    FAIL_ATTEMPT, PARAMS, Copy, Export, Harness, Input, Project, Runtime,
    branch, graph, node, subgraph,
)
from kora.policy import Retry
from pydantic import BaseModel


class Note(BaseModel):
    text: str


class Check(BaseModel):
    ok: bool


@subgraph
def refine_body():
    seed = node.agent(
        "seed",
        harness=Harness.CODEX,
        prompt="seed",
        inputs=[Input("data", PARAMS)],
        output_schema=Note,
        attempt_invariant=True,
    )
    draft = node.agent(
        "draft",
        harness=Harness.CODEX,
        prompt="draft",
        inputs=[Input("seed", seed.summary)],
        output_schema=Note,
    )
    check = node.agent(
        "check",
        harness=Harness.CODEX,
        prompt="check",
        inputs=[Input("draft", draft.summary)],
        output_schema=Check,
    )
    accept = node.transform(
        "accept",
        inputs=[Input("note", draft.summary)],
        op=Project([Copy("text", "note.text")]),
        output_schema=Note,
    )
    branch(
        "gate",
        inputs=[Input("check", check.summary)],
        when="inputs.check.ok",
        then=accept,
        otherwise=FAIL_ATTEMPT,
    )
    return Export("result", accept.output)


@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow():
    refined = node.subgraph("refine", body=refine_body, max_attempts=2)
    publish = node.agent(
        "publish",
        harness=Harness.CODEX,
        prompt="publish",
        inputs=[Input("note", refined.result)],
        output_schema=Note,
    )
"""

RETRY = """from kora.graph import (
    FAIL_ATTEMPT, PARAMS, Copy, Harness, Input, Project, Runtime,
    branch, graph, node,
)
from kora.policy import Retry, RetryOn
from pydantic import BaseModel


class Note(BaseModel):
    text: str


class Group(BaseModel):
    first: str
    second: str
    third: str


@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow():
    split = node.transform(
        "split",
        inputs=[Input("x", PARAMS)],
        op=Project([Copy("text", "x.text")]),
        output_schema=Note,
    )
    a = node.agent(
        "a", harness=Harness.CODEX, prompt="a",
        inputs=[Input("x", split.output)], output_schema=Note,
    )
    b = node.agent(
        "b",
        harness=Harness.CODEX,
        prompt="b",
        inputs=[Input("x", split.output)],
        output_schema=Note,
        retry=Retry(max_attempts=2),
    )
    c = node.agent(
        "c", harness=Harness.CODEX, prompt="c",
        inputs=[Input("x", split.output)], output_schema=Note,
    )
    merge = node.transform(
        "merge",
        inputs=[Input("a", a.summary), Input("b", b.summary), Input("c", c.summary)],
        op=Project([
            Copy("first", "a.text"),
            Copy("second", "b.text"),
            Copy("third", "c.text"),
        ]),
        output_schema=Group,
    )
    publish = node.agent(
        "publish",
        harness=Harness.CODEX,
        prompt="publish",
        inputs=[Input("group", merge.output)],
        output_schema=Note,
    )
    review = node.agent(
        "review",
        harness=Harness.CODEX,
        prompt="review",
        inputs=[Input("group", merge.output)],
        output_schema=Note,
    )
    branch(
        "gate",
        inputs=[Input("group", merge.output)],
        when='inputs.group.second == "B"',
        then=publish,
        otherwise=review,
    )
"""


SINGLE_RETRY = (
    RETRY.split("    split =")[0]
    + """
    b = node.agent(
        "b", harness=Harness.CODEX, prompt="b", inputs=[Input("data", PARAMS)],
        output_schema=Note, retry=Retry(max_attempts=2),
    )
"""
)


COMMAND = (
    RETRY.split("    a =")[0]
    .replace("node.transform(", "node.command(")
    .replace("x.text", "x.missing")
    .replace(
        "output_schema=Note,",
        "output_schema=Note, retry=Retry(max_attempts=3, "
        "retry_on=[RetryOn.COMMAND_FAILED, RetryOn.ARTIFACT_INVALID]),",
    )
)


@dataclass
class Workflow:
    root: Path
    capture: Capture
    preparer: DeploymentPreparer
    answers: dict[str, list[JsonObject]]
    turns: list[str] = field(default_factory=list[str])
    claims: list[WorkerClaim] = field(default_factory=list[WorkerClaim])
    delivered: asyncio.Queue[str] = field(default_factory=asyncio.Queue[str])
    credential: str = field(default="", repr=False)
    mcp_credential: str = field(default="", repr=False)
    application: ApiExchange = field(init=False, repr=False)
    run_id: str = ""
    barrier: tuple[str, int] | None = None
    blocked: str = ""
    slots: int = 1
    harness: Literal["codex", "pi", "claude"] = "codex"

    def answer(self, prompt: str) -> tuple[str, tuple[str, int] | None]:
        name = prompt.splitlines()[0]
        response = json.dumps(self.answers[name].pop(0))
        blocked = self.blocked == name and not self.answers[name]
        return response, self.barrier if blocked else None

    @asynccontextmanager
    async def serve(
        self,
        source: str = "",
        *,
        stop_after: str = "",
        until_polled: str = "",
        pause_at: str = "",
        until_swept: bool = False,
        pair: RecordedPair | None = None,
        frames: bytes | None = None,
        projects: PersonalRepositories | None = None,
        edit: Callable[[AgentWorkspace], None] | None = None,
    ) -> AsyncGenerator[tuple[KoraClient, Database], None]:
        if not source:
            restarted = await asyncio.to_thread(
                run_python,
                [
                    "-m",
                    "tests.api.personal_wave2_support",
                    str(self.root),
                    self.run_id,
                    json.dumps(self.answers),
                    self.harness,
                    until_polled,
                    json.dumps(until_swept),
                ],
                {},
            )
            assert restarted.code == 0, restarted.stderr
            turns, claims = json.loads(restarted.stdout)
            self.turns.extend(turns)
            self.claims.extend(WorkerClaim.model_validate(item) for item in claims)
        clock = SystemClock()
        settings, exists = prepare_directory(self.root)
        issued = await prepare_database(settings, exists, clock)
        if issued.cli_credential:
            self.credential = issued.cli_credential
            assert issued.mcp_credential is not None
            self.mcp_credential = issued.mcp_credential
        database = Database(settings, observe_sqlite_serving=True)
        progress.mark("database-ready")

        async def completed(claim: WorkerClaim) -> None:
            self.claims.append(claim)
            if claim.node_path == stop_after:
                service.stop()
            self.delivered.put_nowait(claim.node_path)

        def answer(prompt: str) -> tuple[str, tuple[str, int] | None]:
            if pause_at and prompt.splitlines()[0] == pause_at:
                service.scheduler.stop()
            return self.answer(prompt)

        service = recorded_service(
            self.root,
            database,
            clock,
            self.capture,
            answer,
            self.turns,
            asyncio.Queue(),
            completed,
            harness=self.harness,
            slots=self.slots,
            pair=pair,
            codex_frames=frames if self.harness == "codex" else None,
            pi_frames=frames if self.harness == "pi" else None,
            projects=projects,
            edit=edit,
        )
        app = service.application(self.preparer)
        self.application = app
        try:
            async with (
                lifespan(app),
                KoraClient("http://127.0.0.1", self.credential, asgi_app=app) as client,
            ):
                await service.recover()
                if source:
                    path = self.root / "graph.py"
                    path.write_text(source)
                    compiled = compile_graph(path)
                    assert isinstance(compiled, CompiledGraph), compiled
                    release = (
                        await client.deploy(
                            "default",
                            DeployRequest(
                                graph="workflow",
                                ir=OpaqueObject(compiled.document),
                                resources=(),
                            ),
                        )
                    ).response
                    request = TriggerRequest(
                        params=OpaqueObject({"text": "input"}),
                        graph_version=release.graph_version_id,
                    )
                    accepted = (
                        await client.trigger("default", "workflow", request, "wave2")
                    ).response
                    assert isinstance(accepted, AcceptedRun)
                    self.run_id = accepted.run_id
                if not source:
                    yield client, database
                    return
                async with asyncio.timeout(90), running_worker(service):
                    try:
                        yield client, database
                    finally:
                        progress.mark("worker-stop")
        finally:
            progress.mark("database-close")
            await database.close_sqlite_serving()

    async def until(self, path: str) -> None:
        while await self.delivered.get() != path:
            continue

    async def finished(self, database: Database) -> dict[str, tuple[str, int]]:
        while True:
            async with database.read_transaction() as reader:
                status = await reader.scalar(
                    select(run.c.status).where(run.c.id == self.run_id[4:])
                )
                if status in ("succeeded", "failed", "cancelled"):
                    nodes = await reader.execute(
                        select(
                            node_instance.c.node_path,
                            node_instance.c.status,
                            node_instance.c.attempt_count,
                        ).where(node_instance.c.run_id == self.run_id[4:])
                    )
                    active = await reader.scalar(
                        select(attempt.c.id)
                        .join(node_instance)
                        .where(
                            node_instance.c.run_id == self.run_id[4:],
                            (
                                attempt.c.status.not_in(
                                    ("succeeded", "failed", "cancelled")
                                )
                            )
                            | attempt.c.recovery_required,
                        )
                    )
                    if active is None:
                        return {
                            row.node_path: (row.status, row.attempt_count)
                            for row in nodes
                        }
            await asyncio.sleep(0.1)

    async def conflict(self, client: KoraClient) -> JsonObject:
        with pytest.raises(ApiError) as error:
            await client.get_run_result("default", self.run_id)
        assert error.value.status == 409
        assert error.value.code == "API002"
        response = error.value.body["error"]
        assert isinstance(response, dict)
        details = response["details"]
        assert isinstance(details, dict)
        return details


async def resume(
    root: Path,
    run_id: str,
    answers: dict[str, list[JsonObject]],
    harness: str,
    until_polled: str,
    until_swept: bool,
) -> None:
    assert harness in ("codex", "pi", "claude")
    clock = SystemClock()
    settings, exists = prepare_directory(root)
    assert exists
    database = Database(settings, observe_sqlite_serving=True)
    work = root / "resume"
    work.mkdir(mode=0o700)
    with captured("api", LoggingSettings(), "wave2", clock.now) as capture:
        turns: list[str] = []
        delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()

        def answer(prompt: str) -> tuple[str, None]:
            return json.dumps(answers[prompt.splitlines()[0]].pop(0)), None

        service = recorded_service(
            work, database, clock, capture, answer, turns, delivered, harness=harness
        )
        sweeps = 0

        async def observe() -> bool:
            nonlocal sweeps
            sweeps += 1
            return False

        if until_swept:
            service.scheduler.triggers = observe
        try:
            await service.recover()
            async with running_worker(service), asyncio.timeout(60):
                while not until_swept or sweeps < 3:
                    async with database.read_transaction() as reader:
                        if until_polled and await reader.scalar(
                            select(worker.c.id).where(
                                worker.c.claim_cursor == until_polled
                            )
                        ):
                            break
                        status = await reader.scalar(
                            select(run.c.status).where(run.c.id == run_id[4:])
                        )
                    if status in ("succeeded", "failed", "cancelled"):
                        break
                    await asyncio.sleep(0.1)
        finally:
            await database.close_sqlite_serving()
    sys.stdout.write(
        json.dumps(
            [
                turns,
                [
                    delivered.get_nowait().model_dump(mode="json")
                    for _ in range(delivered.qsize())
                ],
            ]
        )
    )


if __name__ == "__main__":
    asyncio.run(
        resume(
            Path(sys.argv[1]),
            sys.argv[2],
            json.loads(sys.argv[3]),
            sys.argv[4],
            sys.argv[5],
            sys.argv[6] == "true",
        )
    )
