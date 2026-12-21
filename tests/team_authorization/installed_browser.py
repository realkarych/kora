import asyncio
import json
import re
import shutil
import socket
import ssl
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from unittest.mock import create_autospec

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from httpx import AsyncClient
from sqlalchemy import insert, select, update

from kora.api import console_assets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.team_routes import TokenReceipt
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import approval_request, graph, wait
from kora.db.team_authentication import TeamDirectory
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject, parse_json_object
from kora.models.graphs import DeployResponse
from kora.models.launchable_graphs import LaunchableGraph
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import GrantBinding
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_service import TeamService
from kora.standalone.team_worker import CancelledTurn, TeamTurn, TeamWorker
from tests.api.console_browser_children import adopt_fixture_children, run_node
from tests.api.console_browser_fixture import browser_environment, send_json
from tests.api.test_action_status import SHA, save_created_action
from tests.api.test_console_sessions import LOGOUT
from tests.cli.process import kora
from tests.cli.test_compile_command import compile_json
from tests.client.support import BOUND, ReadyServer, TlsMaterial, write_tls_material
from tests.db.seed import Seeder
from tests.plugins.authentication.test_oidc import SUBJECT, issued
from tests.plugins.vcs.git_support import git
from tests.team_authorization.test_git_release import EXAMPLES, SOURCE, commit, extract
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    CODE,
    LOGIN,
    TOKENS,
    mutation,
    sign_in_query,
)
from tests.team_authorization.test_team_worker import (
    ANSWER,
    PARAMS,
    RecordedSupervisor,
    TeamCase,
    api_capture,
    case,
    client,
    preparer,
    signer,
    storage_dir,
)

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]
DRIVER = EXAMPLES.parent / "web/tests/browser/team-release.ts"


class PinnedSupervisor(RecordedSupervisor):
    async def run(
        self,
        payload: bytes,
        grant: GrantBinding,
        history: GrantHistorySnapshot,
        *,
        deadline: float,
        stop: asyncio.Event,
        authorize: Callable[[], Awaitable[None]],
    ) -> TeamTurn | CancelledTurn:
        rendered = ObjectReader(payload.decode(), allow_whitespace=True).object()[
            "rendered"
        ]
        prompt = rendered.get("prompt") if isinstance(rendered, dict) else None
        if not isinstance(prompt, str) or not prompt.startswith(
            "Review and classify each"
        ):
            pytest.fail("Worker did not receive the selected version", pytrace=False)
        return await super().run(
            payload, grant, history, deadline=deadline, stop=stop, authorize=authorize
        )


@dataclass(repr=False)
class IdentityProvider:
    client: OidcClient
    signer: RSAPrivateKey
    pending: dict[str, str] | None = None
    private: set[str] = field(default_factory=set[str])

    def allow(self, nonce: str, subject: str) -> None:
        assert self.pending is None
        if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", nonce):
            pytest.fail("Unexpected OIDC challenge", pytrace=False)
        self.pending = issued(self.signer, nonce, {"sub": subject})
        self.private.update(
            (nonce, self.pending["id_token"], self.pending["access_token"])
        )

    def exchange(
        self,
        request: httpx.Request,
        *,
        stream: bool,
        auth: None,
        follow_redirects: bool,
    ) -> httpx.Response:
        assert stream
        assert auth is None
        assert not follow_redirects
        assert request.method == "POST"
        assert request.url == self.client.token_endpoint
        reply, self.pending = self.pending, None
        assert reply is not None
        return httpx.Response(200, json=reply)


@dataclass(repr=False)
class Console:
    origin: str
    tls: TlsMaterial
    provider: IdentityProvider

    def environment(self, token: str) -> dict[str, str]:
        return {
            "KORA_URL": self.origin,
            "KORA_NAMESPACE": "default",
            "KORA_CA_BUNDLE": str(self.tls.authority),
            "KORA_TOKEN": token,
        }

    async def editor(self) -> str:
        context = ssl.create_default_context(cafile=str(self.tls.authority))
        async with AsyncClient(
            base_url=self.origin, verify=context, trust_env=False
        ) as browser:
            query = sign_in_query(await browser.get(LOGIN))
            self.provider.allow(query["nonce"], SUBJECT)
            response = await browser.get(
                CALLBACK, params={"state": query["state"], "code": CODE}
            )
            assert response.status_code == 303
            token = await browser.post(
                TOKENS, headers=mutation(browser), json={"purpose": "cli"}
            )
            receipt = TokenReceipt.model_validate_json(token.content)
            ended = await browser.delete(LOGOUT, headers=mutation(browser))
            assert ended.status_code == 204
            return receipt.token


@asynccontextmanager
async def serving(
    service: TeamService,
    preparer: DeploymentPreparer,
    tls: TlsMaterial,
    provider: IdentityProvider,
) -> AsyncGenerator[Console]:
    package = Path(console_assets.__file__).resolve().parent
    assert package.is_relative_to(Path(sys.prefix).resolve())
    assets = console_assets.load_console_assets(package / "static")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
        transport = create_autospec(AsyncClient, instance=True)
        transport.send.side_effect = provider.exchange
        routes = team_routes(
            origin,
            assets,
            service.database,
            service.clock,
            replace(provider.client, redirect_uri=origin + CALLBACK),
            transport,
        )
        server = ReadyServer(
            uvicorn.Config(
                await service.application(preparer, routes),
                log_config=None,
                access_log=False,
                interface="asgi3",
                http="h11",
                proxy_headers=False,
                ssl_certfile=str(tls.certificate),
                ssl_keyfile=str(tls.key),
            )
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            await asyncio.wait_for(server.ready.wait(), BOUND)
            assert server.started
            yield Console(origin, tls, provider)
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, BOUND)


async def publish(
    repo: Path, source: bytes, console: Console, token: str
) -> DeployResponse:
    revision = commit(repo, source)
    released = extract(repo, revision)
    assert released.returncode == 0
    target = repo / "release.py"
    target.write_bytes(released.stdout)
    compiled = await compile_json(target)
    assert compiled.code == 0
    document = repo / "graph.json"
    document.write_bytes(compiled.stdout)
    result = await kora(
        ["deploy", str(document), "--json"],
        console.environment(token),
    )
    assert result.code == 0
    return DeployResponse.model_validate_json(result.stdout)


async def rollback(console: Console, token: str, selected: str, restored: str) -> None:
    result = await kora(
        [
            "set-default",
            "feedback",
            "--namespace",
            "default",
            "--graph-version",
            restored,
            "--expected-graph-version",
            selected,
            "--json",
        ],
        console.environment(token),
    )

    assert result.code == 0
    assert LaunchableGraph.model_validate_json(result.stdout) == LaunchableGraph(
        graph="feedback", number=1, graph_version_id=restored
    )


@dataclass(frozen=True, repr=False)
class Launch:
    worker: TeamWorker
    token: str


@dataclass(frozen=True, repr=False)
class Saved:
    run: str
    digest: str
    artifact: str


async def recorded_draft(service: TeamService) -> str:
    async with service.database.transaction() as writer:
        seed = Seeder(writer)
        pipeline = await seed.graph(service.namespace_id, "draft_history")
        version = await seed.graph_version(pipeline)
        stopped = await seed.run(
            service.namespace_id,
            pipeline,
            version,
            status="failed",
            needs_scheduling=False,
        )
        node = await seed.node(stopped, "review", status="succeeded")
        timer, approval = seed.new_id(), seed.new_id()
        await writer.execute(
            insert(wait).values(
                id=timer,
                node_instance_id=node,
                kind="approval",
                status="resolved",
                observation={"bound_commit_sha": SHA},
                **seed.stamps(),
            )
        )
        await writer.execute(
            insert(approval_request).values(
                id=approval,
                node_instance_id=node,
                wait_id=timer,
                channel="inbox",
                status="approved",
                bound_commit_sha=SHA,
                observed_head_sha=SHA,
                form={},
                run_cost={},
                response={},
                **seed.stamps(),
            )
        )
    await save_created_action(service.database, [approval])
    return "run_" + stopped


async def visit(
    console: Console,
    root: Path,
    action: Launch | Saved,
    *,
    selected: str,
    restored: str,
    draft_run: str | None = None,
) -> Saved:
    node = shutil.which("node")
    assert node is not None
    root.mkdir(mode=0o700)
    observed: list[Saved] = []
    started = asyncio.Event()
    completed = asyncio.Event()

    async def exchange(process: asyncio.subprocess.Process, _: int | None) -> None:
        reader, writer = process.stdout, process.stdin
        assert reader is not None
        assert writer is not None

        async def receive(expected: str) -> JsonObject:
            try:
                async with asyncio.timeout(45):
                    line = await reader.readline()
            except TimeoutError:
                pytest.fail(f"Browser did not reach {expected}", pytrace=False)
            if not line or len(line) > 1024:
                pytest.fail("Browser exchange interrupted", pytrace=False)
            data = parse_json_object(json.loads(line))
            if data.get("type") == "failed":
                stage = data.get("stage")
                if isinstance(stage, str) and re.fullmatch("[a-z-]{1,32}", stage):
                    pytest.fail(f"Browser failed at {stage}", pytrace=False)
            assert data.get("type") == expected
            return data

        async def login(subject: str) -> None:
            nonce = (await receive("login")).get("nonce")
            assert isinstance(nonce, str)
            console.provider.allow(nonce, subject)
            await send_json(writer, {"code": CODE})

        await send_json(
            writer,
            {
                "origin": console.origin,
                "authority": str(console.tls.authority),
                "selected": selected,
                "restored": restored,
                "input": dict(PARAMS),
                "answer": dict(ANSWER),
                "run": action.run if isinstance(action, Saved) else None,
                "draft_run": draft_run,
            },
        )
        await login("colleague")
        if isinstance(action, Launch):
            await receive("selected")
            await rollback(console, action.token, selected, restored)
            await send_json(writer, {"type": "rolled-back"})
            await receive("started")
            started.set()
            await completed.wait()
            await send_json(writer, {"type": "completed"})
        evidence = await receive("result")
        run, digest = evidence.get("run"), evidence.get("digest")
        assert isinstance(run, str)
        assert re.fullmatch("run_[0-9A-HJKMNP-TV-Z]{26}", run)
        assert isinstance(digest, str)
        assert re.fullmatch("[a-f0-9]{64}", digest)
        artifact = evidence.get("artifact")
        assert isinstance(artifact, str)
        assert re.fullmatch("[a-f0-9]{64}", artifact)
        observed.append(Saved(run, digest, artifact))
        if isinstance(action, Saved):
            await login(SUBJECT)
            denied = await receive("denied")
            assert denied.get("artifact") == artifact
        await receive("closed")
        assert await reader.readline() == b""

    environment = browser_environment(root) | {"TMPDIR": str(root)}
    async with asyncio.TaskGroup() as group:
        driver = group.create_task(
            run_node(node, DRIVER, (), root, environment, exchange)
        )
        if isinstance(action, Launch):
            await started.wait()
            await action.worker.run_once()
            completed.set()
    code, stderr = driver.result()
    assert code == 0
    if stderr:
        pytest.fail("Unexpected browser diagnostics", pytrace=False)
    assert console.provider.pending is None
    return observed[0]


@pytest.mark.asyncio
async def test_team_publishes_and_runs_in_chromium(
    case: TeamCase,
    storage_dir: Path,
    directory: TeamDirectory,
    signer: RSAPrivateKey,
    client: OidcClient,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> None:
    adopt_fixture_children()
    service = case.service
    runner = PinnedSupervisor(case.runner.worker, case.runner.installation, ANSWER)
    provider = IdentityProvider(client, signer)
    tls = write_tls_material(storage_dir)
    repo = storage_dir / "source"
    (repo / SOURCE).parent.mkdir(parents=True)
    git(repo, "init", cwd=repo)
    original = (EXAMPLES / "feedback/graph.py").read_bytes()
    changed = original.replace(b"Classify each", b"Review and classify each")
    async with service.database.transaction() as writer:
        await writer.execute(
            update(directory.membership)
            .where(directory.membership.c.owner_id == case.colleague)
            .values(operator=True)
        )

    async with (
        service.worker(
            case.credential, runner.installation, runner.worker, runner
        ) as worker,
        serving(service, preparer, tls, provider) as console,
    ):
        token = await console.editor()
        first = await publish(repo, original, console, token)
        second = await publish(repo, changed, console, token)
        assert (first.number, second.number) == (1, 2)
        assert first.graph_version_id != second.graph_version_id
        async with service.database.transaction() as writer:
            graph_id = await writer.scalar(select(graph.c.id))
            assert isinstance(graph_id, str)
        await case.enable(graph_id, True)
        saved = await visit(
            console,
            storage_dir / "launch",
            Launch(worker, token),
            selected=second.graph_version_id,
            restored=first.graph_version_id,
        )
    draft_run = await recorded_draft(service)
    await service.database.close()
    database = Database(service.database.settings)
    try:
        restarted = TeamService(
            database,
            service.namespace_id,
            storage_dir / "store",
            service.clock,
            service.diagnostics,
        )
        async with serving(restarted, preparer, tls, provider) as reopened:
            after = await visit(
                reopened,
                storage_dir / "read",
                saved,
                draft_run=draft_run,
                selected=second.graph_version_id,
                restored=first.graph_version_id,
            )
    finally:
        await database.close()

    assert after == saved
    assert runner.turns == 1
    assert not worker.execution.confirmed()
    api_capture.finish()
    diagnostics = api_capture.reader.data
    assert len(diagnostics) > 0
    private = [token, CODE, *provider.private, *ANSWER.values(), *PARAMS.values()]
    if any(value.encode() in diagnostics for value in private):
        pytest.fail("Private browser data in diagnostics", pytrace=False)
