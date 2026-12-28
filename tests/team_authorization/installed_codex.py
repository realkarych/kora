import asyncio
import builtins
import hmac
import json
import logging
import os
import subprocess
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import AsyncContextDecorator, ExitStack, asynccontextmanager
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from traceback import walk_tb
from types import TracebackType
from typing import cast

import httpx
import pytest
from httpx import AsyncClient
from pydantic import BaseModel, TypeAdapter
from sqlalchemy import func, insert, select, update

from kora.api.agent_execution import AgentExecutionRefused
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.team_routes import TokenReceipt
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.identifiers import is_identifier
from kora.db.tables import artifact_version, attempt, run, usage_record
from kora.db.team_authentication import TeamDirectory
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.errors import ApiErrorEnvelope
from kora.models.graphs import DeployResponse
from kora.models.run_inputs import RunInputs
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.models.worker_claims import WorkerClaim
from kora.plugins.authentication.oidc_identity import OidcClient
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
from tests.api.personal_mcp import running_worker
from tests.api.support import lifespan
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.api.test_launchable_graphs import PATH
from tests.api.test_readme_examples import personal
from tests.cli.test_compile_command import compile_json, saved_documents
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import membership
from tests.plugins.authentication.test_oidc import SUBJECT
from tests.plugins.harness.codex.owned_loopback import OwnedLoopback
from tests.plugins.harness.codex.probe import as_list, as_object, tool_inventory
from tests.plugins.vcs.git_support import git
from tests.team_authorization.test_git_release import EXAMPLES, SOURCE, commit, extract
from tests.team_authorization.test_team_admin import admin_app
from tests.team_authorization.test_team_browser import CODE, TOKENS, mutation, person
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


def check_ci_request(
    body: dict[str, object],
    prompt: str,
    sample: "DecisionCase",
    ir: JsonObject,
    *,
    personal: tuple[str, ...],
    probe: bool,
) -> None:
    messages = [as_object(item) for item in as_list(body.get("input"), "missing_input")]
    if (
        [item.get("role") for item in messages] != ["developer", "developer", "user"]
        or any(item.get("type") != "message" for item in messages)
        or messages[-1].get("content") != [{"type": "input_text", "text": prompt}]
    ):
        raise AssertionError("Unexpected Codex message structure")
    request = json.dumps(body)
    if not probe:
        messages[-1] = {**messages[-1], "content": []}
    outside_prompt = json.dumps({**body, "input": messages})
    for data, private in ((request, personal), (outside_prompt, sample.private)):
        if any(json.dumps(value)[1:-1] in data for value in private):
            raise AssertionError("Unexpected private data in Codex request")
    for message in messages[:-1]:
        (part,) = as_list(message.get("content"), "missing_developer_content")
        text = as_object(part).get("text")
        if not isinstance(text, str) or part != {"type": "input_text", "text": text}:
            raise AssertionError("Unexpected Codex developer content")
    formatting = as_object(as_object(body.get("text")).get("format"))
    if probe:
        schema: JsonObject = {
            "type": "object",
            "properties": {"challenge": {"type": "string"}},
            "required": ["challenge"],
            "additionalProperties": False,
        }
    else:
        schema = child(ir, "graph", "nodes", "triage", "config", "output_schema")
    actual = canonical_bytes(parse_json_object(formatting.get("schema")))
    if formatting.get("type") != "json_schema" or actual != canonical_bytes(schema):
        raise AssertionError("Unexpected Codex output schema")
    tools = [as_object(item) for item in as_list(body.get("tools"), "missing_tools")]
    if tool_inventory(tools) != (
        ("", "function", "view_image"),
        ("", "namespace", "goals"),
        ("", "namespace", "message_user"),
        ("goals", "function", "create_goal"),
        ("goals", "function", "get_goal"),
        ("goals", "function", "update_goal"),
        ("message_user", "function", "request_user_input"),
    ):
        raise AssertionError("Unexpected installed Codex tool inventory")


@dataclass
class Peer:
    fault: str = ""
    before: Callable[[], Awaitable[None]] | None = None
    ci_turn: tuple["DecisionCase", JsonObject] | None = field(default=None, repr=False)
    personal: tuple[str, ...] = field(default=(), repr=False)
    credentials: list[str] = field(default_factory=list[str], repr=False)
    turns: int = 0
    probes: int = 0
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)

    def check_private(self, data: bytes, *private: str) -> None:
        if any(key.encode() in data for key in (*self.credentials, *private)):
            raise AssertionError("Private data in model input, evidence or diagnostics")

    def request_size(self, request: bytes, credential: str) -> int:
        first, *lines = request.removesuffix(b"\r\n\r\n").split(b"\r\n")
        if first != b"POST /v1/responses HTTP/1.1":
            raise AssertionError("Unexpected Responses request")
        headers: dict[bytes, bytes] = {}
        for line in lines:
            name, _, value = line.partition(b":")
            name = name.lower()
            if not name or name != name.strip() or not value.startswith(b" "):
                raise AssertionError("Malformed Responses header")
            if name == b"authorization":
                if name in headers:
                    raise AssertionError("Duplicate Responses authorization")
            elif self.ci_turn is not None:
                self.check_private(line, *self.personal, *self.ci_turn[0].private)
            headers[name] = value[1:]
        if not hmac.compare_digest(
            headers.get(b"authorization", b""), b"Bearer " + credential.encode()
        ):
            raise AssertionError("wrong credential")
        length = headers.get(b"content-length", b"")
        if not length.isdigit() or not 0 < int(length) < 1 << 20:
            raise AssertionError("Invalid Responses content length")
        return int(length)

    async def check_response(self, response: httpx.Response) -> None:
        self.credentials.extend(response.cookies.values())
        data = await response.aread()
        self.check_private(data)
        if response.request.url.path == TOKENS and response.status_code == 201:
            self.credentials.append(TokenReceipt.model_validate_json(data).token)

    @asynccontextmanager
    async def serve(self, credential: str) -> AsyncGenerator[OfflineEndpoint]:
        if self.ci_turn is not None:
            self.credentials.append(credential)
        accepted = asyncio.Event()
        loop = asyncio.get_running_loop()

        async def exchange(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            async with asyncio.timeout(30):
                request = await reader.readuntil(b"\r\n\r\n")
                assert not accepted.is_set()
                size = self.request_size(request, credential)
                data = await reader.readexactly(size)
                if self.ci_turn is not None:
                    assert not accepted.is_set()
                    self.check_private(data, *self.personal)
                body = json.loads(data)
                assert body["model"] == MODEL
                message = body["input"][-1]
                prompt = message["content"][-1]["text"]
                assert isinstance(prompt, str)
                if self.ci_turn is not None:
                    check_ci_request(
                        body,
                        prompt,
                        *self.ci_turn,
                        personal=self.personal,
                        probe=not self.probes,
                    )
                if prompt.startswith("Output JSON schema\n"):
                    assert self.ci_turn is None
                    schema, prompt = prompt.removeprefix("Output JSON schema\n").split(
                        "\n\n", 1
                    )
                    assert json.loads(schema)["type"] == "object"
                    assert not body.get("tools")
                if self.fault != "unauthenticated":
                    accepted.set()
                if self.ci_turn is not None and self.probes:
                    sample, ir = self.ci_turn
                    if self.turns or prompt != sample.prompt(ir):
                        raise AssertionError("Unexpected CI decision request")
                    answer = sample.expected
                    self.turns += 1
                elif prompt.startswith("Kora offline qualification "):
                    self.probes += 1
                    challenge = prompt.split()[-1]
                    if (
                        self.ci_turn is not None
                        and prompt != f"Kora offline qualification {challenge}"
                    ):
                        raise AssertionError("Unexpected Codex qualification input")
                    answer = {
                        "challenge": "wrong" if self.fault == "probe" else challenge
                    }
                else:
                    assert self.ci_turn is None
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
        source = source.replace(b"Harness.CODEX", b"Harness.PI")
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


class DecisionCase(BaseModel):
    params: dict[str, str]
    expected: dict[str, str]

    @property
    def private(self) -> tuple[str, ...]:
        return (*self.params.values(), self.expected["quote"])

    def prompt(self, ir: JsonObject) -> str:
        instruction = child(ir, "graph", "nodes", "triage", "config")["prompt"]
        assert isinstance(instruction, str)
        data = canonical_bytes(dict(self.params)).decode()
        return f"{instruction}\n\nInput data (JSON)\n{data}"

    async def check(
        self,
        database: Database,
        claim: WorkerClaim,
        inputs: RunInputs,
        result: RunResult,
    ) -> None:
        async with database.read_transaction() as reader:
            runs = await reader.execute(select(run.c.id, run.c.graph_version_id))
            run_id, version = runs.one()
            only_attempt = (await reader.execute(select(attempt.c.id))).scalar_one()

        assert run_id == claim.run_id
        assert version == claim.execution_context.graph_version_id
        assert only_attempt == claim.attempt_id
        assert inputs.run_id == result.run_id == "run_" + run_id
        assert inputs.graph_version_id == result.graph_version_id == "gv_" + version
        assert inputs.graph == "ci_decision"
        assert inputs.graph_version_number == 1
        if inputs.params != self.params or claim.params != self.params:
            raise AssertionError("Unexpected CI decision input")
        if claim.secret_aliases or claim.resources:
            raise AssertionError("Unexpected CI decision capabilities")
        assert claim.resolved_config["harness"] == "codex"
        assert result.attempt_id == "att_" + claim.attempt_id
        assert result.node_path == "triage"
        if result.output != self.expected:
            raise AssertionError("Unexpected CI decision output")
        quote = result.output["quote"]
        assert isinstance(quote, str)
        assert quote
        assert quote in self.params["log"]


async def personal_decision(
    source: Path,
    root: Path,
    capture: Capture,
    deployment: DeploymentPreparer,
    sample: DecisionCase,
    credentials: list[str],
) -> JsonObject:
    root.mkdir(mode=0o700)
    args = ["run", str(source), "--json", "--idempotency-key", "ci-personal"]
    for key, value in sample.params.items():
        args.extend(["--param", f"{key}={json.dumps(value)}"])
    async with (
        personal(root, capture, deployment, [json.dumps(sample.expected)]) as app,
        running_worker(app.service),
    ):
        credentials.append(app.env["KORA_TOKEN"])
        completed = RunResult.model_validate_json(await app.cli(*args))
        claim = await asyncio.wait_for(app.delivered.get(), 40)
        saved = await app.cli("result", completed.run_id, "--json")
        inputs = await app.client.get_run_inputs("default", completed.run_id)
        (ir,) = await saved_documents(app.service.database)

        if app.turns != [sample.prompt(ir)]:
            raise AssertionError("Unexpected personal CI decision request")
        assert app.delivered.empty()
        if RunResult.model_validate_json(saved) != completed:
            raise AssertionError("Personal result differs from the saved decision")
        assert completed.usage[0].billing_class == "subscription"
        await sample.check(app.service.database, claim, inputs.response, completed)
        return ir


@dataclass(repr=False)
class HandoffLogs:
    failure = "Private data in CI handoff log"
    credentials: list[str] = field(default_factory=list[str])
    private: tuple[str, ...] = ()
    pending: bool = False

    def __call__(self, record: logging.LogRecord) -> bool:
        fmt = "%(levelname)-8s %(name)s:%(filename)s:%(lineno)d %(message)s"
        text = logging.Formatter(fmt).format(copy(record))
        for value in (*self.credentials, *self.private):
            if (
                value in text
                or json.dumps(value)[1:-1] in text
                or json.dumps(value, ensure_ascii=False)[1:-1] in text
                or repr(value)[1:-1] in text
            ):
                self.pending = True
                record.levelname = "REDACTED"
                record.name = "handoff"
                record.pathname = record.filename = record.module = "<redacted>"
                record.lineno = 0
                record.msg = record.message = self.failure
                record.args = ()
                record.exc_info = record.exc_text = record.stack_info = None
                break
        return True


@pytest.fixture
def handoff_logs(caplog: pytest.LogCaptureFixture) -> Iterator[HandoffLogs]:
    guard = HandoffLogs()
    with (
        caplog.at_level("WARNING", logger="uvicorn.access"),
        caplog.at_level("WARNING", logger="httpx"),
        caplog.at_level("WARNING", logger="httpcore"),
        ExitStack() as cleanup,
    ):
        for handler in tuple(logging.getLogger().handlers):
            handler.addFilter(guard)
            cleanup.callback(handler.removeFilter, guard)
        yield guard
    if guard.pending:
        pytest.fail(guard.failure, pytrace=False)


def handoff_failure(error: Exception) -> str:
    pending = [error]
    failures: Counter[str] = Counter()
    while pending:
        failure = pending.pop()
        if isinstance(failure, ExceptionGroup):
            group = cast(ExceptionGroup[Exception], failure)
            pending.extend(reversed(group.exceptions))
            continue
        kind = next(
            cls.__name__
            for cls in type(failure).__mro__
            if cls is AgentExecutionRefused or vars(builtins).get(cls.__name__) is cls
        )
        location = None
        fallback = "no trace"
        for frame, line in walk_tb(failure.__traceback__):
            fallback = f"external line {line}"
            if frame.f_code.co_filename == __file__:
                location = f"test line {line}"
        key = f"{kind} ({location or fallback})"
        failures[key if key in failures or len(failures) < 8 else "other"] += 1
    details = ", ".join(f"{n} x {key}" for key, n in failures.items())
    return f"CI handoff failed (total {failures.total()}, {details})"


class PrivateHandoff(AsyncContextDecorator):
    async def __aenter__(self) -> None:
        pass

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        if isinstance(error, Exception):
            summary = handoff_failure(error)
            del kind, error, trace
            raise pytest.fail.Exception(summary, pytrace=False) from None


@pytest.mark.asyncio
@PrivateHandoff()
async def test_personal_ci_decision_handoff(
    handoff_logs: HandoffLogs,
    case: TeamCase,
    storage_dir: Path,
    tmp_path: Path,
    directory: TeamDirectory,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    client: OidcClient,
) -> None:
    example = EXAMPLES / "ci-decision"
    source = example / "graph.py"
    original = source.read_bytes()
    local, team, _ = TypeAdapter(list[DecisionCase]).validate_json(
        (example / "cases.json").read_bytes()
    )[:3]
    assert local.params["job"] == "unit-tests"
    assert team.params["job"] == "integration-tests"
    assert local.params["log"] != team.params["log"]
    private = local.private + team.private
    handoff_logs.private = private
    credentials = handoff_logs.credentials
    credentials.extend((case.credential.token, CODE))
    personal_ir = await personal_decision(
        source, storage_dir / "personal", api_capture, preparer, local, credentials
    )

    git(tmp_path, "init", cwd=tmp_path)
    (tmp_path / SOURCE).parent.mkdir()
    revision = commit(tmp_path, original)
    (tmp_path / SOURCE).write_bytes(original + b"\n")
    extracted = extract(tmp_path, revision)
    assert extracted.returncode == 0
    assert extracted.stdout == original
    released = tmp_path / "graph.py"
    released.write_bytes(extracted.stdout)
    compiled = await compile_json(released)
    assert compiled.code == 0
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    assert ir == personal_ir
    assert (
        child(ir, "meta")["source_digest"] == "sha256:" + sha256(original).hexdigest()
    )

    service = case.service
    db, ns = service.database, service.namespace_id
    for subject, grant in (
        ("author", membership(ns, editor=True)),
        ("admin", membership(ns, admin=True)),
        ("operator", membership(ns, viewer=True, operator=True, transcripts=True)),
    ):
        owner = await person(db, directory, subject)
        async with db.transaction() as writer:
            await writer.execute(
                insert(directory.membership).values(
                    owner_id=owner, **grant.model_dump(), **Seeder(writer).stamps()
                )
            )
    peer = Peer(ci_turn=(team, ir), personal=local.private, credentials=credentials)

    def denied(response: httpx.Response, status: int, code: str) -> None:
        assert response.status_code == status
        peer.check_private(response.content, *private)
        for name, value in response.headers.raw:
            peer.check_private(name + b": " + value, *private)
        parsed = ApiErrorEnvelope.model_validate_json(response.content, extra="forbid")
        error = parsed.error
        peer.check_private(parsed.model_dump_json().encode(), *private)
        request_ids = response.headers.get_list("x-request-id")
        if not is_identifier(error.request_id) or request_ids != [error.request_id]:
            raise AssertionError("Invalid CI handoff denial request ID")
        messages = {"API005": "Operation is forbidden.", "API001": "Object not found."}
        if error.message != messages[code]:
            raise AssertionError("Unexpected CI handoff denial message")
        assert error.code == code
        assert error.details.model_dump() == {}

    namespace = "/api/v1/namespaces/default"
    base = namespace + "/graphs/ci_decision"
    assert isinstance(service.clock, AuthorityClock)
    async with (
        installed(case, storage_dir, peer) as worker,
        console(case) as browser,
        admin_app(
            db,
            api_capture,
            client,
            service.clock,
            preparer,
            allowlist_raw=None,
            origin=ORIGIN,
        ) as (management, _),
    ):
        browser.event_hooks["response"].append(peer.check_response)
        management.event_hooks["response"].append(peer.check_response)
        editor = await case.login(browser, "author")
        deployment = await browser.post(
            base + "/versions",
            headers=editor,
            json={"graph": "ci_decision", "ir": ir, "resources": []},
        )
        assert deployment.status_code == 201
        release = DeployResponse.model_validate_json(deployment.content)
        canonical = json.dumps(
            json.loads(compiled.stdout), sort_keys=True, separators=(",", ":")
        ).encode("ascii")
        assert release.ir_digest == sha256(canonical).hexdigest()
        assert await saved_documents(db) == [personal_ir]
        admin = await case.login(browser, "admin")
        viewer = await case.login(browser, "colleague")
        await case.login(browser, "operator")
        catalog = await browser.get("/console" + PATH, headers=SAME_ORIGIN)
        assert catalog.status_code == 200
        (entry,) = catalog.json()["items"]
        assert entry == {
            "graph": "ci_decision",
            "number": release.number,
            "graph_version_id": release.graph_version_id,
        }
        card = await browser.get(
            "/console" + PATH + "/" + entry["graph"], headers=SAME_ORIGIN
        )
        assert card.headers["x-kora-start"] == "request"
        assert card.json() == {**entry, "params_schema": child(ir, "graph", "params")}
        body = {"graph_version": card.json()["graph_version_id"], "params": team.params}
        headers = mutation(browser) | {"idempotency-key": "ci-team"}
        path = "/console" + base + "/runs"

        denied(await browser.post(path, headers=headers, json=body), 403, "API005")
        enabled = await management.put(
            base + "/account", headers=admin, json={"enabled": True}
        )
        assert enabled.status_code == 200
        assert enabled.json()["enabled"] is True
        forbidden = await browser.post(
            base + "/runs", headers=admin | {"idempotency-key": "ci-admin"}, json=body
        )
        denied(forbidden, 403, "API005")

        started = await browser.post(path, headers=headers, json=body)
        assert started.status_code == 201
        accepted = AcceptedRun.model_validate_json(started.content)
        async with asyncio.timeout(40):
            claim = await worker.next_claim()
            assert claim.resolved_config["tool_policy"] == {"deny": ["*"]}
            await worker.execute(claim)
        replay = await browser.post(path, headers=headers, json=body)
        run_path = f"{namespace}/runs/{accepted.run_id}"
        page = "/console" + run_path
        inputs = await browser.get(page + "/inputs", headers=SAME_ORIGIN)
        saved = await browser.get(page + "/result", headers=SAME_ORIGIN)
        assert inputs.status_code == saved.status_code == 200
        browser.cookies.clear()
        denied(await browser.get(run_path + "/result", headers=editor), 404, "API001")

        members = namespace + "/memberships"
        for transcripts in (None, False, True):
            if transcripts is not None:
                flags = {
                    "viewer": True,
                    "operator": False,
                    "editor": False,
                    "admin": False,
                    "transcripts": transcripts,
                    "approve": False,
                }
                updated = await management.put(
                    f"{members}/{case.colleague}", headers=admin, json=flags
                )
                listed = await management.get(members, headers=admin)
                assert updated.status_code == listed.status_code == 200
                record = {"owner_id": case.colleague, "enabled": True, **flags}
                assert updated.json() == record
                assert record in listed.json()["members"]
            for resource, original_read in (("inputs", inputs), ("result", saved)):
                read = await browser.get(f"{run_path}/{resource}", headers=viewer)
                if transcripts is False:
                    denied(read, 403, "API005")
                else:
                    assert read.status_code == 200
                    if read.content != original_read.content:
                        raise AssertionError("Readers received different saved CI data")

    api_capture.finish()
    peer.check_private(api_capture.reader.data, *private)
    assert replay.status_code == 200
    assert replay.json() == started.json()
    result = RunResult.model_validate_json(saved.content)
    assert result.run_id == accepted.run_id
    assert (
        result.graph_version_id == accepted.graph_version_id == release.graph_version_id
    )
    assert result.usage[0].billing_class == "api_key"
    assert peer.probes == peer.turns == 1
    await team.check(db, claim, RunInputs.model_validate_json(inputs.content), result)
    if handoff_logs.pending:
        handoff_logs.pending = False
        raise AssertionError(handoff_logs.failure)
