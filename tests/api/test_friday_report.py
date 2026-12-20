import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.bootstrap import BootstrapResult, digest_of
from kora.db.connection import Database
from kora.db.tables import api_token, namespace
from kora.db.tokens import revoke_token
from kora.ir.json import JsonObject, parse_json_object
from kora.models.graphs import DeployResponse
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.models.schedules import ScheduleResponse
from kora.models.worker_claims import WorkerClaim
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_service import PersonalService
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker, saved_result, tool, tools
from tests.api.run_read_support import VIEWER_CREDENTIAL, token
from tests.api.support import api_capture, storage_dir
from tests.api.test_report_scenario import recorded_service
from tests.cli.test_compile_command import compile_json
from tests.cli.test_deploy_command import kora
from tests.client.support import running_app
from tests.engine.graph_output_cases import child
from tests.mcp.test_stdio_deploy import StdioSession
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture", "preparer", "storage_dir"]

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
SAMPLE = EXAMPLES / "friday-report"
TARGET: JsonObject = {"namespace": "default", "graph": "weekly_report"}
SHOW: JsonObject = {**TARGET, "action": "show"}
FRIDAY = datetime(2026, 12, 18, 6, tzinfo=UTC)


@asynccontextmanager
async def clients(
    service: PersonalService,
    preparer: DeploymentPreparer,
    issued: BootstrapResult,
    texts: tuple[str, ...],
) -> AsyncGenerator[tuple[dict[str, str], StdioSession]]:
    cli = issued.cli_credential
    assert cli is not None
    try:
        async with running_app(service.application(preparer)) as origin:
            await service.recover()
            async with tools(origin, issued, "operating", *texts) as session:
                yield (
                    {
                        "KORA_URL": origin,
                        "KORA_TOKEN": cli,
                        "KORA_NAMESPACE": "default",
                    },
                    session,
                )
    finally:
        await service.database.close_sqlite_serving()


async def completed_report(
    delivered: asyncio.Queue[WorkerClaim], params: JsonObject
) -> WorkerClaim:
    triage = await asyncio.wait_for(delivered.get(), 40)
    rank = await asyncio.wait_for(delivered.get(), 40)

    assert (triage.node_path, rank.node_path) == ("triage", "rank")
    assert triage.params == params
    assert triage.run_id == rank.run_id
    return rank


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
    checked = await saved_result(mcp, preview.run_id)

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


async def check_result_access(
    database: Database,
    origin: str,
    issued: BootstrapResult,
    mcp: StdioSession,
    run_id: str,
    schedule: JsonObject,
    texts: tuple[str, ...],
) -> JsonObject:
    credential = issued.mcp_credential
    assert credential is not None
    async with database.transaction() as writer:
        ns = await writer.scalar(
            select(namespace.c.id).where(namespace.c.name == "default")
        )
    assert ns is not None
    viewer_id = await token(database, ns)
    target: JsonObject = {"namespace": "default", "run_id": run_id}

    async with tools(
        origin, issued, "operating", *texts, credential=VIEWER_CREDENTIAL
    ) as viewer:
        assert await tool(viewer, "kora_schedule", SHOW) == schedule
        await tool(viewer, "kora_result", target, error="API005")
        report = await saved_result(mcp, run_id)
        async with database.transaction() as writer:
            await revoke_token(writer, viewer_id)
        await tool(viewer, "kora_schedule", SHOW, error="API009")
        await tool(viewer, "kora_result", target, error="API009")

    async with database.transaction() as writer:
        await writer.execute(
            update(api_token)
            .where(api_token.c.digest == digest_of(credential))
            .values(namespaces=[{"namespace_id": ns, "transcripts": False}])
        )
    await tool(mcp, "kora_result", target, error="API005")
    assert await tool(mcp, "kora_schedule", SHOW) == schedule
    return report


@pytest.mark.asyncio
async def test_personal_cli_schedules_the_verified_friday_report_for_mcp(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = AuthorityClock(FRIDAY - timedelta(minutes=1))
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    messages = (SAMPLE / "messages.json").read_text()
    params = parse_json_object({"messages": json.loads(messages)})
    batch = params["messages"]
    assert isinstance(batch, list)
    texts = tuple(str(item["text"]) for item in batch if isinstance(item, dict))
    assert len(texts) == len(batch) == 5
    expected = parse_json_object(json.loads((SAMPLE / "expected.json").read_text()))
    compiled = await compile_json(EXAMPLES / "weekly-report/graph.py")
    assert compiled.code == 0
    definition = storage_dir / "graph.json"
    definition.write_bytes(compiled.stdout)
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()

    groups = [
        {"topic": "delivery", "message_ids": ["M4", "M3", "M1"]},
        {"topic": "billing", "message_ids": ["M5", "M2"]},
    ]
    turns: list[str] = []
    service = recorded_service(
        storage_dir,
        Database(settings, observe_sqlite_serving=True),
        clock,
        api_capture,
        [json.dumps({"groups": groups})] * 2,
        turns,
        delivered,
    )
    async with (
        clients(service, preparer, issued, texts) as (cli, mcp),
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
            error="API005",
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
        await tool(mcp, "kora_schedule", {**TARGET, "action": "pause"}, error="API005")
        assert await tool(mcp, "kora_schedule", SHOW) == shown

        clock.moment = FRIDAY
        rank = await completed_report(delivered, params)

    reopened = PersonalService(
        Database(settings, observe_sqlite_serving=True),
        storage_dir / "unused",
        clock,
        api_capture.diagnostics,
    )
    async with clients(reopened, preparer, issued, texts) as (cli, mcp):
        current = await tool(mcp, "kora_schedule", SHOW)
        [schedule] = ScheduleResponse.model_validate(current).items
        last = schedule.last
        assert last is not None
        assert last.run_id is not None
        report = await check_result_access(
            reopened.database, cli["KORA_URL"], issued, mcp, last.run_id, current, texts
        )
        saved = await kora(["result", last.run_id, "--json"], cli)
        paused = await kora(["schedule", "pause", "weekly_report", "--json"], cli)
    api_capture.finish()

    assert issued.mcp_credential is not None
    credentials = (cli["KORA_TOKEN"], issued.mcp_credential, VIEWER_CREDENTIAL)
    commands = (compiled, deployment, configured, saved, paused)
    logs = api_capture.reader.data + b"".join(command.stderr for command in commands)
    if any(value.encode() in logs for value in (*credentials, *texts)):
        raise AssertionError("Private data in API or CLI diagnostics")
    if any(secret.encode() in cmd.stdout for secret in credentials for cmd in commands):
        raise AssertionError("CLI exposed a credential")
    if any(secret in prompt for secret in credentials for prompt in turns):
        raise AssertionError("The worker received a personal credential")
    assert last.outcome == "accepted"
    assert last.scheduled_at == FRIDAY
    assert last.graph_version == version
    assert last.run_id == "run_" + rank.run_id
    assert last.run_id != preview_id
    assert delivered.empty()
    assert len(turns) == 2
    assert turns[0] == turns[1]
    _, payload = turns[0].split("\n\nInput data (JSON)\n")
    assert parse_json_object(json.loads(payload)) == params
    assert schedule.next_fire_at == FRIDAY + timedelta(days=7)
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
