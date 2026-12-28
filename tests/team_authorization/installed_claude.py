import sys
from collections.abc import AsyncGenerator
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.authentication import authentication_context
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import artifact_version, attempt, usage_record
from kora.db.team_authentication import TeamDirectory
from kora.graph import CompiledGraph, compile_graph
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.harness.claude import personal, personal_stream
from kora.protocols.time import SystemClock
from kora.standalone.agent_installation import AgentInstallation
from kora.standalone.personal_installation import (
    prepare_personal_files,
    selected_runtime,
)
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_server import build_team_server_apps
from tests.api.support import lifespan
from tests.api.test_console_sessions import ORIGIN
from tests.engine.graph_output_cases import child
from tests.plugins.vcs.git_support import git
from tests.team_authorization.test_git_release import EXAMPLES, SOURCE, commit, extract
from tests.team_authorization.test_team_browser import CALLBACK
from tests.team_authorization.test_team_local_worker import (
    LiveTeam,
    api_capture,
    case,
    client,
    live,
    local_team,
    preparer,
    signer,
    storage_dir,
    test_local_claude_refuses_wrong_account_or_unverified_binary,
)
from tests.team_authorization.test_team_local_worker import (
    test_local_worker_closes_running_attempt_on_cancel as check_cancellation,
)
from tests.team_authorization.test_team_worker import ANSWER, BASE, PARAMS, TeamCase

__all__ = [
    "api_capture",
    "case",
    "client",
    "live",
    "preparer",
    "signer",
    "storage_dir",
    "test_local_claude_refuses_wrong_account_or_unverified_binary",
]


@pytest_asyncio.fixture(autouse=True)
async def installed_wheel(api_capture: Capture) -> AsyncGenerator[None]:
    files = prepare_personal_files(Path(sys.prefix), *selected_runtime())
    package = Path(files.site) / "kora/plugins/harness/claude"
    owner = AgentInstallation(SystemClock(), api_capture.diagnostics)
    try:
        await owner.verify(files)
        owner.require_live()
        assert Path(personal.__file__) == package / "personal.py"
        assert Path(personal_stream.__file__) == package / "personal_stream.py"
        yield
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_selected_release_survives_restart(
    case: TeamCase,
    tmp_path: Path,
    storage_dir: Path,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    directory: TeamDirectory,
    client: OidcClient,
) -> None:
    git(storage_dir, "init", cwd=storage_dir)
    (storage_dir / SOURCE).parent.mkdir()
    source = (EXAMPLES / "feedback/graph.py").read_text()
    revision = commit(
        storage_dir, source.replace("Harness.CODEX", "Harness.CLAUDE").encode()
    )
    released = extract(storage_dir, revision)
    assert released.returncode == 0
    graph = storage_dir / "released.py"
    graph.write_bytes(released.stdout)
    compiled = compile_graph(graph)
    assert isinstance(compiled, CompiledGraph)
    workflow = replace(case, ir=compiled.document)
    service = case.service
    async with local_team(
        "claude", "feedback", case, tmp_path, preparer, api_capture, directory, client
    ) as team:
        _, version = await workflow.publish(team.browser, team.operator)
        child(workflow.ir, "graph", "nodes", "triage", "config")["prompt"] = "Later"
        _, later = await workflow.publish(team.browser, team.operator)
        body = {"params": PARAMS, "graph_version": version}
        path = BASE + "/runs"
        headers = team.operator | {"idempotency-key": "selected"}

        started = await team.browser.post(path, headers=headers, json=body)
        replay = await team.browser.post(path, headers=headers, json=body)
        run = AcceptedRun.model_validate_json(started.content).run_id
        rows = await team.finish(run)
        saved = await team.result(run)
        result = f"/api/v1/namespaces/default/runs/{run}/result"
        denied = await team.browser.get(result, headers=team.operator)

        assert version != later
        assert started.status_code == 201
        assert replay.status_code == 200
        assert replay.content == started.content
        assert rows == {("triage", "succeeded")}
        assert (tmp_path / "received").is_file()
        assert denied.status_code == 403
        assert saved.graph_version_id == version
        assert saved.output == ANSWER
        (usage,) = saved.usage
        assert usage.billing_class == "api_key"
        assert usage.model == personal_stream.MODEL
        assert (usage.input_tokens, usage.output_tokens) == (50, 10)
    clock = SystemClock()
    database = Database(service.database.settings)
    try:
        async with httpx.AsyncClient(trust_env=False) as transport:
            routes = team_routes(
                ORIGIN,
                ConsoleAssets(b"doc", {}),
                database,
                clock,
                replace(client, redirect_uri=ORIGIN + CALLBACK),
                transport,
            )
            apps = build_team_server_apps(
                replace(team.settings, worker_binding=None, worker_port=None),
                database,
                service.namespace_id,
                service.records.storage,
                clock,
                service.diagnostics,
                preparer,
                team=routes,
            )
            async with (
                lifespan(apps.primary),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=apps.primary),
                    base_url=ORIGIN,
                    trust_env=False,
                ) as browser,
            ):
                viewer = await routes.issue(
                    case.colleague, "cli", authentication_context(api_capture)
                )
                reopened = await browser.get(
                    result, headers={"authorization": "Bearer " + viewer.token}
                )
                refused = await browser.post(
                    path,
                    headers=team.operator | {"idempotency-key": "restart"},
                    json=body,
                )
    finally:
        await database.close()

    assert reopened.status_code == 200
    assert RunResult.model_validate_json(reopened.content) == saved
    assert refused.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude"])
@pytest.mark.parametrize("scenario", ["malformed"])
async def test_malformed_answer_keeps_usage_and_releases_the_worker(
    live: LiveTeam,
) -> None:
    workflow, browser = live.workflow, live.browser
    _, version = await workflow.publish(browser, live.operator)
    failed = await workflow.start(browser, live.operator, version)

    rows = await live.finish(failed)
    refused = await browser.get(
        f"/api/v1/namespaces/default/runs/{failed}/result", headers=live.viewer
    )
    async with workflow.service.database.read_snapshot() as reader:
        state = (
            await reader.execute(
                select(attempt.c.error_class, attempt.c.current_dispatcher_open)
            )
        ).one()
        published = await reader.scalar(
            select(func.count()).select_from(artifact_version)
        )
        usage = await reader.scalar(select(func.count()).select_from(usage_record))
    retry = await workflow.start(browser, live.operator, version, key="recovered")
    recovered = await live.finish(retry)
    saved = await live.result(retry)

    assert rows == {("analyze", "failed")}
    assert refused.status_code == 409
    assert state == ("artifact_invalid", False)
    assert published == 0
    assert usage == 1
    assert recovered == {("analyze", "succeeded")}
    assert saved.output == {"ids": ["M1"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude"])
@pytest.mark.parametrize("scenario", ["cancel"])
async def test_cancelled_worker_releases_the_peer(
    live: LiveTeam, tmp_path: Path
) -> None:
    await check_cancellation(live, tmp_path)
