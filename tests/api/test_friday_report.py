import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.bootstrap import BootstrapResult, digest_of
from kora.db.connection import Database
from kora.db.tables import api_token, namespace
from kora.ir.json import JsonObject, parse_json_object
from kora.models.graphs import DeployResponse
from kora.models.run_events import RunEventPage
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.models.schedules import ScheduleResponse
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn
from kora.plugins.harness.codex.personal import PersonalClosure, run_gated_chatgpt_turn
from kora.protocols.harness import EventSink
from kora.runner.identity import IdentityObservation
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_exchange import PersonalClient
from kora.standalone.personal_service import PersonalService
from kora.standalone.personal_worker import PersonalWorker
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.cli.test_compile_command import compile_json
from tests.cli.test_deploy_command import kora
from tests.client.support import running_app
from tests.engine.graph_output_cases import child
from tests.mcp.test_stdio_deploy import StdioSession, start
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.harness.codex.test_personal import server

__all__ = ["api_capture", "preparer", "storage_dir"]

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
SAMPLE = EXAMPLES / "friday-report"
TARGET: JsonObject = {"namespace": "default", "graph": "weekly_report"}
SHOW: JsonObject = {**TARGET, "action": "show"}
FRIDAY = datetime(2026, 12, 18, 6, tzinfo=UTC)


def recorded_service(
    directory: Path, delivered: asyncio.Queue[WorkerClaim]
) -> type[PersonalService]:
    roots = iter((directory / "manual", directory / "scheduled"))

    async def recorded_turn(
        *,
        executable: Path,
        prompt: str,
        output_schema: JsonObject,
        sink: EventSink,
        deadline: float,
        stop: asyncio.Event,
        closure: PersonalClosure | None = None,
    ) -> ChatGPTTurn:
        groups = [
            {"topic": "delivery", "message_ids": ["M4", "M3", "M1"]},
            {"topic": "billing", "message_ids": ["M5", "M2"]},
        ]
        root = next(roots)
        home, workspace = root / "home", root / "workspace"
        home.mkdir(parents=True)
        gate = server(
            root,
            home,
            workspace,
            "complete",
            prompt=prompt,
            schema=output_schema,
            answer=json.dumps({"groups": groups}),
        )
        return await run_gated_chatgpt_turn(
            gate,
            home=home,
            workspace=workspace,
            prompt=prompt,
            output_schema=output_schema,
            sink=sink,
            deadline=deadline,
            stop=stop,
            closure=closure,
        )

    class RecordedWorker(PersonalWorker):
        turn = staticmethod(recorded_turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            await super().execute(client, claim)
            delivered.put_nowait(claim)

    class RecordedService(PersonalService):
        worker_type = RecordedWorker

        def process_identity(self) -> IdentityObservation:
            actual = super().process_identity()
            assert actual.process is not None
            leader = actual.process.identity.model_copy(update={"leads_group": True})
            return replace(actual, process=replace(actual.process, identity=leader))

    return RecordedService


@asynccontextmanager
async def clients(
    service: PersonalService, preparer: DeploymentPreparer, issued: BootstrapResult
) -> AsyncGenerator[tuple[dict[str, str], StdioSession]]:
    cli, mcp = issued.cli_credential, issued.mcp_credential
    assert cli is not None
    assert mcp is not None
    assert cli != mcp
    try:
        async with running_app(service.application(preparer)) as origin:
            await service.recover()
            session = await start(
                {"KORA_URL": origin, "KORA_MCP_TOKEN": mcp}, "operating"
            )
            try:
                yield (
                    {
                        "KORA_URL": origin,
                        "KORA_TOKEN": cli,
                        "KORA_NAMESPACE": "default",
                    },
                    session,
                )
            finally:
                code, stderr = await session.close()
            assert code == 0
            assert all(
                value.encode() not in stderr
                for value in (cli, mcp, "My delivery is late.")
            )
    finally:
        await service.database.close_sqlite_serving()


async def tool(
    session: StdioSession, name: str, arguments: JsonObject, *, denied: bool = False
) -> JsonObject:
    response = await session.request(
        "tools/call", {"name": name, "arguments": arguments}
    )
    result = child(response, "result")
    assert result.get("isError", False) is denied
    document = child(result, "structuredContent")
    if denied:
        assert child(document, "error")["code"] == "API005"
        assert "message_ids" not in str(result)
    return document


@asynccontextmanager
async def running_worker(service: PersonalService) -> AsyncGenerator[None]:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(service.run())
        try:
            yield
        finally:
            service.stop()


async def completed_report(
    delivered: asyncio.Queue[WorkerClaim], params: JsonObject
) -> WorkerClaim:
    triage = await asyncio.wait_for(delivered.get(), 40)
    rank = await asyncio.wait_for(delivered.get(), 40)

    assert (triage.node_path, rank.node_path) == ("triage", "rank")
    assert triage.params == params
    assert triage.run_id == rank.run_id
    return rank


async def saved_report(mcp: StdioSession, run_id: str) -> JsonObject:
    target: JsonObject = {"namespace": "default", "run_id": run_id}
    history = await tool(mcp, "kora_runs", {**target, "mode": "events"})
    page = RunEventPage.model_validate(history)
    [finished] = [event for event in page.items if event.kind == "run.succeeded"]
    assert finished.run_id == run_id
    return await tool(mcp, "kora_result", target)


async def check_preview(
    mcp: StdioSession,
    inputs: JsonObject,
    delivered: asyncio.Queue[WorkerClaim],
    expected: JsonObject,
) -> str:
    preview = AcceptedRun.model_validate(
        await tool(mcp, "kora_trigger", {**inputs, "idempotency_key": "friday-preview"})
    )
    rank = await completed_report(delivered, child(inputs, "params"))
    checked = await saved_report(mcp, preview.run_id)

    assert preview.run_id == "run_" + rank.run_id
    assert checked["run_id"] == preview.run_id
    assert checked["node_path"] == "rank"
    assert checked["attempt_id"] == rank.attempt_id
    assert (
        checked["graph_version_id"]
        == preview.graph_version_id
        == inputs["graph_version"]
    )
    assert checked["output"] == expected
    return preview.run_id


async def remove_transcripts(database: Database, credential: str) -> None:
    async with database.transaction() as writer:
        ns = await writer.scalar(
            select(namespace.c.id).where(namespace.c.name == "default")
        )
        assert ns is not None
        await writer.execute(
            update(api_token)
            .where(api_token.c.digest == digest_of(credential))
            .values(namespaces=[{"namespace_id": ns, "transcripts": False}])
        )


@pytest.mark.asyncio
async def test_personal_cli_schedules_the_verified_friday_report_for_mcp(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = AuthorityClock(FRIDAY - timedelta(minutes=1))
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    messages = (SAMPLE / "messages.json").read_text()
    params = parse_json_object({"messages": json.loads(messages)})
    expected = parse_json_object(json.loads((SAMPLE / "expected.json").read_text()))
    compiled = await compile_json(EXAMPLES / "weekly-report/graph.py")
    assert compiled.code == 0
    definition = storage_dir / "graph.json"
    definition.write_bytes(compiled.stdout)
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()

    def installation(profile: type[PersonalService]) -> PersonalService:
        return profile(
            Database(settings, observe_sqlite_serving=True),
            storage_dir / "unused",
            clock,
            api_capture.diagnostics,
        )

    service = installation(recorded_service(storage_dir, delivered))
    async with (
        clients(service, preparer, issued) as (cli, mcp),
        running_worker(service),
    ):
        deployment = await kora(["deploy", str(definition), "--json"], cli)
        assert deployment.code == 0
        receipt = DeployResponse.model_validate_json(deployment.stdout)
        card = await tool(mcp, "kora_launchable_graphs", TARGET)
        version = receipt.graph_version_id
        assert card["graph_version_id"] == version
        assert card["number"] == receipt.number
        assert child(card, "params_schema")["required"] == ["messages"]
        inputs: JsonObject = {**TARGET, "graph_version": version, "params": params}
        preview_id = await check_preview(mcp, inputs, delivered, expected)

        await tool(
            mcp,
            "kora_schedule",
            {
                **inputs,
                "action": "set",
                "day": "fri",
                "time": "09:00",
                "timezone": "Europe/Moscow",
            },
            denied=True,
        )
        assert await tool(mcp, "kora_schedule", SHOW) == {"items": []}

        configured = await kora(
            [
                "schedule",
                "set",
                "weekly_report",
                "--graph-version",
                version,
                "--day",
                "fri",
                "--time",
                "09:00",
                "--timezone",
                "Europe/Moscow",
                "--param",
                f"messages={messages}",
                "--json",
            ],
            cli,
        )
        assert configured.code == 0
        shown = await tool(mcp, "kora_schedule", SHOW)
        assert shown == json.loads(configured.stdout)
        [schedule] = ScheduleResponse.model_validate(shown).items
        assert schedule.next_fire_at == FRIDAY
        assert schedule.graph_version == version
        assert schedule.last is None
        assert not schedule.paused
        assert (schedule.day, schedule.time, schedule.timezone) == (
            "fri",
            "09:00",
            "Europe/Moscow",
        )
        await tool(mcp, "kora_schedule", {**TARGET, "action": "pause"}, denied=True)
        assert await tool(mcp, "kora_schedule", SHOW) == shown

        clock.moment = FRIDAY
        rank = await completed_report(delivered, params)

    reopened = installation(PersonalService)
    async with clients(reopened, preparer, issued) as (cli, mcp):
        current = await tool(mcp, "kora_schedule", SHOW)
        [schedule] = ScheduleResponse.model_validate(current).items
        last = schedule.last
        assert last is not None
        assert last.run_id is not None
        target: JsonObject = {"namespace": "default", "run_id": last.run_id}
        report = await saved_report(mcp, last.run_id)

        assert issued.mcp_credential is not None
        await remove_transcripts(reopened.database, issued.mcp_credential)
        await tool(mcp, "kora_result", target, denied=True)
        visible = await tool(mcp, "kora_schedule", SHOW)
        saved = await kora(["result", last.run_id, "--json"], cli)
        paused = await kora(["schedule", "pause", "weekly_report", "--json"], cli)

    assert last.outcome == "accepted"
    assert last.scheduled_at == FRIDAY
    assert last.graph_version == version
    assert last.run_id == "run_" + rank.run_id
    assert last.run_id != preview_id
    assert delivered.empty()
    assert schedule.next_fire_at == FRIDAY + timedelta(days=7)
    assert visible == current
    assert saved.code == 0
    assert report == json.loads(saved.stdout)
    result = RunResult.model_validate(report)
    assert result.run_id == last.run_id
    assert result.graph_version_id == version
    assert result.attempt_id == rank.attempt_id
    assert result.node_path == "rank"
    assert result.output == expected
    assert paused.code == 0
    [stopped] = ScheduleResponse.model_validate_json(paused.stdout).items
    assert stopped.paused
    assert stopped.next_fire_at is None
    assert stopped.last == last
