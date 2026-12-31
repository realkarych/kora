import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Literal

import httpx
import pytest
from sqlalchemy import select

from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import CSRF, REDEMPTION
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import attempt_dispatcher
from kora.db.tables import run as runs
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject
from kora.models.attempt_trace import AttemptTraceOutlineResponse
from kora.models.console import LOGIN_LINK_PATH
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.run_cancellation import CancelRunRequest
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.schedules import ScheduleCommand
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.workspace import AgentWorkspace
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.console import InstalledConsole
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.personal_wave2_support import LOOP
from tests.api.run_read_support import authorization
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_console_graphs import DETAILS, START
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.api.test_report_scenario import recorded_service
from tests.api.test_schedules import DUE
from tests.api.test_webhooks import HOOK, MANAGE, install, signed
from tests.cli.test_compile_coding import graph_source
from tests.db.closing import until
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.vcs.test_personal_worktree import SCREEN, SKILL, checkout

__all__ = ["api_capture", "preparer", "storage_dir"]


def release(storage: Path, harness: str, revision: str, image: str) -> DeployRequest:
    options: JsonObject = {
        "repo": "site",
        "rev": revision,
        "images": [image],
        "skills": [SKILL],
    }
    graph = storage / "repair.py"
    graph.write_text(graph_source(harness, options))
    compiled = compile_graph(graph)
    assert isinstance(compiled, CompiledGraph)
    return DeployRequest(
        graph="repair", ir=OpaqueObject(compiled.document), resources=()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
async def test_workspace_launch_paths_bind_the_release_and_close_bad_inputs(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "pi", "claude"],
) -> None:
    clock = AuthorityClock(DUE - timedelta(seconds=2))
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    assert issued.mcp_credential is not None
    projects, request = checkout(storage_dir.resolve())
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []
    edits: list[AgentWorkspace] = []

    def edit(workspace: AgentWorkspace) -> None:
        edits.append(workspace)
        (workspace.root / "data").write_text("tested\n")

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        ['{"tested":true}'] * 6,
        turns,
        delivered,
        harness=harness,
        projects=projects,
        edit=edit,
    )
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
    hooks = storage_dir / "hooks"
    hooks.mkdir(mode=0o700)
    app = service.application(preparer, console, webhook_secrets=hooks)
    params = OpaqueObject({})

    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
            KoraClient(
                "http://127.0.0.1", issued.mcp_credential, asgi_app=app
            ) as author,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
            ) as http,
        ):
            await service.recover()
            submission = release(storage_dir, harness, request.rev, "screen.png")
            with pytest.raises(ApiError) as denied_deploy:
                await author.deploy(
                    "default", release(storage_dir, harness, "a" * 40, "screen.png")
                )
            bad = (
                await operator.deploy(
                    "default", release(storage_dir, harness, request.rev, "missing.png")
                )
            ).response
            good = (await operator.deploy("default", submission)).response
            version = good.graph_version_id
            pinned = TriggerRequest(params=params, graph_version=version)
            unpinned = (
                await operator.trigger(
                    "default", "repair", TriggerRequest(params=params), "unpinned"
                )
            ).response
            mcp = (await author.trigger("default", "repair", pinned, "mcp")).response
            async with running_worker(service):
                claims = [await asyncio.wait_for(delivered.get(), 40)]
                clock.moment += timedelta(seconds=1)
                claims.append(await asyncio.wait_for(delivered.get(), 40))
                link = await http.post(
                    LOGIN_LINK_PATH,
                    headers=authorization(issued.cli_credential),
                    json={"destination": "session"},
                )
                await http.get(link.json()["url"], headers=REDEMPTION)
                details = await http.get(
                    DETAILS.replace("report", "repair"), headers=SAME_ORIGIN
                )
                browser = await http.post(
                    START.replace("report", "repair"),
                    json={"graph_version": version, "params": {}},
                    headers={
                        **SAME_ORIGIN,
                        "origin": ORIGIN,
                        "x-csrf-token": http.cookies[CSRF],
                        "idempotency-key": "console",
                    },
                )
                http.cookies.clear()
                claims.append(await asyncio.wait_for(delivered.get(), 40))
                scheduled = await operator.schedule(
                    ScheduleCommand(
                        action="set",
                        namespace="default",
                        graph="repair",
                        graph_version=version,
                        cron="0 9 * * FRI",
                        timezone="Europe/Moscow",
                        params=params,
                    )
                )
                binding = await http.put(
                    MANAGE.replace("report", "repair"),
                    headers=authorization(issued.cli_credential),
                )
                install(hooks, binding.json()["items"][0]["binding_id"])
                hook = await http.post(
                    HOOK.replace("report", "repair"),
                    content=b"{}",
                    headers=signed(clock, b"{}"),
                )
                claims.append(await asyncio.wait_for(delivered.get(), 40))
                failed = (
                    await operator.trigger(
                        "default",
                        "repair",
                        TriggerRequest(
                            params=params, graph_version=bad.graph_version_id
                        ),
                        "bad",
                    )
                ).response
                claims.append(await asyncio.wait_for(delivered.get(), 40))
                started = (
                    await operator.trigger("default", "repair", pinned, "accepted")
                ).response
                replayed = (
                    await operator.trigger("default", "repair", pinned, "accepted")
                ).response
                claims.append(await asyncio.wait_for(delivered.get(), 40))
                clock.moment = DUE
                claims.append(await asyncio.wait_for(delivered.get(), 40))
                view = await operator.schedule(
                    ScheduleCommand(action="show", namespace="default", graph="repair")
                )
                occurrence = view.response.items[0].last
                assert occurrence is not None
                assert occurrence.run_id is not None
                assert isinstance(failed, AcceptedRun)
                assert isinstance(unpinned, AcceptedRun)
                assert isinstance(mcp, AcceptedRun)
                assert isinstance(started, AcceptedRun)
                assert browser.status_code == hook.status_code == 201
                expected = {
                    unpinned.run_id,
                    mcp.run_id,
                    browser.json()["run_id"],
                    hook.json()["run_id"],
                    occurrence.run_id,
                    started.run_id,
                }
            by_run = {"run_" + item.run_id: item for item in claims}
            trace = (
                await operator.attempt_trace(
                    "default",
                    started.run_id,
                    "att_" + by_run[started.run_id].attempt_id,
                )
            ).response
            results = [
                (await operator.get_run_result("default", run_id)).response
                for run_id in expected
            ]
    finally:
        await database.close_sqlite_serving()

    assert denied_deploy.value.status == 422
    assert details.headers["X-Kora-Start"] == "request"
    assert scheduled.response.items[0].graph_version == version
    assert occurrence.outcome == "accepted"
    assert len(expected) == 6
    assert by_run.keys() == expected | {failed.run_id}
    assert replayed.run_id == started.run_id
    assert len(turns) == len(edits) == 6
    assert isinstance(trace, AttemptTraceOutlineResponse)
    assert trace.sections["prompt"].availability == "present"
    assert trace.sections["turns"].availability == "present"
    assert trace.sections["raw_output"].availability == "present"
    assert {workspace.root.name for workspace in edits} == {
        "kora-" + by_run[run_id].attempt_id for run_id in expected
    }
    for result in results:
        assert result.graph_version_id == version
        assert result.output == {"tested": True}
        assert result.usage
        assert result.usage[0].billing_class == "subscription"
    for workspace in edits:
        assert workspace.images[0].read_bytes() == SCREEN.read_bytes()
        assert workspace.skills == (workspace.root / SKILL,)
        assert "+tested" in workspace.root.with_suffix(".patch").read_text()
    assert (storage_dir / "demo" / "data").read_text() == "personal change\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "claude"])
async def test_cancelling_a_running_coding_step_closes_it_without_a_finished_patch(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "claude"],
) -> None:
    clock = AuthorityClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    projects, request = checkout(storage_dir.resolve())
    database = Database(settings, observe_sqlite_serving=True)
    started = storage_dir / "started"
    started.mkdir()
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []
    edits: list[AgentWorkspace] = []

    def edit(workspace: AgentWorkspace) -> None:
        edits.append(workspace)
        (workspace.root / "data").write_text("partial change\n")

    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        lambda _: ("{}", (str(started), 1)),
        turns,
        delivered,
        harness=harness,
        projects=projects,
        edit=edit,
        interrupt=True,
    )
    app = service.application(preparer)
    submission = release(storage_dir, harness, request.rev, "screen.png")

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as cli,
        ):
            await service.recover()
            version = (await cli.deploy("default", submission)).response
            pinned = TriggerRequest(
                params=OpaqueObject({}), graph_version=version.graph_version_id
            )
            run = (await cli.trigger("default", "repair", pinned, "cancel")).response
            assert isinstance(run, AcceptedRun)
            async with running_worker(service):
                await until(lambda: any(started.iterdir()))
                preview = (
                    await cli.preview_run_cancellation("default", run.run_id)
                ).response
                await cli.cancel_run(
                    "default", run.run_id, CancelRunRequest(revision=preview.revision)
                )
                claim = await asyncio.wait_for(delivered.get(), 40)
            final = (await cli.preview_run_cancellation("default", run.run_id)).response
            async with database.read_transaction() as reader:
                closed_at = await reader.scalar(
                    select(attempt_dispatcher.c.closed_at).where(
                        attempt_dispatcher.c.attempt_id == claim.attempt_id
                    )
                )
    finally:
        await database.close_sqlite_serving()

    assert not any(
        event["event"] == "standalone.personal_harness_failed"
        for event in api_capture.finish()
    )
    assert final.run_status == "cancelled"
    assert closed_at is not None
    assert len(turns) == len(edits) == 1
    assert (edits[0].root / "data").read_text() == "partial change\n"
    assert not edits[0].root.with_suffix(".patch").exists()
    assert (storage_dir / "demo" / "data").read_text() == "personal change\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "claude"])
async def test_restart_without_permission_keeps_accepted_coding_from_launching(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "claude"],
) -> None:
    clock = AuthorityClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    projects, request = checkout(storage_dir.resolve())
    database = Database(settings, observe_sqlite_serving=True)
    turns: list[str] = []
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    edits: list[AgentWorkspace] = []
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [],
        turns,
        delivered,
        harness=harness,
        projects=projects,
        edit=edits.append,
    )
    app = service.application(preparer)
    submission = release(storage_dir, harness, request.rev, "screen.png")
    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as cli,
        ):
            await service.recover()
            version = (await cli.deploy("default", submission)).response
            pinned = TriggerRequest(
                params=OpaqueObject({}), graph_version=version.graph_version_id
            )
            accepted = (
                await cli.trigger("default", "repair", pinned, "queued")
            ).response
            assert isinstance(accepted, AcceptedRun)
    finally:
        await database.close_sqlite_serving()
    database = Database(settings, observe_sqlite_serving=True)
    reopened = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        ['{"tested":true}'],
        turns,
        delivered,
        harness=harness,
        edit=edits.append,
    )
    app = reopened.application(preparer)
    source = storage_dir / "plain.py"
    source.write_text(graph_source(harness, None))
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph)
    plain = DeployRequest(
        graph="repair", ir=OpaqueObject(compiled.document), resources=()
    )

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as cli,
        ):
            await reopened.recover()
            await cli.deploy("default", plain)
            next_run = (
                await cli.trigger(
                    "default",
                    "repair",
                    TriggerRequest(params=OpaqueObject({})),
                    "plain",
                )
            ).response
            assert isinstance(next_run, AcceptedRun)
            async with running_worker(reopened):
                first = await asyncio.wait_for(delivered.get(), 45)
                if "run_" + first.run_id == accepted.run_id:
                    await asyncio.wait_for(delivered.get(), 45)
            previous = (await cli.list_run_events("default", accepted.run_id)).response
            result = (await cli.get_run_result("default", next_run.run_id)).response
            async with database.read_transaction() as reader:
                open_grant = await reader.scalar(
                    select(attempt_dispatcher.c.id).where(
                        attempt_dispatcher.c.closed_at.is_(None)
                    )
                )
    finally:
        await database.close_sqlite_serving()

    assert result.output == {"tested": True}
    assert not any(event.kind == "run.succeeded" for event in previous.items)
    assert open_grant is None
    assert not edits
    assert len(turns) == 1
    assert not projects.repositories[0].parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "claude"])
async def test_only_declared_subgraph_steps_get_fresh_coding_worktrees(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "claude"],
) -> None:
    clock = AuthorityClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    projects, request = checkout(storage_dir.resolve())
    source = storage_dir / "workflow.py"
    project = f'repo="site", rev="{request.rev}"'
    loop = LOOP.replace("Harness.CODEX", f"Harness.{harness.upper()}")
    source.write_text(loop.replace('prompt="draft",', f'prompt="draft", {project},'))
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph)
    submission = DeployRequest(
        graph="workflow", ir=OpaqueObject(compiled.document), resources=()
    )
    database = Database(settings, observe_sqlite_serving=True)
    turns: list[str] = []
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    edits: list[tuple[Path, str]] = []

    def check_diagnostics() -> None:
        records = api_capture.reader.drain_records()
        diagnostics = json.dumps(records)
        assert all(isinstance(record.get("event"), str) for record in records)
        assert str(storage_dir) not in diagnostics
        assert "personal change" not in diagnostics
        assert "edit 1" not in diagnostics
        assert "edit 2" not in diagnostics

    answers = [
        '{"text":"seed"}',
        '{"text":"revise"}',
        '{"ok":false}',
        '{"text":"repeat"}',
        '{"ok":true}',
        '{"text":"verified"}',
    ]

    def edit(workspace: AgentWorkspace) -> None:
        data = workspace.root / "data"
        edits.append((workspace.root, data.read_text()))
        data.write_text(f"edit {len(edits)}\n")

    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        answers,
        turns,
        delivered,
        harness=harness,
        projects=projects,
        edit=edit,
    )
    app = service.application(preparer)

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", issued.cli_credential, asgi_app=app) as cli,
        ):
            await service.recover()
            version = (await cli.deploy("default", submission)).response
            pinned = TriggerRequest(
                params=OpaqueObject({}), graph_version=version.graph_version_id
            )
            run = (await cli.trigger("default", "workflow", pinned, "loop")).response
            assert isinstance(run, AcceptedRun)
            paths: list[str] = []
            async with running_worker(service):
                async with asyncio.timeout(90):
                    while "publish" not in paths:
                        paths.append((await delivered.get()).node_path)
                        check_diagnostics()
                    while True:
                        async with database.read_transaction() as reader:
                            status = await reader.scalar(
                                select(runs.c.status).where(runs.c.id == run.run_id[4:])
                            )
                        if status in ("succeeded", "failed", "cancelled"):
                            break
                        await asyncio.sleep(0.1)
            events = (await cli.list_run_events("default", run.run_id)).response
            assert "run.succeeded" in {event.kind for event in events.items}
            result = (await cli.get_run_result("default", run.run_id)).response
    finally:
        await database.close_sqlite_serving()

    check_diagnostics()
    assert result.output == {"text": "verified"}
    assert len(turns) == len(answers)
    assert "repeat" in turns[-1]
    assert len(edits) == 2
    assert edits[0][0] != edits[1][0]
    assert [initial for _, initial in edits] == ["original\n", "original\n"]
    for index, (root, _) in enumerate(edits, 1):
        assert f"+edit {index}" in root.with_suffix(".patch").read_text()
    assert (storage_dir / "demo" / "data").read_text() == "personal change\n"
