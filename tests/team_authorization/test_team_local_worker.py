import asyncio
import json
import os
import re
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.types import ASGIApp

from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.authentication import authentication_context
from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.db.connection import DatabaseSnapshotRejected
from kora.db.tables import attempt, attempt_dispatcher, node_instance, run
from kora.db.tables import worker as registration
from kora.db.team_authentication import TeamDirectory
from kora.engine.report_inputs import SummarySource
from kora.graph import CompiledGraph, compile_graph
from kora.ir.feedback import FeedbackTopics, feedback_config
from kora.ir.json import JsonObject
from kora.ir.structured_output import parse_structured_output
from kora.models.graphs import OpaqueObject
from kora.models.run_patches import RunPatches
from kora.models.run_result import RunResult
from kora.models.runs import RUN_PREFIX, AcceptedRun
from kora.models.team_http_worker import WorkerCommandResult
from kora.models.worker_claims import WorkerClaim
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.authentication.team_credentials import TeamCredentials
from kora.protocols.evidence import EvidenceScope
from kora.protocols.first_agent import FirstAgentMismatch, SummaryReference
from kora.protocols.time import SystemClock
from kora.standalone.agent_records import AgentRecords
from kora.standalone.feedback_report import checked_report
from kora.standalone.report_result import ReportRequest
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_local_inputs import LocalTeamRecords, local_request
from kora.standalone.team_server import (
    TeamServerSettings,
    build_team_server_apps,
    build_team_tls_context,
    read_team_server_settings,
)
from tests.api.support import lifespan
from tests.api.test_console_sessions import ORIGIN
from tests.engine.graph_inventory_cases import (
    complete_inventory,
    entries,
    inventory_arguments,
)
from tests.engine.graph_output_cases import output_document
from tests.engine.test_container_evidence import make_team_worker
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.vcs.git_support import git
from tests.plugins.vcs.test_personal_worktree import SKILL, checkout
from tests.team_authorization.local_peers import provision_peer
from tests.team_authorization.test_team_browser import CALLBACK, person
from tests.team_authorization.test_team_clients import grant
from tests.team_authorization.test_team_server_cli_and_worker import (
    api_capture,
    case,
    client,
    preparer,
    running_tls_server,
    signer,
    storage_dir,
    write_tls_material,
)
from tests.team_authorization.test_team_worker import BASE, PARAMS, TeamCase

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


def _workflow(harness: str, workspace: str, *, direct: bool = False) -> str:
    header = """from kora.graph import (
    FAIL_ATTEMPT, PARAMS, Coalesce, Constant, Copy, Export, Harness, Input,
    Project, Runtime, branch, graph, node, optional, subgraph,
)
from kora.policy import Retry, TriggerRule
from pydantic import BaseModel

class Note(BaseModel):
    text: str
"""
    seed = """
    seed = node.transform(
        "seed", inputs=[Input("p", PARAMS)],
        op=Project([Copy("text", "p.M1")]), output_schema=Note,
    )
"""
    graph = """
@graph(namespace="default",runtime=Runtime.LOCAL)
def feedback():
"""
    if direct:
        body = graph
    elif harness in ("pi", "claude"):
        body = (
            "@subgraph\ndef seed_body():"
            + seed
            + """
    emit = node.transform(
        "emit", inputs=[Input("value", seed.output)],
        op=Project([Copy("text","value.text")]),output_schema=Note,
    )
    branch(
        "check", inputs=[Input("value",seed.output)],
        when='inputs.value.text == "late"',
        then=emit, otherwise=FAIL_ATTEMPT,
    )
    return Export("result", emit.output)
"""
            + graph
            + """
    refined = node.subgraph("refine", body=seed_body, max_attempts=2)
    final = node.transform(
        "final", inputs=[Input("s", refined.result)],
        op=Project([Copy("text", "s.text")]), output_schema=Note,
    )
"""
        )
    else:
        body = (
            graph
            + seed
            + """
    chosen = node.transform(
        "chosen", inputs=[Input("s", seed.output)],
        op=Project([Copy("text", "s.text")]), output_schema=Note,
    )
    unused = node.transform(
        "unused", inputs=[Input("s", seed.output)],
        op=Project([Constant("text", "wrong")]), output_schema=Note,
    )
    branch("choice",inputs=[Input("s",seed.output)],when='inputs.s.text == "late"',
        then=chosen,otherwise=unused)
    final = node.transform(
        "final", inputs=[Input("x",optional(chosen.output)),
                         Input("y",optional(unused.output))],
        op=Project([Coalesce("text",["x.text","y.text"])]),
        trigger_rule=TriggerRule.ONE_SUCCESS,output_schema=Note,
    )
"""
        )
    source = "PARAMS" if direct else "final.output"
    return (
        header
        + body
        + f"""
    analyze = node.agent(
        "analyze", harness=Harness.{harness.upper()},
        {workspace}
        prompt="Investigate the delay",retry=Retry(max_attempts=2),
        inputs=[Input("note", {source})], output_schema=Note,
    )
"""
    )


_SIMPLE = """from kora.graph import (
    PARAMS, Harness, Input, Runtime, StructuredOutput, graph, node,
)
from pydantic import BaseModel

class Ids(BaseModel):
    ids: list[str]

@graph(namespace="default",runtime=Runtime.LOCAL)
def feedback():
    analyze = node.agent(
        "analyze", harness=Harness.CODEX, prompt="Find late deliveries",
        inputs=[Input("data",PARAMS)], output_schema=Ids,
    )
"""

_REPORT = """
    results = node.command(
        "results", cmd=["python","-m","kora.standalone.feedback_report"],
        inputs=[Input("data",PARAMS),Input("matches",analyze.summary)],
        outputs=[StructuredOutput("report")], output_file="report.json",
    )
"""


@dataclass(frozen=True, slots=True, repr=False)
class LiveTeam:
    workflow: TeamCase
    browser: httpx.AsyncClient
    operator: dict[str, str]
    viewer: dict[str, str]
    worker: asyncio.subprocess.Process
    scheduler: asyncio.Task[None]
    settings: TeamServerSettings

    async def start(self) -> str:
        _, version = await self.workflow.publish(self.browser, self.operator)
        response = await self.browser.post(
            BASE + "/runs",
            json={
                "params": {**PARAMS, "items": [{"id": "M1"}, {"id": "M2"}]},
                "graph_version": version,
            },
            headers=self.operator | {"idempotency-key": "live"},
        )
        assert response.status_code == 201, response.text
        return AcceptedRun.model_validate_json(response.content).run_id

    async def _wait_for_closure(self, run_id: str) -> None:
        db = self.workflow.service.database
        async with asyncio.timeout(45):
            while self.worker.returncode is None:
                async with db.read_snapshot() as reader:
                    state = await reader.scalar(
                        select(run.c.status).where(run.c.id == run_id)
                    )
                    if state in (
                        "succeeded",
                        "failed",
                        "cancelled",
                    ) and not await reader.scalar(
                        select(attempt_dispatcher.c.attempt_id)
                        .where(attempt_dispatcher.c.closed_at.is_(None))
                        .limit(1)
                    ):
                        break
                await asyncio.sleep(0.05)

    async def _describe_timeout(self, error: TimeoutError, run_id: str) -> None:
        stream = self.worker.stderr
        stderr = b""
        if stream is not None:
            try:
                async with asyncio.timeout(0.1):
                    stderr = await stream.read(4096)
            except TimeoutError:
                pass
        assert self.workflow.credential.token.encode() not in stderr
        assert b"offline-private-fixture-key" not in stderr
        fields = re.findall(
            rb'"(?:event|failure|reason)":"[a-zA-Z0-9_.]{1,80}"', stderr
        )
        error.add_note(
            f"worker_exit={self.worker.returncode} stderr_bytes={len(stderr)} "
            f"fields={fields[-6:]} scheduler_done={self.scheduler.done()}"
        )
        db = self.workflow.service.database
        try:
            async with asyncio.timeout(2), db.read_snapshot() as reader:
                result = await reader.execute(
                    select(
                        run.c.status.label("run"),
                        run.c.needs_scheduling,
                        node_instance.c.node_path,
                        node_instance.c.status.label("node"),
                        attempt.c.status.label("attempt"),
                        attempt.c.execution_state,
                        attempt.c.last_heartbeat_at,
                        attempt_dispatcher.c.mode.label("dispatcher"),
                        attempt_dispatcher.c.closed_at,
                    )
                    .select_from(run)
                    .outerjoin(node_instance, node_instance.c.run_id == run.c.id)
                    .outerjoin(
                        attempt, attempt.c.node_instance_id == node_instance.c.id
                    )
                    .outerjoin(
                        attempt_dispatcher,
                        attempt_dispatcher.c.attempt_id == attempt.c.id,
                    )
                    .where(run.c.id == run_id)
                    .order_by(node_instance.c.node_path, attempt.c.number)
                    .limit(12)
                )
                error.add_note(f"run_state={result.mappings().all()!r}"[:4096])
        except (TimeoutError, DatabaseSnapshotRejected, SQLAlchemyError) as failure:
            error.add_note(f"run_state_unavailable={type(failure).__name__}")

    async def finish(self, reference: str) -> set[tuple[str, str]]:
        db = self.workflow.service.database
        run_id = reference.removeprefix(RUN_PREFIX)
        try:
            await self._wait_for_closure(run_id)
        except TimeoutError as error:
            await self._describe_timeout(error, run_id)
            raise
        async with db.read_snapshot() as reader:
            rows = {
                (row.node_path, row.status)
                for row in (
                    await reader.execute(
                        select(node_instance.c.node_path, node_instance.c.status).where(
                            node_instance.c.run_id == run_id
                        )
                    )
                ).all()
            }
        assert self.worker.returncode is None, rows
        return rows

    async def result(self, reference: str) -> RunResult:
        saved = await self.browser.get(
            f"/api/v1/namespaces/default/runs/{reference}/result",
            headers=self.viewer,
        )
        assert saved.status_code == 200, saved.text
        return RunResult.model_validate_json(saved.content)


@pytest_asyncio.fixture
async def live(
    harness: str,
    scenario: str,
    case: TeamCase,
    tmp_path: Path,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    directory: TeamDirectory,
    client: OidcClient,
) -> AsyncGenerator[LiveTeam]:
    async with local_team(
        harness,
        scenario,
        case,
        tmp_path,
        preparer,
        api_capture,
        directory,
        client,
        store_patches=scenario == "branch" and harness == "pi",
    ) as team:
        yield team


@asynccontextmanager
async def local_team(
    harness: str,
    scenario: str,
    case: TeamCase,
    tmp_path: Path,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    directory: TeamDirectory,
    client: OidcClient,
    *,
    store_patches: bool = False,
    wrap_worker: Callable[[ASGIApp], ASGIApp] | None = None,
) -> AsyncGenerator[LiveTeam]:
    service = case.service
    db = service.database
    clock = SystemClock()
    assert isinstance(service.clock, AuthorityClock)
    service.clock.moment = clock.now()
    owner = await person(db, directory, "operator-local")
    await grant(db, directory, owner, service.namespace_id)
    ctx = replace(authentication_context(api_capture), clock=clock)
    token = await TeamCredentials(db, directory).issue(owner, "cli", ctx)
    viewer = await TeamCredentials(db, directory).issue(case.colleague, "cli", ctx)
    operator = {"authorization": "Bearer " + token.value}
    tls = write_tls_material(tmp_path)
    incarnation = service.identifiers.new()
    domain = service.identifiers.new()
    worker_id = case.credential.principal.owner
    workspace = ""
    projects: dict[str, str] = {}
    if scenario in ("branch", "patch", "handoff") and harness in ("pi", "claude"):
        repos, request = checkout(tmp_path)
        workspace = (
            f'repo="site", rev="{request.rev}", '
            f'images=["screen.png"], skills=["{SKILL}"],'
        )
        if harness == "claude":
            workspace += "mcp=True,"
        projects = {
            "KORA_TEAM_REPOSITORIES": json.dumps(
                {
                    "site": {
                        "path": str(repos.repositories[0].source),
                        "rev": request.rev,
                        "mcp": harness == "claude",
                    }
                }
            )
        }
    if scenario == "handoff":
        workspace = (
            f'repo="site", rev="HEAD", images=["screen.png"], skills=["{SKILL}"],'
        )
        projects = {
            "KORA_TEAM_REPOSITORIES": json.dumps(
                {"site": {"path": str(tmp_path / "demo"), "refs": ["HEAD"]}}
            ),
            "KORA_TEAM_COMMANDS": json.dumps(
                {
                    "suite": {
                        "argv": [
                            sys.executable,
                            "-c",
                            "from pathlib import Path; "
                            "assert Path('data').read_text().strip()=='tested'; "
                            "print('PASS')",
                        ],
                        "max_timeout_seconds": 600,
                    }
                }
            ),
        }
    settings = read_team_server_settings(
        {
            "KORA_DATABASE_URL": str(db.settings.url),
            "KORA_TEAM_STORAGE_DIR": str(tmp_path / "server-storage"),
            "KORA_TEAM_HTTPS_ORIGIN": ORIGIN,
            "KORA_TEAM_TLS_CERT_FILE": str(tls.cert_file),
            "KORA_TEAM_TLS_KEY_FILE": str(tls.key_file),
            "KORA_TEAM_WORKER_ID": worker_id,
            "KORA_TEAM_WORKER_HARNESS": harness,
            "KORA_TEAM_WORKER_INCARNATION_ID": incarnation,
            "KORA_TEAM_WORKER_EXECUTION_DOMAIN_ID": domain,
            "KORA_TEAM_WORKER_PORT": "0",
            **({"KORA_TEAM_STORE_PATCHES": "1"} if store_patches else {}),
            **projects,
        },
        host="127.0.0.1",
        port=8443,
    )
    path = tmp_path / "feedback.py"
    peer = provision_peer(
        tmp_path, harness, "branch" if scenario == "handoff" else scenario
    )
    options: tuple[str, ...] = ()
    selection = {"KORA_WORKER_HARNESS": harness}
    if harness == "claude":
        if scenario == "branch":
            options = ("--claude",)
            selection = {
                "KORA_WORKER_EXECUTABLE": str(
                    (peer / "claude").rename(tmp_path / "custom")
                )
            }
        elif scenario == "report":
            selection = {
                "KORA_PERSONAL_CLAUDE": str((peer / "claude").rename(tmp_path / "peer"))
            }
        elif scenario == "missing":
            (peer / "claude").unlink()
        elif scenario == "digest":
            (peer / "claude.sha256").write_text("0" * 64)
    if scenario == "handoff":
        path.write_text(
            _workflow(harness, workspace, direct=True)
            .replace("PARAMS, Coalesce", "PARAMS, VcsRef, Coalesce")
            .replace(
                'prompt="Investigate the delay"',
                'outputs=[VcsRef("change")],prompt="Investigate the delay"',
            )
            + '    verify = node.command("verify",profile="suite",\n'
            + "        workspace=analyze.change,timeout_seconds=300)\n"
        )
    elif scenario in ("branch", "patch"):
        path.write_text(_workflow(harness, workspace, direct=scenario == "patch"))
    else:
        path.write_text(
            _SIMPLE.replace("Harness.CODEX", f"Harness.{harness.upper()}")
            + (_REPORT if scenario == "report" else "")
        )
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    workflow = replace(case, ir=compiled.document)
    async with httpx.AsyncClient(trust_env=False) as transport:
        routes = team_routes(
            ORIGIN,
            ConsoleAssets(b"doc", {}),
            db,
            clock,
            replace(client, redirect_uri=ORIGIN + CALLBACK),
            transport,
        )
        apps = build_team_server_apps(
            settings,
            db,
            service.namespace_id,
            service.records.storage,
            clock,
            service.diagnostics,
            preparer,
            team=routes,
        )
        assert apps.worker is not None
        assert apps.scheduler is not None
        assert apps.controller is not None
        apps.controller.activate()
        async with (
            lifespan(apps.primary),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=apps.primary),
                base_url=ORIGIN,
                trust_env=False,
            ) as browser,
            running_tls_server(
                wrap_worker(apps.worker) if wrap_worker else apps.worker,
                build_team_tls_context(settings),
                0,
                service.diagnostics,
            ) as url,
        ):
            await apps.scheduler.recover()
            task = asyncio.create_task(apps.scheduler.run())
            worker = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-m",
                "kora",
                "worker",
                "--runtime",
                "local",
                *options,
                env={
                    "PATH": os.defpath,
                    "HOME": str(tmp_path),
                    "KORA_URL": url,
                    "KORA_CA_BUNDLE": str(tls.ca_bundle),
                    "KORA_WORKER_TOKEN": case.credential.token,
                    "KORA_WORKER_ID": worker_id,
                    **selection,
                    "ANTHROPIC_BASE_URL": "https://invalid.test",
                    "CLAUDE_CODE_OAUTH_TOKEN": "never-inherit",
                    "CLAUDE_CONFIG_DIR": str(tmp_path / "private-profile"),
                    "KORA_WORKER_AGENT_DIR": str(peer),
                    **projects,
                    "KORA_WORKER_INCARNATION_ID": incarnation,
                    "KORA_WORKER_EXECUTION_DOMAIN_ID": domain,
                    "KORA_WORKER_STATE_DIR": str(tmp_path / "state"),
                },
                start_new_session=True,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                async with asyncio.timeout(45):
                    while worker.returncode is None:
                        async with db.read_snapshot() as reader:
                            if await reader.scalar(
                                select(registration.c.id)
                            ) and await apps.controller.current_registration(
                                reader, False
                            ):
                                break
                        await asyncio.sleep(0.05)
                    assert worker.returncode is None, await worker.communicate()
                yield LiveTeam(
                    workflow,
                    browser,
                    operator,
                    {"authorization": "Bearer " + viewer.value},
                    worker,
                    task,
                    settings,
                )
            finally:
                if worker.returncode is None:
                    worker.terminate()
                try:
                    stdout, stderr = await asyncio.wait_for(worker.communicate(), 15)
                finally:
                    apps.scheduler.stop()
                    await task
                    apps.controller.drain()

                assert worker.returncode == 0, stderr.decode()
                assert not stdout
                assert case.credential.token.encode() not in stderr
                assert b"offline-private-fixture-key" not in stderr


async def _check_git_attempt(
    live: LiveTeam, reference: str, result: RunResult, tmp_path: Path, harness: str
) -> None:
    path = f"/api/v1/namespaces/default/runs/{reference}/patches"
    query = {"attempt_id": result.attempt_id, "offset": "0"}
    stored = harness == "pi"

    listing = await live.browser.get(path, headers=live.viewer)
    summary = await live.browser.get(path, headers=live.operator)
    page = await live.browser.get(path, headers=live.viewer, params=query)
    restricted = await live.browser.get(path, headers=live.operator, params=query)

    assert listing.status_code == summary.status_code == 200
    assert "+tested" not in result.model_dump_json()
    assert "no-store" in listing.headers["cache-control"]
    assert "no-store" in page.headers["cache-control"]
    patches = RunPatches.model_validate_json(listing.content)
    assert patches.chunk is None
    if harness == "codex":
        assert patches.items == ()
        assert page.status_code == restricted.status_code == 404
        return
    (item,) = patches.items
    (file,) = (tmp_path / "src" / "worktrees" / "demo").glob("*.patch")
    data = file.read_bytes()
    assert b"+tested" in data
    assert item.attempt_id == result.attempt_id
    assert item.node_path == "analyze"
    assert item.base_rev == git(tmp_path, "rev-parse", "HEAD", cwd=tmp_path / "demo")
    assert item.size_bytes == len(data)
    assert item.sha256 == sha256(data).hexdigest()
    assert not item.empty
    assert item.availability == ("available" if stored else "worker_only")
    assert restricted.status_code == 403
    (brief,) = RunPatches.model_validate_json(summary.content).items
    assert brief.sha256 == item.sha256
    assert brief.availability == ("restricted" if stored else "worker_only")
    if stored:
        assert page.status_code == 200
        downloaded = RunPatches.model_validate_json(page.content)
        assert downloaded.items == patches.items
        assert downloaded.chunk is not None
        assert downloaded.chunk.decode() == data
    else:
        assert page.status_code == 404
    assert (tmp_path / "demo" / "data").read_text() == "personal change\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
@pytest.mark.parametrize("scenario", ["branch"])
async def test_local_worker_executes_branch_over_tls(
    live: LiveTeam, tmp_path: Path, harness: str
) -> None:
    expected_tokens = 8 if harness == "pi" else 10

    reference = await live.start()
    rows = await live.finish(reference)
    result = await live.result(reference)

    assert result.output == {"text": "analyzed"}
    assert len(result.usage) == 1
    assert result.usage[0].billing_class == "api_key"
    assert result.usage[0].output_tokens == expected_tokens
    if harness == "claude":
        assert result.usage[0].model == "claude-sonnet-5-5"
        assert result.usage[0].reasoning_tokens == 2
        assert result.usage[0].reported_usd == "0.00125"
    trace_path = (
        f"/api/v1/namespaces/default/runs/{reference}"
        f"/attempts/{result.attempt_id}/trace"
    )
    for view, expected in (
        ("prompt", b"Investigate the delay"),
        ("raw_output", b"analyzed"),
        ("turns", b"analyzed"),
        ("outline", b"duration_ms"),
    ):
        trace = await live.browser.get(
            trace_path,
            params={"view": view},
            headers=live.viewer,
        )
        assert trace.status_code == 200, trace.text
        assert expected in trace.content
        assert b"offline-private-fixture-key" not in trace.content
    if harness == "codex":
        assert (tmp_path / "first").exists()
        assert ("unused", "skipped") in rows
    else:
        assert ("refine", "succeeded") in rows
    assert ("final", "succeeded") in rows
    await _check_git_attempt(live, reference, result, tmp_path, harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "claude"])
@pytest.mark.parametrize("scenario", ["report"])
async def test_local_worker_runs_feedback_report(live: LiveTeam) -> None:
    reference = await live.start()

    rows = await live.finish(reference)
    result = await live.result(reference)

    assert rows == {("analyze", "succeeded"), ("results", "succeeded")}
    assert result.output == {"selected": ["M1"]}
    assert len(result.usage) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "claude"])
@pytest.mark.parametrize("scenario", ["cancel"])
async def test_local_worker_closes_running_attempt_on_cancel(
    live: LiveTeam, tmp_path: Path
) -> None:
    reference = await live.start()
    path = f"/api/v1/namespaces/default/runs/{reference}/cancel"
    marker = tmp_path / "ready"
    async with asyncio.timeout(45):
        while not marker.is_file() or not marker.stat().st_size:
            assert live.worker.returncode is None
            await asyncio.sleep(0.05)
    pid = int(marker.read_text())
    os.kill(pid, 0)
    page = await live.browser.get(path + "-preview", headers=live.operator)

    cancellation = await live.browser.post(
        path, headers=live.operator, json={"revision": page.json()["revision"]}
    )
    rows = await live.finish(reference)
    preview = await live.browser.get(path + "-preview", headers=live.operator)

    assert cancellation.json()["status"] == "cancellation_requested"
    assert rows == {("analyze", "cancelled")}
    assert preview.json()["outstanding_attempts"] == 0
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude"])
@pytest.mark.parametrize("scenario", ["subscription", "digest", "missing"])
async def test_local_claude_refuses_wrong_account_or_unverified_binary(
    live: LiveTeam,
) -> None:
    reference = await live.start()

    rows = await live.finish(reference)
    async with live.workflow.service.database.read_snapshot() as reader:
        error = await reader.scalar(select(attempt.c.error_class))

    assert rows == {("analyze", "failed")}
    assert error == "harness_error"


_PREVIOUS = "01aaf8897496a9ee890cf6c852fb34a323759d1f2e7b7ea8fef6f2870f202b47"


def _report_claim(
    case: TeamCase, ports: tuple[str, ...], *, extended: bool = False
) -> tuple[LocalTeamRecords, WorkerClaim, ReportRequest]:
    worker, base, _ = make_team_worker("local", EvidenceScope.LEADER_GROUP_ENV_SWEEP)
    topics = None
    params: JsonObject = {"items": [{"id": "M1"}]}
    summary: JsonObject = {"ids": ["M1"]}
    if ports == ("groups",):
        names = ("billing", "damage" if extended else "delivery")
        topics = FeedbackTopics((), names, not extended)
        params = {"messages": [{"id": "M1", "customer_id": "C1", "text": "Late"}]}
        summary = {"groups": [{"topic": "billing", "message_ids": ["M1"]}]}
    digest = sha256(parse_structured_output(summary).canonical_bytes()).hexdigest()
    refs = tuple(
        SummaryReference(port, "agent_" + port, base.attempt_id, base.run_id, digest)
        for port in ports
    )
    source = SummarySource(
        base.run_id,
        base.execution_context.graph_version_id,
        "producer",
        refs,
        params,
        topics=topics,
    )
    if len(ports) == 1:
        source = replace(source, bound=source.bindings(), config=feedback_config())
    request = ReportRequest(source, {port: summary for port in ports})
    inventory = complete_inventory(inventory_arguments(output_document("command")))
    claim = base.model_copy(
        update={
            "node_path": source.node_path,
            "resolved_config": OpaqueObject(feedback_config()),
            "params": OpaqueObject(params),
            "execution_context": base.execution_context.model_copy(
                update={"kind": "command"}
            ),
            "input_bindings": OpaqueObject(source.bindings()),
            "output_contract": tuple(entries(inventory)),
            "execution_policy": OpaqueObject(
                {
                    "values": {"namespace": {}, "node": {"tool_policy": {}}},
                    "semantics": base.execution_context.execution_semantics,
                }
            ),
        }
    )

    class Records(AgentRecords):
        async def prepare_report(self, claim: WorkerClaim) -> ReportRequest:
            return request

    service = case.service
    records = Records(
        service.database, service.records.storage, service.clock, service.identifiers
    )
    return LocalTeamRecords(records, worker.installation, "codex", ()), claim, request


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ports", [("groups",), ("matches",), ("suggestions",), ("left", "right")]
)
async def test_local_report_reconstructs_previous_worker_request(
    case: TeamCase, api_capture: Capture, ports: tuple[str, ...]
) -> None:
    local, claim, request = _report_claim(case, ports)
    previous = request.source.report_request(claim.attempt_id, _PREVIOUS)
    digest = "sha256:" + sha256(previous).hexdigest()
    ctx = replace(
        context_for(api_capture),
        namespace_id=claim.namespace_id,
        run_id=claim.run_id,
        attempt_id=claim.attempt_id,
        request_digest=digest,
    )

    initial = await local.prepare(claim)
    current = local_request(claim, initial.inputs, "codex", ())
    sealed = await local.prepare(claim, seal_digest=digest)
    descriptor = await local.records.storage.save_request(ctx, claim, sealed.payload)
    reread = await local.prepare(claim, descriptor)
    output = checked_report(json.loads(reread.inputs.data))
    command = WorkerCommandResult(output=json.dumps(output), duration_ms=12)
    report, receipt = await local.save_command(ctx, claim, command, reread)

    assert initial.payload == current.payload != previous
    assert initial.inputs == sealed.inputs == reread.inputs
    assert sealed.payload == reread.payload == previous
    assert descriptor.digest == digest
    assert (
        report.validation_result["script_revision"]
        == receipt.validation_result["script_revision"]
        == _PREVIOUS
    )
    assert receipt.payload is not None
    saved = json.loads(receipt.payload)
    assert saved["commit"] == saved["base_commit"] == _PREVIOUS
    with pytest.raises(FirstAgentMismatch):
        await local.save_command(ctx, claim, command, initial)
    with pytest.raises(FirstAgentMismatch):
        await local.prepare(
            claim, descriptor.model_copy(update={"digest": "sha256:" + "0" * 64})
        )
    with pytest.raises(FirstAgentMismatch):
        await local.prepare(
            claim, seal_digest="sha256:" + sha256(previous + b" ").hexdigest()
        )


@pytest.mark.asyncio
async def test_previous_worker_cannot_seal_new_schema_even_for_billing(
    case: TeamCase,
) -> None:
    local, claim, request = _report_claim(case, ("groups",), extended=True)
    previous = request.source.report_request(claim.attempt_id, _PREVIOUS)
    digest = "sha256:" + sha256(previous).hexdigest()

    initial = await local.prepare(claim)
    current = local_request(claim, initial.inputs, "codex", ())
    sealed = await local.prepare(
        claim, seal_digest="sha256:" + sha256(current.payload).hexdigest()
    )

    assert initial.payload == sealed.payload == current.payload
    with pytest.raises(FirstAgentMismatch):
        await local.prepare(claim, seal_digest=digest)


@pytest.mark.asyncio
@pytest.mark.parametrize(("harness", "scenario"), [("pi", "handoff")])
async def test_local_team_pins_worker_head_and_checks_change_over_tls(
    live: LiveTeam, tmp_path: Path
) -> None:
    head = git(tmp_path, "rev-parse", "HEAD", cwd=tmp_path / "demo")

    reference = await live.start()
    rows = await live.finish(reference)
    result = await live.result(reference)
    directories = [
        entry
        for entry in (tmp_path / "src" / "worktrees" / "demo").glob("kora-*")
        if entry.is_dir()
    ]

    assert rows == {("analyze", "succeeded"), ("verify", "succeeded")}
    assert result.output["passed"] is True
    assert result.output["base_commit"] == head != result.output["change_commit"]
    assert len(directories) == 2
    assert all((item / "data").read_text().strip() == "tested" for item in directories)
    assert (tmp_path / "demo" / "data").read_text() == "personal change\n"
    assert "PASS" in str(result.output["stdout_tail"])
