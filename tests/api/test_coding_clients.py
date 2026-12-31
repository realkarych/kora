import asyncio
import json
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.ir.agent_workspace import PersonalHarness
from kora.ir.json import JsonObject
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from tests.api.deployment_cases import preparer, write_graph
from tests.api.personal_mcp import running_worker, saved_result, tool, tools
from tests.api.support import api_capture, storage_dir
from tests.api.test_report_scenario import recorded_service
from tests.cli.process import kora
from tests.cli.test_compile_coding import graph_source
from tests.client.support import running_app
from tests.engine.graph_output_cases import child
from tests.plugins.vcs.test_personal_worktree import checkout

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["pi", "claude"])
async def test_cli_and_mcp_deploy_and_start_an_agent_in_a_registered_repository(
    harness: PersonalHarness,
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    cli = issued.cli_credential
    assert cli is not None
    projects, request = checkout(storage_dir.resolve())
    source = tmp_path / "graph.py"
    source.write_text(graph_source(harness, {"repo": "site", "rev": request.rev}))
    turns: list[str] = []
    edited: list[AgentWorkspace] = []
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        ['{"tested":true}'] * 3,
        turns,
        delivered,
        harness=harness,
        projects=projects,
        edit=edited.append,
    )
    target: JsonObject = {"namespace": "default", "graph": "repair"}

    try:
        async with (
            running_app(service.application(preparer)) as origin,
            tools(
                origin, issued, "authoring", str(projects.repositories[0].source)
            ) as author,
            tools(
                origin, issued, "operating", str(projects.repositories[0].source)
            ) as operator,
        ):
            await service.recover()
            compiled = await author.compile(source)
            document = child(compiled, "structuredContent")
            plan = write_graph(tmp_path, "graph.json", document)
            await tool(author, "kora_deploy", {"path": str(plan)})
            env = {"KORA_URL": origin, "KORA_TOKEN": cli, "KORA_NAMESPACE": "default"}
            async with running_worker(service):
                result = await kora(["run", str(plan), "--json"], env)
                assert result.code == 0, result.stderr
                report = RunResult.model_validate_json(result.stdout)
                claims = [await asyncio.wait_for(delivered.get(), 40)]
                card = await tool(operator, "kora_launchable_graphs", target)
                launched = AcceptedRun.model_validate(
                    await tool(
                        operator,
                        "kora_trigger",
                        {
                            **target,
                            "graph_version": report.graph_version_id,
                            "idempotency_key": "mcp-start",
                            "params": {},
                        },
                    )
                )
                claims.append(await asyncio.wait_for(delivered.get(), 40))
                default = await kora(["trigger", "repair", "--json"], env)
                assert default.code == 0, default.stderr
                triggered = AcceptedRun.model_validate_json(default.stdout)
                claims.append(await asyncio.wait_for(delivered.get(), 40))
            via_mcp = RunResult.model_validate(
                await saved_result(operator, launched.run_id)
            )
            via_cli = RunResult.model_validate(
                await saved_result(operator, triggered.run_id)
            )
            saved = RunResult.model_validate(
                await saved_result(operator, report.run_id)
            )
            preview = await kora(["worktrees", "prune", "--dry-run", "--json"], env)
            await tool(
                operator, "kora_prune_worktrees", {"dry_run": True}, error="API005"
            )
    finally:
        await database.close_sqlite_serving()

    assert all(claim.resolved_config["harness"] == harness for claim in claims)
    assert preview.code == 0, preview.stderr
    assert json.loads(preview.stdout) == {"worktrees": 3, "dry_run": True}
    assert len(turns) == len(edited) == 3
    assert len({item.root for item in edited}) == 3
    assert via_mcp.output == via_cli.output == report.output
    assert (
        via_mcp.graph_version_id == via_cli.graph_version_id == report.graph_version_id
    )
    assert saved == report
    assert report.output == {"tested": True}
    assert card["graph_version_id"] == report.graph_version_id
    assert all(item.root.with_suffix(".patch").read_bytes() == b"" for item in edited)
