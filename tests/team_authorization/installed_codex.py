import asyncio
import hmac
import json
import os
import subprocess
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update

from kora.api.agent_execution import AgentExecutionRefused
from kora.db.connection import Database
from kora.db.tables import artifact_version, attempt, usage_record
from kora.db.team_authentication import TeamDirectory
from kora.ir.graph_json import ObjectReader
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.plugins.runtime.local.team_codex import (
    MODEL,
    OfflineEndpoint,
    isolated_launch,
)
from kora.plugins.runtime.local.team_pi import isolated_pi_launch
from kora.protocols.lifetime import ProcessRegistration
from kora.runner.identity import IdentityState, NativeIdentityReader
from kora.standalone.team_service import TeamService
from kora.standalone.team_worker import TeamWorker
from tests.api.support import lifespan
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.api.test_launchable_graphs import PATH
from tests.cli.test_compile_command import compile_json
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.test_oidc import SUBJECT
from tests.plugins.harness.codex.owned_loopback import OwnedLoopback
from tests.plugins.vcs.git_support import git
from tests.team_authorization.test_git_release import EXAMPLES, SOURCE, commit, extract
from tests.team_authorization.test_team_browser import mutation
from tests.team_authorization.test_team_worker import (
    ANSWER,
    BASE,
    PARAMS,
    TeamCase,
    api_capture,
    case,
    client,
    preparer,
    signer,
    storage_dir,
)

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


def reply(answer: dict[str, str], *, malformed: bool = False) -> bytes:
    identity = {
        "type": "message",
        "id": "message",
        "role": "assistant",
        "phase": "final_answer",
    }
    text = "invalid output" if malformed else json.dumps(answer)
    events: list[dict[str, object]] = [
        {"type": "response.created", "response": {"id": "offline"}},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**identity, "content": []},
        },
        {
            "type": "response.output_text.delta",
            "item_id": "message",
            "output_index": 0,
            "content_index": 0,
            "delta": text,
        },
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {**identity, "content": [{"type": "output_text", "text": text}]},
        },
        {
            "type": "response.completed",
            "response": {
                "id": "offline",
                "status": "completed",
                "model": MODEL,
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "total_tokens": 110,
                },
            },
        },
    ]
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()


@dataclass
class Peer:
    fault: str = ""
    before: Callable[[], Awaitable[None]] | None = None
    turns: int = 0
    probes: int = 0
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)

    @asynccontextmanager
    async def serve(self, credential: str) -> AsyncGenerator[OfflineEndpoint]:
        accepted = asyncio.Event()
        loop = asyncio.get_running_loop()

        async def exchange(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            async with asyncio.timeout(30):
                request = await reader.readuntil(b"\r\n\r\n")
                first, *lines = request.strip().split(b"\r\n")
                assert first == b"POST /v1/responses HTTP/1.1"
                headers = {
                    key.lower(): value
                    for key, value in (line.split(b": ", 1) for line in lines)
                }
                assert not accepted.is_set()
                if not hmac.compare_digest(
                    headers[b"authorization"], b"Bearer " + credential.encode()
                ):
                    raise AssertionError("wrong credential")
                size = int(headers[b"content-length"])
                assert 0 < size < 1 << 20
                data = await reader.readexactly(size)
                body = json.loads(data)
                assert body["model"] == MODEL
                prompt = body["input"][-1]["content"][-1]["text"]
                assert isinstance(prompt, str)
                if prompt.startswith("Output JSON schema\n"):
                    schema, prompt = prompt.removeprefix("Output JSON schema\n").split(
                        "\n\n", 1
                    )
                    assert json.loads(schema)["type"] == "object"
                    assert not body.get("tools")
                if self.fault != "unauthenticated":
                    accepted.set()
                if prompt.startswith("Kora offline qualification "):
                    self.probes += 1
                    challenge = prompt.split()[-1]
                    answer = {
                        "challenge": "wrong" if self.fault == "probe" else challenge
                    }
                else:
                    assert json.loads(prompt.split("Input data (JSON)\n")[1]) == PARAMS
                    self.turns += 1
                    self.entered.set()
                    if self.fault == "cancel":
                        await reader.read(1)
                        return
                    if self.fault == "revoke":
                        await self.released.wait()
                    answer = ANSWER
                response = reply(
                    answer, malformed=self.fault == "malformed" and self.turns == 1
                )
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    b"Connection: close\r\nContent-Length: "
                    + str(len(response)).encode()
                    + b"\r\n\r\n"
                    + response
                )
                await writer.drain()

        server = OwnedLoopback(exchange, loop.time() + 60)
        try:
            if self.before is not None:
                await self.before()
            yield OfflineEndpoint(server.port, accepted)
        finally:
            await server.close(loop.time() + 5)
            assert server.settled_connection_count is not None


@asynccontextmanager
async def installed(
    case: TeamCase, root: Path, peer: Peer
) -> AsyncGenerator[TeamWorker]:
    if os.getpgrp() != os.getpid():
        os.setpgid(0, 0)
    async with case.service.offline_worker(
        case.credential,
        executable=Path(
            os.environ[f"KORA_TEST_TEAM_{case.service.harness.upper()}"]
        ).resolve(strict=True),
        registry=root.resolve() / "registry",
        responses=peer.serve,
    ) as running:
        yield running


@asynccontextmanager
async def console(case: TeamCase) -> AsyncGenerator[AsyncClient]:
    app = await case.routes(case.service)
    async with (
        lifespan(app),
        AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):
        yield browser


async def published(
    case: TeamCase, browser: AsyncClient, root: Path
) -> tuple[str, dict[str, str]]:
    git(root, "init", cwd=root)
    (root / SOURCE).parent.mkdir()
    source = (EXAMPLES / "feedback/graph.py").read_bytes()
    if case.service.harness == "pi":
        source = source.replace(b'harness="codex"', b'harness="pi"')
    revision = commit(root, source)
    extracted = extract(root, revision)
    assert extracted.returncode == 0
    released = root / "released.py"
    released.write_bytes(extracted.stdout)
    compiled = await compile_json(released)
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    editor = await case.login(browser, SUBJECT)
    _, version = await replace(case, ir=dict(ir)).publish(browser, editor)
    return version, editor


@pytest.mark.asyncio
async def test_selected_release_survives_restart(
    case: TeamCase, storage_dir: Path, directory: TeamDirectory
) -> None:
    peer = Peer()
    service = case.service
    async with installed(case, storage_dir, peer) as worker, console(case) as browser:
        version, editor = await published(case, browser, storage_dir)
        async with service.database.transaction() as writer:
            await writer.execute(
                update(directory.membership)
                .where(directory.membership.c.owner_id == case.colleague)
                .values(operator=True)
            )
        await case.login(browser, "colleague")
        card = await browser.get("/console" + PATH + "/feedback", headers=SAME_ORIGIN)
        assert card.headers["x-kora-start"] == "request"
        selected = card.json()["graph_version_id"]
        later = deepcopy(case.ir)
        child(later, "graph", "nodes", "triage", "config")["prompt"] = "New version"
        _, newer = await replace(case, ir=later).publish(browser, editor)
        headers = mutation(browser) | {"idempotency-key": "selected"}
        body = {"graph_version": selected, "params": PARAMS}
        path = "/console" + BASE + "/runs"

        started = await browser.post(path, headers=headers, json=body)
        assert started.status_code == 201, started.text
        replay = await browser.post(path, headers=headers, json=body)
        run = AcceptedRun.model_validate_json(started.content).run_id
        await worker.run_once()
        result = f"/console/api/v1/namespaces/default/runs/{run}/result"
        limited = await browser.get(result.removeprefix("/console"), headers=editor)
        saved = await browser.get(result, headers=SAME_ORIGIN)

        assert newer != version
        assert selected == version
        assert replay.status_code == 200
        assert AcceptedRun.model_validate_json(replay.content).run_id == run
        assert limited.status_code == 403
        assert saved.status_code == 200, saved.text
        parsed = RunResult.model_validate_json(saved.content)
        assert parsed.run_id == run
        assert parsed.graph_version_id == version
        assert parsed.output == ANSWER
        assert parsed.usage[0].billing_class == "api_key"
        assert parsed.usage[0].output_tokens == 10
        assert peer.probes == peer.turns == 1
    database = Database(service.database.settings)
    try:
        restarted = TeamService(
            database,
            service.namespace_id,
            storage_dir / "store",
            service.clock,
            service.diagnostics,
            harness=service.harness,
        )
        async with console(replace(case, service=restarted)) as browser:
            await case.login(browser, "colleague")
            reopened = await browser.get(result, headers=SAME_ORIGIN)
            await case.login(browser, SUBJECT)
            refused = await browser.post(
                path,
                headers=mutation(browser) | {"idempotency-key": "restart"},
                json=body,
            )
    finally:
        await database.close()

    assert reopened.content == saved.content
    assert refused.status_code == 403
    assert not worker.execution.confirmed()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["probe", "unauthenticated"])
async def test_unconfirmed_access_keeps_service_closed(
    case: TeamCase, storage_dir: Path, fault: str
) -> None:
    peer = Peer(fault=fault)

    with pytest.raises(AgentExecutionRefused):
        async with installed(case, storage_dir, peer):
            pytest.fail("A wrong qualification answer enabled a worker.")

    assert case.service.execution is None
    assert peer.probes == 1
    assert peer.turns == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["cancel", "revoke", "before"])
async def test_no_output_after_interruption(
    case: TeamCase, storage_dir: Path, fault: str
) -> None:
    peer = Peer(fault=fault)
    async with installed(case, storage_dir, peer) as worker, console(case) as browser:
        operator = await case.login(browser, SUBJECT)
        graph, version = await case.publish(browser, operator)
        run = await case.start(browser, operator, version)
        if fault == "before":

            async def revoke() -> None:
                await case.enable(graph, False)

            peer.before = revoke

        async with asyncio.timeout(40):
            if fault == "before":
                with pytest.raises(AgentExecutionRefused):
                    await worker.run_once()
            else:
                claim = await worker.next_claim()
                async with asyncio.TaskGroup() as group:
                    task = group.create_task(worker.execute(claim))
                    await peer.entered.wait()
                    if fault == "cancel":
                        task.cancel()
                    else:
                        await case.enable(graph, False)
                        peer.released.set()
                assert task.cancelled() == (fault == "cancel")
        await case.login(browser, "colleague")
        result = await browser.get(
            f"/console/api/v1/namespaces/default/runs/{run}/result", headers=SAME_ORIGIN
        )
        async with case.service.database.read_transaction() as reader:
            state = (
                await reader.execute(
                    select(attempt.c.status, attempt.c.current_dispatcher_open)
                )
            ).one()
        registry = storage_dir / "registry"
        (process,) = registry.glob("*.process.v1.json")
        leader = ProcessRegistration.model_validate_json(process.read_bytes()).process

        assert NativeIdentityReader().read(leader.pid).state is IdentityState.ABSENT
        assert len(list(registry.glob("*.first-closure.v1.json"))) == 1
        assert result.status_code == 409
        assert result.json()["error"]["code"] == "API002"
        assert peer.turns == (0 if fault == "before" else 1)
        assert state == (("failed", False) if fault == "revoke" else ("claimed", True))
        assert worker.execution.confirmed() == (fault == "revoke")


def test_native_profile_denies_a_sibling_directory(
    storage_dir: Path, team_harness: str
) -> None:
    data = storage_dir / "private"
    data.mkdir(mode=0o700)
    inside = data / "allowed"
    outside = storage_dir / "forbidden"
    inside.write_bytes(b"inside")
    outside.write_bytes(b"outside")
    cat = Path("/bin/cat")
    prepare = isolated_pi_launch if team_harness == "pi" else isolated_launch
    launch = prepare(cat, data, 8080, "offline", "sample")

    def read(path: Path) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            (*launch.argv[:8], str(path)),
            env={},
            cwd=data,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )

    allowed = read(inside)
    denied = read(outside)

    assert allowed.returncode == 0
    assert allowed.stdout == b"inside"
    assert denied.returncode != 0
    assert denied.stdout == b""


@pytest.mark.asyncio
async def test_replacing_the_registry_stops_new_work(
    case: TeamCase, storage_dir: Path
) -> None:
    peer = Peer()
    async with installed(case, storage_dir, peer) as worker, console(case) as browser:
        operator = await case.login(browser, SUBJECT)
        _, version = await case.publish(browser, operator)
        registry = storage_dir / "registry"
        assert worker.execution.confirmed()

        registry.rename(storage_dir / "original")
        registry.mkdir(mode=0o700)
        response = await browser.post(
            BASE + "/runs",
            json={"graph_version": version, "params": PARAMS},
            headers=operator | {"idempotency-key": "replaced"},
        )

        assert response.status_code == 403
        assert not worker.execution.confirmed()
        assert peer.turns == 0


@pytest.mark.asyncio
async def test_malformed_answer_keeps_usage_and_releases_the_worker(
    case: TeamCase, storage_dir: Path
) -> None:
    peer = Peer(fault="malformed")
    async with installed(case, storage_dir, peer) as worker, console(case) as browser:
        operator = await case.login(browser, SUBJECT)
        viewer = await case.login(browser, "colleague")
        _, version = await case.publish(browser, operator)
        failed = await case.start(browser, operator, version)
        runs = "/api/v1/namespaces/default/runs"

        await worker.run_once()
        refused = await browser.get(f"{runs}/{failed}/result", headers=viewer)
        async with case.service.database.read_transaction() as reader:
            state = (
                await reader.execute(
                    select(
                        attempt.c.status,
                        attempt.c.error_class,
                        attempt.c.current_dispatcher_open,
                    )
                )
            ).one()
            published = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )
            usage = await reader.scalar(select(func.count()).select_from(usage_record))
        second = await case.start(browser, operator, version, key="recovered")
        await worker.run_once()
        saved = await browser.get(f"{runs}/{second}/result", headers=viewer)

        assert refused.status_code == 409
        assert state == ("failed", "artifact_invalid", False)
        assert published == 0
        assert usage == 1
        assert worker.execution.confirmed()
        assert peer.probes == 1
        assert peer.turns == 2
        assert saved.status_code == 200
        assert RunResult.model_validate_json(saved.content).output == ANSWER
