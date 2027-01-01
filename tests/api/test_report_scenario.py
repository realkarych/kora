import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import (
    artifact_version,
    attempt,
    event,
    node_instance,
    run,
    run_inputs,
    usage_record,
)
from kora.graph import CompiledGraph, compile_graph
from kora.ir.agent_workspace import DEFAULT_OPTIONS, HarnessOptions, PersonalHarness
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.attempt_trace import AttemptTraceTurnsResponse
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.schedules import ScheduleCommand
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.claude.personal import run_gated_claude_turn
from kora.plugins.harness.claude.personal_stream import ClaudeUsageSink
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn
from kora.plugins.harness.codex.personal import PersonalClosure, run_gated_chatgpt_turn
from kora.plugins.harness.codex.personal_result import PersonalUsageSink, source_digest
from kora.plugins.harness.pi.personal import PiUsageSink, run_gated_pi_turn
from kora.plugins.harness.pi.personal_stream import MODEL as PI_MODEL
from kora.plugins.harness.workspace import AgentWorkspace
from kora.plugins.storage.content_files import content_path
from kora.protocols.harness import EventSink, SessionResult
from kora.protocols.storage_models import ContentRef
from kora.protocols.time import SystemClock
from kora.runner.identity import IdentityObservation
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_exchange import PersonalClient
from kora.standalone.personal_repositories import PersonalRepositories
from kora.standalone.personal_service import PersonalService
from kora.standalone.personal_worker import PersonalWorker
from tests.api.deployment_cases import preparer
from tests.api.run_read_support import VIEWER_CREDENTIAL, token
from tests.api.support import api_capture, lifespan, storage_dir
from tests.cli.process import kora
from tests.cli.test_compile_command import compile_json
from tests.client.support import running_app
from tests.mcp.session import start as start_mcp
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.harness.claude.personal_peer import claude_peer
from tests.plugins.harness.codex.test_personal import SERVER, server
from tests.plugins.harness.pi.personal_peer import pi_peer
from tests.plugins.harness.test_coding_media import JPEG_FRAME
from tests.support.ci_progress import progress

__all__ = ["api_capture", "preparer", "storage_dir"]


class RecordedPairStopped(AssertionError):
    pass


class RecordedPair:
    def __init__(self) -> None:
        self.claimed = asyncio.Barrier(2)
        self.first_claim = asyncio.Event()
        self.first_turn = asyncio.Event()

    async def join(self, stop: asyncio.Event) -> None:
        async def rendezvous() -> None:
            if self.claimed.n_waiting:
                self.first_turn.clear()
            self.first_claim.set()
            if await self.claimed.wait() == 1:
                await self.first_turn.wait()

        async with asyncio.TaskGroup() as tasks:
            ready = tasks.create_task(rendezvous())
            stopping = tasks.create_task(stop.wait())
            _, pending = await asyncio.wait(
                (ready, stopping), return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
        if stop.is_set():
            raise RecordedPairStopped("Recorded agent pairing interrupted by shutdown")


def recorded_service(
    storage_dir: Path,
    database: Database,
    clock: SystemClock,
    api_capture: Capture,
    answers: list[str] | Callable[[str], tuple[str, tuple[str, int] | None]],
    turns: list[str],
    delivered: asyncio.Queue[WorkerClaim],
    after: Callable[[WorkerClaim], Awaitable[None]] | None = None,
    *,
    harness: Literal["codex", "pi", "claude"] = "codex",
    slots: int = 1,
    interrupt: bool = False,
    pair: RecordedPair | None = None,
    codex_frames: bytes | None = None,
    codex_script: str = SERVER,
    pi_frames: bytes | None = None,
    pi_advertise_tools: bool | None = None,
    pi_reported_model: str | None = None,
    projects: PersonalRepositories | None = None,
    additional_agents: dict[PersonalHarness, Path] | None = None,
    edit: Callable[[AgentWorkspace], None] | None = None,
    environment: Mapping[str, str] = os.environ,
) -> PersonalService:
    agents = RecordedPair() if pair is None else pair

    def next_turn(prompt: str) -> tuple[Path, str, tuple[str, int] | None]:
        index = len(turns)
        turns.append(prompt)
        agents.first_turn.set()
        root = storage_dir / f"turn-{index}"
        root.mkdir(mode=0o700)
        answer, barrier = (
            answers(prompt) if callable(answers) else (answers[index], None)
        )
        return root, answer, barrier

    async def recorded_turn(
        *,
        executable: Path,
        prompt: str,
        output_schema: JsonObject,
        sink: EventSink,
        deadline: float,
        stop: asyncio.Event,
        closure: PersonalClosure | None = None,
        worktree: AgentWorkspace | None = None,
        options: HarnessOptions = DEFAULT_OPTIONS,
        search_path: str = "/usr/bin:/bin",
    ) -> ChatGPTTurn:
        assert executable == (
            storage_dir / "unused"
            if harness == "codex"
            else (additional_agents or {})["codex"]
        )
        if worktree is not None:
            assert edit is not None
            edit(worktree)
        root, answer, barrier = next_turn(prompt)
        home, workspace = root / "home", root / "workspace"
        home.mkdir()
        video = worktree.video if worktree else None
        images = worktree.images if worktree and video else ()
        gate = server(
            root,
            home,
            workspace,
            "interrupt" if interrupt else "complete",
            prompt=prompt,
            schema=output_schema,
            answer=answer,
            answer_frames=codex_frames,
            images=images,
            barrier=barrier,
            script=codex_script,
            isolated=options.tools is False,
        )
        return await run_gated_chatgpt_turn(
            gate,
            no_tools=options.tools is False,
            home=home,
            workspace=AgentWorkspace(
                workspace,
                images,
                (),
                "/usr/bin:/bin",
                worktree.mcp if worktree and video else False,
                video=video,
            ),
            scratch=root / "scratch",
            prompt=prompt,
            output_schema=output_schema,
            sink=sink,
            deadline=deadline,
            stop=stop,
            closure=closure,
        )

    async def recorded_pi_turn(
        *,
        executable: Path,
        prompt: str,
        output_schema: JsonObject,
        sink: PersonalUsageSink,
        deadline: float,
        stop: asyncio.Event,
        closure: PersonalClosure | None = None,
        worktree: AgentWorkspace | None = None,
        options: HarnessOptions = DEFAULT_OPTIONS,
        search_path: str = "/usr/bin:/bin",
    ) -> SessionResult:
        assert executable == (
            storage_dir / "unused"
            if harness == "pi"
            else (additional_agents or {})["pi"]
        )
        if worktree is not None:
            assert edit is not None
            edit(worktree)
        assert isinstance(sink, PiUsageSink)
        root, answer, barrier = next_turn(prompt)
        assert barrier is None
        assert not interrupt
        video = worktree.video if worktree else None
        images = worktree.images if worktree and video else ()
        gate = pi_peer(
            root,
            prompt=prompt,
            schema=output_schema,
            answer=answer,
            frames=pi_frames,
            options=options,
            images=images,
            video=video,
            advertise_tools=pi_advertise_tools,
            reported_model=pi_reported_model,
        )
        return await run_gated_pi_turn(
            gate,
            prompt=prompt,
            output_schema=output_schema,
            sink=sink,
            deadline=deadline,
            stop=stop,
            closure=closure,
            restricted_model=(
                options.model
                if options.tools is False and isinstance(options.model, str)
                else None
            ),
            images=len(images),
            video=video,
        )

    async def recorded_claude_turn(
        *,
        executable: Path,
        prompt: str,
        output_schema: JsonObject,
        sink: PersonalUsageSink,
        deadline: float,
        stop: asyncio.Event,
        closure: PersonalClosure | None = None,
        worktree: AgentWorkspace | None = None,
        options: HarnessOptions = DEFAULT_OPTIONS,
        search_path: str = "/usr/bin:/bin",
    ) -> SessionResult:
        assert executable == (
            storage_dir / "unused"
            if harness == "claude"
            else (additional_agents or {})["claude"]
        )
        assert isinstance(sink, ClaudeUsageSink)
        root, answer, barrier = next_turn(prompt)
        assert (barrier is None and not interrupt) or (
            interrupt and barrier is not None and barrier[1] == 1
        )
        if worktree is not None:
            assert edit is not None
            edit(worktree)
        workspace = worktree or AgentWorkspace.scratch(
            root.resolve() / "workspace", search_path
        )
        gate = claude_peer(
            root,
            workspace,
            prompt=prompt,
            schema=output_schema,
            answer=answer,
            mode="block" if interrupt else "complete",
            started=Path(barrier[0]) if barrier else None,
        )
        return await run_gated_claude_turn(
            gate,
            workspace=workspace,
            prompt=prompt,
            output_schema=output_schema,
            sink=sink,
            deadline=deadline,
            stop=stop,
            closure=closure,
        )

    class RecordedWorker(PersonalWorker):
        capacity = slots
        turn = staticmethod(recorded_turn)
        pi_turn = staticmethod(recorded_pi_turn)
        claude_turn = staticmethod(recorded_claude_turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            if slots == 2 and claim.execution_context.kind == "agent":
                progress.mark("claim")
                await agents.join(self.stop)
                progress.mark("execute")
            await super().execute(client, claim)
            if after is not None:
                await after(claim)
            delivered.put_nowait(claim)

    class RecordedService(PersonalService):
        worker_type = RecordedWorker

        def process_identity(self) -> IdentityObservation:
            actual = super().process_identity()
            assert actual.process is not None
            leader = actual.process.identity.model_copy(update={"leads_group": True})
            return replace(actual, process=replace(actual.process, identity=leader))

    return RecordedService(
        database,
        storage_dir / "unused",
        clock,
        api_capture.diagnostics,
        harness=harness,
        repositories=projects,
        environment=environment,
        additional_agents=additional_agents,
    )


async def _check_previews(
    origin: str,
    credential: str,
    mcp_credential: str,
    expected: dict[str, object],
    *,
    redacted: bool,
) -> None:
    env = {"KORA_URL": origin, "KORA_TOKEN": credential, "KORA_NAMESPACE": "default"}
    session = await start_mcp(
        {"KORA_URL": origin, "KORA_MCP_TOKEN": mcp_credential}, "operating"
    )
    try:
        async with KoraClient(origin, credential) as client:
            for artifact_id, value in expected.items():
                detail = await client.get_artifact("default", artifact_id)
                cli = await kora(["artifact", artifact_id, "--json"], env)
                reply = await session.request(
                    "tools/call",
                    {
                        "name": "kora_artifact",
                        "arguments": {
                            "namespace": "default",
                            "artifact_id": artifact_id,
                        },
                    },
                )

                result = reply["result"]
                assert isinstance(result, dict)
                assert cli.code == 0
                assert (
                    json.loads(cli.stdout)
                    == detail.document
                    == result["structuredContent"]
                )
                assert detail.response.preview_redacted is redacted
                assert detail.response.preview_truncated is False
                assert detail.response.preview_source == (
                    None if redacted else "inline"
                )
                assert detail.response.preview == (None if redacted else value)
    finally:
        code, _ = await session.close()
    assert code == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi"])
async def test_weekly_report_runs_the_command_and_returns_only_final_results(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "pi"],
) -> None:
    friday = datetime(2026, 12, 18, 6, tzinfo=UTC)
    clock = AuthorityClock(friday - timedelta(minutes=1))
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    assert issued.mcp_credential is not None
    source = Path("examples/weekly-report/graph.py").resolve()
    if harness == "pi":
        graph = source.read_text(encoding="utf-8")
        source = tmp_path / "graph.py"
        source.write_text(
            graph.replace("harness=Harness.CODEX", "harness=Harness.PI"),
            encoding="utf-8",
        )
    compiled = await compile_json(source)
    assert compiled.code == 0
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    deploy = DeployRequest(graph="weekly_report", ir=OpaqueObject(ir), resources=())

    def batch(customer: str) -> OpaqueObject:
        return OpaqueObject(
            {
                "messages": [
                    {"id": "M1", "customer_id": "C1", "text": "Late delivery"},
                    {"id": "M2", "customer_id": customer, "text": "Missing parcel"},
                    {"id": "M3", "customer_id": "C1", "text": "Wrong price"},
                    {"id": "M4", "customer_id": "C1", "text": "Refund overdue"},
                ]
            }
        )

    params = batch("C2")
    groups = [
        [
            {"topic": "billing", "message_ids": ["M4", "M3"]},
            {"topic": "delivery", "message_ids": ["M2", "M1"]},
        ],
        [{"topic": "billing", "message_ids": ["M4", "M3", "M2", "M1"]}],
        [
            {"topic": "billing", "message_ids": ["M3", "M4"]},
            {"topic": "delivery", "message_ids": ["M1", "M5"]},
        ],
        [{"topic": "delivery", "message_ids": ["M1", "M2", "M3", "M4"]}],
        [{"topic": "delivery", "message_ids": ["M1", "M2", "M3", "M4"]}],
        [{"topic": "unknown", "message_ids": ["M1", "M2", "M3", "M4"]}],
    ]
    answers = [json.dumps({"groups": answer}) for answer in groups]
    expected = [
        {
            "topics": [
                {"topic": "delivery", "customers": 2, "message_ids": ["M1", "M2"]},
                {"topic": "billing", "customers": 1, "message_ids": ["M3", "M4"]},
            ]
        },
        {
            "topics": [
                {
                    "topic": "billing",
                    "customers": 1,
                    "message_ids": ["M1", "M2", "M3", "M4"],
                }
            ]
        },
    ]
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []

    async def corrupt(claim: WorkerClaim) -> None:
        if claim.execution_context.kind == "agent" and len(turns) == 4:
            async with database.transaction() as writer:
                await writer.execute(
                    update(run_inputs)
                    .where(run_inputs.c.run_id == claim.run_id)
                    .values(params=canonical_bytes(batch("C1")))
                )
        if claim.execution_context.kind == "agent" and len(turns) == 5:
            async with database.read_transaction() as reader:
                stored = await reader.scalar(
                    select(artifact_version.c.storage_ref).where(
                        artifact_version.c.attempt_id == claim.attempt_id,
                        artifact_version.c.output_name == "summary",
                    )
                )
            assert isinstance(stored, str)
            ref = ContentRef.model_validate_json(stored)
            (service.root / "artifacts").joinpath(*content_path(ref.address)).unlink()

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        answers,
        turns,
        delivered,
        corrupt,
        harness=harness,
    )
    app = service.application(preparer)
    runs: list[str] = []
    ranks: list[str] = []
    statuses: list[dict[str, str]] = []
    try:
        async with (
            running_app(app) as origin,
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            await service.recover()
            published = await operator.deploy("default", deploy)
            [entry] = (await operator.list_launchable_graphs("default")).response.items
            card = (
                await operator.get_launchable_graph("default", entry.graph)
            ).response
            version = card.graph_version_id
            assert (
                version == entry.graph_version_id == published.response.graph_version_id
            )
            assert card.params_schema["required"] == ["messages"]
            duplicate: JsonObject = {
                "id": "M1",
                "customer_id": "C1",
                "text": "delivery",
            }
            for pos, invalid in enumerate(
                (
                    OpaqueObject({}),
                    OpaqueObject({"messages": [duplicate, duplicate]}),
                    OpaqueObject({**params, "private": "not permitted"}),
                    OpaqueObject({"messages": [{**duplicate, "id": "invalid id"}]}),
                )
            ):
                with pytest.raises(ApiError) as refused:
                    await operator.trigger(
                        "default",
                        "weekly_report",
                        TriggerRequest(params=invalid, graph_version=version),
                        f"bad-params-{pos}",
                    )
                assert refused.value.status == 422
                field, rule, expectation = [
                    ("params.messages", "required", "required field"),
                    (
                        "params.messages[1].id",
                        "duplicate_message_id",
                        "unique identifier",
                    ),
                    ("params", "additionalProperties", "no additional properties"),
                    ("params.messages[0].id", "invalid_id", "identifier"),
                ][pos]
                assert json.loads(refused.value.content)["error"]["details"] == {
                    "field_path": field,
                    "rule": rule,
                    "expected": expectation,
                }
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    for index in range(len(answers)):
                        start = await operator.trigger(
                            "default",
                            "weekly_report",
                            TriggerRequest(
                                params=batch("C1") if index == 1 else params,
                                graph_version=version,
                            ),
                            f"report-{index}",
                        )
                        accepted = start.response
                        assert isinstance(accepted, AcceptedRun)
                        runs.append(accepted.run_id)
                        agent = await asyncio.wait_for(delivered.get(), 40)
                        assert agent.node_path == "triage"
                        assert agent.resolved_config["harness"] == harness
                        assert "run_" + agent.run_id == accepted.run_id
                        if index < len(answers) - 1:
                            command = await asyncio.wait_for(delivered.get(), 40)
                            assert command.node_path == "rank"
                            assert command.run_id == agent.run_id
                            ranks.append(command.attempt_id)
                    weekly = ScheduleCommand(
                        action="set",
                        namespace="default",
                        graph="weekly_report",
                        graph_version=version,
                        cron="0 9 * * FRI",
                        timezone="Europe/Moscow",
                        params=params,
                    )
                    scheduled = await operator.schedule(weekly)
                    assert scheduled.response.items[0].next_fire_at == friday
                    answers.append(answers[0])
                    clock.moment = friday
                    triage = await asyncio.wait_for(delivered.get(), 40)
                    rank = await asyncio.wait_for(delivered.get(), 40)
                    shown = await operator.schedule(
                        ScheduleCommand(
                            action="show", namespace="default", graph="weekly_report"
                        )
                    )
                    last = shown.response.items[0].last
                    assert last is not None
                    assert last.run_id is not None
                    assert triage.run_id == rank.run_id == last.run_id[4:]
                    report = await operator.get_run_result("default", last.run_id)
                    assert report.response.output == expected[0]
                    assert report.response.graph_version_id == version
                finally:
                    service.stop()

            previews: dict[str, object] = {}
            for index, run_id in enumerate(runs):
                async with database.read_transaction() as connection:
                    statuses.append(
                        {
                            row.node_path: row.status
                            for row in await connection.execute(
                                select(
                                    node_instance.c.node_path, node_instance.c.status
                                ).where(node_instance.c.run_id == run_id[4:])
                            )
                        }
                    )
                    status = await connection.scalar(
                        select(run.c.status).where(run.c.id == run_id[4:])
                    )
                artifacts = (
                    await operator.list_run_artifacts("default", run_id)
                ).response.items
                by_name = {item.output_name: item for item in artifacts}
                if index in (0, 2):
                    previews[by_name["summary"].id] = {"groups": groups[index]}
                if index == 0:
                    previews[by_name["report"].id] = expected[index]
                    for name in ("session", "result"):
                        detail = await operator.get_artifact(
                            "default", by_name[name].id
                        )
                        assert detail.response.preview_source is None
                        assert detail.response.preview is None
                        assert detail.response.preview_truncated is False
                        assert detail.response.preview_redacted is False
                if index >= len(expected):
                    assert status == "failed"
                    with pytest.raises(ApiError) as failure:
                        await operator.get_run_result("default", run_id)
                    assert failure.value.status == 409
                    if index == 2:
                        page = (
                            await operator.list_run_events("default", run_id)
                        ).response
                        failures = [
                            item for item in page.items if item.kind.endswith(".failed")
                        ]
                        assert [item.kind for item in failures] == [
                            "run.failed",
                            "node.failed",
                            "attempt.failed",
                        ]
                        assert {item.reason for item in failures} == {
                            "unknown_message_id"
                        }
                    continue
                assert status == "succeeded"
                result = (await operator.get_run_result("default", run_id)).response
                assert result.run_id == run_id
                assert result.graph_version_id == version
                assert result.node_path == "rank"
                assert result.attempt_id == "att_" + ranks[index]
                assert result.output == expected[index]
                (usage,) = result.usage
                assert usage.billing_class == "subscription"
                assert usage.model == (PI_MODEL if harness == "pi" else "fixture")
                assert (
                    usage.input_tokens,
                    usage.cached_input_tokens,
                    usage.cache_creation_tokens,
                    usage.output_tokens,
                    usage.reasoning_tokens,
                ) == (50, 20, 30, 10, 0 if harness == "pi" else 4)
                assert result.usage_coverage.completeness == "partial"
                assert not usage.source
                assert set(by_name) == {"summary", "session", "report", "result"}
                upstream = (
                    await operator.get_artifact_lineage(
                        "default", by_name["report"].id, direction="upstream"
                    )
                ).response.items
                downstream = (
                    await operator.get_artifact_lineage(
                        "default", by_name["summary"].id, direction="downstream"
                    )
                ).response.items
                assert [
                    (edge.input_name, edge.relation, edge.consumed_artifact_version_id)
                    for edge in upstream
                ] == [("groups", "consumed", by_name["summary"].id)]
                assert [
                    (edge.input_name, edge.relation, edge.artifact_version_id)
                    for edge in downstream
                ] == [("groups", "consumed", by_name["report"].id)]

            await token(database, triage.namespace_id, transcripts=False)
            await _check_previews(
                origin,
                issued.cli_credential,
                issued.mcp_credential,
                previews,
                redacted=False,
            )
            await _check_previews(
                origin, VIEWER_CREDENTIAL, VIEWER_CREDENTIAL, previews, redacted=True
            )

            async with database.transaction() as writer:
                other = await writer.scalar(
                    select(attempt.c.input_bindings).where(attempt.c.id == ranks[1])
                )
                assert isinstance(other, str)
                await writer.execute(
                    update(attempt)
                    .where(attempt.c.id == ranks[0])
                    .values(input_bindings=other)
                )

            with pytest.raises(ApiError) as mixed:
                await operator.get_run_result("default", runs[0])
            intact = await operator.get_run_result("default", runs[1])

            assert mixed.value.status == 503
            assert intact.response.output == expected[1]
    finally:
        await database.close_sqlite_serving()

    assert delivered.empty()
    assert len(turns) == len(answers)
    assert statuses == [
        {"triage": "succeeded", "rank": "succeeded"},
        {"triage": "succeeded", "rank": "succeeded"},
        {"triage": "succeeded", "rank": "failed"},
        {"triage": "succeeded", "rank": "failed"},
        {"triage": "succeeded", "rank": "failed"},
        {"triage": "failed", "rank": "upstream_failed"},
    ]


@pytest.mark.asyncio
async def test_typed_branch_runs_only_the_selected_check_and_preserves_usage(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    compiled = await compile_json(Path("examples/match-request/graph.py").resolve())
    assert compiled.code == 0
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    deploy = DeployRequest(graph="match_request", ir=OpaqueObject(ir), resources=())
    answers = ['{"ids":["A"]}', '{"ids":["B","A"]}', '{"ids":["X"]}', '{"ids":[1]}']
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir, database, clock, api_capture, answers, turns, delivered
    )
    app = service.application(preparer)
    runs: list[str] = []
    commands: list[WorkerClaim] = []
    items: JsonObject = {
        "items": [
            {"id": "A", "text": "missing order"},
            {"id": "B", "text": "missing receipt"},
        ]
    }
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            await service.recover()
            version = (
                await operator.deploy("default", deploy)
            ).response.graph_version_id
            duplicate = OpaqueObject(
                {"request": "x", "items": [{"id": "A"}, {"id": "A"}]}
            )
            with pytest.raises(ApiError) as refused:
                await operator.trigger(
                    "default",
                    "match_request",
                    TriggerRequest(params=duplicate, graph_version=version),
                    "duplicate-candidates",
                )
            assert refused.value.status == 422
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    for index, request in enumerate(
                        ("lost parcel", "missing", "unrelated", "invalid")
                    ):
                        params = OpaqueObject({**items, "request": request})
                        accepted = (
                            await operator.trigger(
                                "default",
                                "match_request",
                                TriggerRequest(params=params, graph_version=version),
                                f"match-{index}",
                            )
                        ).response
                        assert isinstance(accepted, AcceptedRun)
                        runs.append(accepted.run_id)
                        agent = await asyncio.wait_for(delivered.get(), 15)
                        assert (agent.node_path, agent.params) == ("find", params)
                        if index < 3:
                            commands.append(await asyncio.wait_for(delivered.get(), 15))
                finally:
                    service.stop()
    finally:
        await database.close_sqlite_serving()

    assert delivered.empty()
    assert [command.node_path for command in commands] == ["link", "review", "link"]
    database = Database(settings, observe_sqlite_serving=True)
    reopened = PersonalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = reopened.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            history = (await operator.list_run_events("default", runs[2])).response
            for index, run_id in enumerate(runs):
                async with database.read_transaction() as reader:
                    nodes = {
                        row.node_path: row
                        for row in await reader.execute(
                            select(node_instance).where(
                                node_instance.c.run_id == run_id[4:]
                            )
                        )
                    }
                    events = (
                        await reader.scalars(
                            select(event.c.payload).where(
                                event.c.run_id == run_id[4:],
                                event.c.kind == "branch.selected",
                            )
                        )
                    ).all()
                    costs = (
                        await reader.execute(
                            select(usage_record).where(
                                usage_record.c.attempt_id
                                == nodes["find"].current_attempt_id
                            )
                        )
                    ).all()
                assert len(costs) == 1
                assert costs[0].usd_estimate is None
                assert costs[0].billing_class == "subscription"
                saved = (await operator.get_run_cost("default", run_id)).response
                attempted = (
                    {"find"} if index == 3 else {"find", commands[index].node_path}
                )
                assert [
                    (step.node_path, item.attempt_id)
                    for step in saved.nodes
                    for item in step.attempts
                ] == [
                    (path, "att_" + nodes[path].current_attempt_id)
                    for path in sorted(attempted)
                ]
                assert saved.cost.usd_estimate is None
                (model,) = saved.cost.models
                assert model.billing_classes == ("subscription",)
                totals = saved.token_totals
                assert (
                    totals.input_tokens,
                    totals.cached_input_tokens,
                    totals.output_tokens,
                ) == (50, 20, 10)
                owner = nodes["decide"]
                assert owner.attempt_count == 0
                if index == 3:
                    assert not events
                    assert owner.branch_selection is None
                    assert (
                        owner.status
                        == nodes["link"].status
                        == nodes["review"].status
                        == "upstream_failed"
                    )
                else:
                    target = commands[index].node_path
                    other = nodes["link" if target == "review" else "review"]
                    assert owner.status == "succeeded"
                    assert owner.branch_selection == [target]
                    assert events == [
                        {"node_path": "decide", "selected_targets": [target]}
                    ]
                    assert (other.status, other.attempt_count) == ("skipped", 0)
                    assert nodes[target].status == (
                        "failed" if index == 2 else "succeeded"
                    )
                if index >= 2:
                    with pytest.raises(ApiError) as failed:
                        await operator.get_run_result("default", run_id)
                    assert failed.value.status == 409
                    continue
                result = (await operator.get_run_result("default", run_id)).response
                assert result.graph_version_id == version
                assert result.node_path == commands[index].node_path
                assert result.attempt_id == "att_" + commands[index].attempt_id
                assert result.output == (
                    {"selected": ["A"]}
                    if index == 0
                    else {"review": ["A", "B"], "suggested": ["A", "B"]}
                )
                (usage,) = result.usage
                assert (
                    usage.billing_class,
                    usage.input_tokens,
                    usage.cached_input_tokens,
                    usage.output_tokens,
                ) == ("subscription", 50, 20, 10)
                assert result.usage_coverage.completeness == "partial"

            async with database.transaction() as writer:
                await writer.execute(
                    update(node_instance)
                    .where(
                        node_instance.c.run_id == runs[0][4:],
                        node_instance.c.node_path == "decide",
                    )
                    .values(branch_selection=["review"])
                )
            with pytest.raises(ApiError) as redirected:
                await operator.get_run_result("default", runs[0])
            assert redirected.value.status == 503
    finally:
        await database.close_sqlite_serving()

    assert [
        (item.kind, item.reason)
        for item in history.items
        if item.kind.endswith(".failed")
    ] == [
        ("run.failed", "unknown_candidate_id"),
        ("node.failed", "unknown_candidate_id"),
        ("attempt.failed", "unknown_candidate_id"),
    ]


ISOLATED_FRAMES_GRAPH = """from pydantic import BaseModel

from kora.graph import PARAMS, Input, MediaMode, Runtime, graph, node
from kora.harness import GPT_5_4, Codex, Pi


class VideoItem(BaseModel):
    file: str


class Notes(BaseModel):
    finding: str


class Summary(BaseModel):
    verdict: str


@graph(namespace="default", runtime=Runtime.LOCAL, params=VideoItem)
def isolated_frames() -> None:
    codex_read = node.agent(
        "codex_read",
        harness=Codex(tools={tools}),
        inputs=[Input("item", PARAMS)],
        media_mode=MediaMode.FRAMES,
        media=["inputs.item.file"],
        prompt="Inspect the staged frames.",
        output_schema=Notes,
    )
    _pi_curate = node.agent(
        "pi_curate",
        harness=Pi(model=GPT_5_4, tools={tools}),
        inputs=[Input("item", PARAMS), Input("notes", codex_read.summary)],
        media_mode=MediaMode.FRAMES,
        media=["inputs.item.file"],
        prompt="Summarize the staged frames and notes.",
        output_schema=Summary,
    )
"""


def _frame_tools(root: Path) -> Path:
    tools = root / "bin"
    tools.mkdir()
    for name, script in (
        ("ffprobe", r'print("[FRAME]\n0.000000\n1280\n720\nyuv420p\n[/FRAME]")'),
        ("ffmpeg", f"import sys\nsys.stdout.buffer.write({JPEG_FRAME!r})"),
    ):
        program = tools / name
        program.write_text(f"#!{sys.executable}\n{script}\n")
        program.chmod(0o700)
    return tools


async def _wait_terminal(client: KoraClient, run_id: str) -> str:
    async with asyncio.timeout(40):
        while True:
            events = (await client.list_run_events("default", run_id)).response.items
            for item in events:
                if item.kind in ("run.succeeded", "run.failed"):
                    return item.kind
            await asyncio.sleep(0.05)


def _frames_deploy(tmp_path: Path, name: str, *, tools: bool) -> DeployRequest:
    source = tmp_path / f"{name}.py"
    source.write_text(
        ISOLATED_FRAMES_GRAPH.format(tools=str(tools)).replace(
            "def isolated_frames()", f"def {name}()"
        )
    )
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph), compiled
    return DeployRequest(graph=name, ir=OpaqueObject(compiled.document), resources=())


async def _prepare_frames_service(
    storage_dir: Path,
    api_capture: Capture,
    answers: list[str],
    *,
    edit: Callable[[AgentWorkspace], None],
    pi_advertise_tools: bool | None = None,
    pi_reported_model: str | None = None,
) -> tuple[Database, PersonalService, str, Path, asyncio.Queue[WorkerClaim]]:
    root = storage_dir.resolve()
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    media = root / "media"
    (media / "demo").mkdir(parents=True)
    (media / "demo" / "clip.mp4").write_bytes(b"\x00\x00\x00\x14ftypisom" + bytes(8))
    tools = _frame_tools(root)
    pi_bin = storage_dir / "unused-pi"
    for binary in (storage_dir / "unused", pi_bin):
        binary.write_bytes(b"recorded")
        binary.chmod(0o700)
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        answers,
        [],
        delivered,
        pi_advertise_tools=pi_advertise_tools,
        pi_reported_model=pi_reported_model,
        projects=PersonalRepositories(search_path=str(tools)),
        additional_agents={"pi": pi_bin},
        edit=edit,
        environment={"KORA_MEDIA_ROOT": str(media), "HOME": str(root)},
    )
    return database, service, issued.cli_credential, media, delivered


@pytest.mark.asyncio
async def test_isolated_codex_and_pi_frames_verify_results_and_refuse_mismatch(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    isolated_deploy = _frames_deploy(tmp_path, "isolated_frames", tools=False)
    enabled_deploy = _frames_deploy(tmp_path, "enabled_frames", tools=True)
    staged: list[Path] = []
    frame_bytes: list[bytes] = []

    def inspect(space: AgentWorkspace) -> None:
        assert space.video is not None
        assert space.video.mode == "frames"
        assert space.video.source is None
        assert not space.media
        assert not space.skills
        assert not space.mcp
        (frame,) = space.images
        assert frame.stat().st_mode & 0o777 == 0o400
        frame_bytes.append(frame.read_bytes())
        staged.append(frame)

    answers = [
        '{"finding":"frame verified"}',
        '{"verdict":"isolated ok"}',
        '{"finding":"enabled frame"}',
        '{"verdict":"enabled ok"}',
    ]
    params = OpaqueObject({"file": "demo/clip.mp4"})
    database, service, credential, media, delivered = await _prepare_frames_service(
        storage_dir, api_capture, answers, edit=inspect
    )
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", credential, asgi_app=app) as operator,
        ):
            await service.recover()
            ready = await operator.preflight("default", isolated_deploy)
            assert ready.response.installation.valid, ready.response.installation
            await operator.deploy("default", isolated_deploy)
            await operator.deploy("default", enabled_deploy)
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    iso_start = (
                        await operator.trigger(
                            "default",
                            "isolated_frames",
                            TriggerRequest(params=params),
                            "iso-1",
                        )
                    ).response
                    assert isinstance(iso_start, AcceptedRun)
                    codex_claim = await asyncio.wait_for(delivered.get(), 40)
                    pi_claim = await asyncio.wait_for(delivered.get(), 40)
                    iso_status = await _wait_terminal(operator, iso_start.run_id)
                    en_start = (
                        await operator.trigger(
                            "default",
                            "enabled_frames",
                            TriggerRequest(params=params),
                            "en-1",
                        )
                    ).response
                    assert isinstance(en_start, AcceptedRun)
                    await asyncio.wait_for(delivered.get(), 40)
                    await asyncio.wait_for(delivered.get(), 40)
                    en_status = await _wait_terminal(operator, en_start.run_id)
                finally:
                    service.stop()

            iso_result = (
                await operator.get_run_result("default", iso_start.run_id)
            ).response
            en_result = (
                await operator.get_run_result("default", en_start.run_id)
            ).response
            iso_artifacts = (
                await operator.list_run_artifacts("default", iso_start.run_id)
            ).response.items
            traces = {
                claim.node_path: (
                    await operator.attempt_trace(
                        "default",
                        iso_start.run_id,
                        "att_" + claim.attempt_id,
                        view="turns",
                    )
                ).response
                for claim in (codex_claim, pi_claim)
            }
            async with database.read_transaction() as reader:
                saved_rows = (
                    (
                        await reader.execute(
                            select(
                                artifact_version.c.id,
                                artifact_version.c.attempt_id,
                                artifact_version.c.output_name,
                                artifact_version.c.digest,
                                artifact_version.c.validation_result,
                            ).where(artifact_version.c.run_id == iso_start.run_id[4:])
                        )
                    )
                    .mappings()
                    .all()
                )
                pi_request = await reader.scalar(
                    select(attempt.c.execution_request).where(
                        attempt.c.id == pi_claim.attempt_id
                    )
                )
            pi_request_data = parse_json_object(pi_request)
            request_digest = pi_request_data["digest"]
            assert isinstance(request_digest, str)
            pi_summary = next(
                row
                for row in saved_rows
                if row["attempt_id"] == pi_claim.attempt_id
                and row["output_name"] == "summary"
            )
            pi_session = next(
                row
                for row in saved_rows
                if row["attempt_id"] == pi_claim.attempt_id
                and row["output_name"] == "session"
            )
            original_validation = dict(pi_summary["validation_result"])
            expected_isolated_binding = source_digest(
                pi_claim.attempt_id,
                "pi_curate",
                request_digest,
                "gpt-5.4",
                pi_summary["digest"].removeprefix("sha256:"),
                pi_session["digest"].removeprefix("sha256:"),
                harness="pi",
                tools_disabled=True,
            )
            non_isolated_binding = source_digest(
                pi_claim.attempt_id,
                "pi_curate",
                request_digest,
                "gpt-5.4",
                pi_summary["digest"].removeprefix("sha256:"),
                pi_session["digest"].removeprefix("sha256:"),
                harness="pi",
                tools_disabled=False,
            )
            async with database.transaction() as writer:
                await writer.execute(
                    update(artifact_version)
                    .where(artifact_version.c.attempt_id == pi_claim.attempt_id)
                    .values(
                        validation_result={
                            **original_validation,
                            "source_binding_digest": non_isolated_binding,
                        }
                    )
                )
            with pytest.raises(ApiError) as non_isolated_read:
                await operator.get_run_result("default", iso_start.run_id)
            wrong_model_binding = source_digest(
                pi_claim.attempt_id,
                "pi_curate",
                request_digest,
                "other-model",
                pi_summary["digest"].removeprefix("sha256:"),
                pi_session["digest"].removeprefix("sha256:"),
                harness="pi",
                tools_disabled=True,
            )
            async with database.transaction() as writer:
                await writer.execute(
                    update(artifact_version)
                    .where(artifact_version.c.attempt_id == pi_claim.attempt_id)
                    .values(
                        validation_result={
                            **original_validation,
                            "model": "other-model",
                            "source_binding_digest": wrong_model_binding,
                        }
                    )
                )
            with pytest.raises(ApiError) as wrong_model_read:
                await operator.get_run_result("default", iso_start.run_id)
            async with database.transaction() as writer:
                await writer.execute(
                    update(artifact_version)
                    .where(artifact_version.c.attempt_id == pi_claim.attempt_id)
                    .values(validation_result=original_validation)
                )
            restored = (
                await operator.get_run_result("default", iso_start.run_id)
            ).response
    finally:
        await database.close_sqlite_serving()

    assert iso_status == en_status == "run.succeeded"
    assert (codex_claim.node_path, pi_claim.node_path) == ("codex_read", "pi_curate")
    assert frame_bytes == [JPEG_FRAME] * 4
    assert not any(path.exists() for path in staged)
    assert iso_result.output == {"verdict": "isolated ok"}
    assert en_result.output == {"verdict": "enabled ok"}
    assert restored.output == iso_result.output
    assert {row.model for row in iso_result.usage} == {"fixture", "gpt-5.4"}
    assert all(row.billing_class == "subscription" for row in iso_result.usage)
    assert len(iso_artifacts) == 4
    assert original_validation["model"] == "gpt-5.4"
    assert original_validation["source_binding_digest"] == expected_isolated_binding
    assert original_validation["source_binding_digest"] != non_isolated_binding
    assert non_isolated_read.value.status == 503
    assert wrong_model_read.value.status == 503
    label = "Image 1 at 0.000000 s SHA-256 " + sha256(JPEG_FRAME).hexdigest()
    for path in ("codex_read", "pi_curate"):
        page = traces[path]
        assert isinstance(page, AttemptTraceTurnsResponse)
        text = page.model_dump_json()
        assert label in text
        assert "Video mode frames. Audio was not inspected." in text
        assert str(media) not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("violation", ["advertised_tools", "wrong_model"])
async def test_isolated_pi_frames_refuses_inconsistent_peer_without_publishing(
    violation: Literal["advertised_tools", "wrong_model"],
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    deploy = _frames_deploy(tmp_path, "isolated_frames", tools=False)
    database, service, credential, _, delivered = await _prepare_frames_service(
        storage_dir,
        api_capture,
        ['{"finding":"frame verified"}', '{"verdict":"should fail"}'],
        edit=lambda _: None,
        pi_advertise_tools=True if violation == "advertised_tools" else None,
        pi_reported_model="other-model" if violation == "wrong_model" else None,
    )
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", credential, asgi_app=app) as operator,
        ):
            await service.recover()
            await operator.deploy("default", deploy)
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    start = (
                        await operator.trigger(
                            "default",
                            "isolated_frames",
                            TriggerRequest(
                                params=OpaqueObject({"file": "demo/clip.mp4"})
                            ),
                            f"bad-{violation}",
                        )
                    ).response
                    assert isinstance(start, AcceptedRun)
                    codex_claim = await asyncio.wait_for(delivered.get(), 40)
                    pi_claim = await asyncio.wait_for(delivered.get(), 40)
                    status = await _wait_terminal(operator, start.run_id)
                finally:
                    service.stop()

            with pytest.raises(ApiError) as missing_result:
                await operator.get_run_result("default", start.run_id)
            artifacts = (
                await operator.list_run_artifacts("default", start.run_id)
            ).response.items
    finally:
        await database.close_sqlite_serving()

    assert status == "run.failed"
    assert (codex_claim.node_path, pi_claim.node_path) == ("codex_read", "pi_curate")
    assert missing_result.value.status == 409
    assert {item.node_path for item in artifacts} == {"codex_read"}
