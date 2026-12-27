import asyncio
import base64
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretBytes, SecretStr, ValidationError

from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.transport import verified_context
from kora.conformance.capture import Capture
from kora.db.bootstrap import publish
from kora.db.connection import Database
from kora.dsl import CompiledGraph, compile_graph
from kora.models.console import (
    CODE_PATTERN,
    LOGIN_LINK_PATH,
    REDEEM_PATH,
    CurrentSessionPage,
    LoginLinkReceipt,
    LoginSelection,
)
from kora.models.eval_compare import EvalCase, EvalCompareRequest, EvalReport
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.run_cost import RunCostTree
from kora.models.run_events import RunEventPage
from kora.models.run_list import RunListPage
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.webhooks import WebhookResponse
from kora.models.worker_claims import WorkerClaim
from kora.observability.errors import raise_safe
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.console import InstalledConsole
from kora.standalone.personal_service import PersonalService
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, storage_dir
from tests.api.test_console_sessions import CURRENT_SESSION, SAME_ORIGIN
from tests.api.test_friday_report import completed_report
from tests.api.test_report_scenario import recorded_service
from tests.api.test_webhooks import signed
from tests.cli.process import collect_cli, kora
from tests.cli.test_short_path import start_personal
from tests.client.support import CREDENTIAL, running_app, write_tls_material
from tests.plugins.authentication.support import AuthorityClock
from tests.team_authorization.test_team_clients import serve

__all__ = ["api_capture", "preparer", "storage_dir"]

ROOT = Path(__file__).resolve().parents[2]
FEEDBACK = ROOT / "examples/feedback/graph.py"
FEEDBACK_README = FEEDBACK.with_name("README.md")
WEEKLY_REPORT_README = ROOT / "examples/weekly-report/README.md"
STATE_PATH = Path(".local/share/kora/personal")
README_HTTPS = httpx.URL("https://127.0.0.1:8000")
CA_BUNDLE = "KORA_CA_BUNDLE"
SESSION_BODY = '{"destination":"session"}'
MESSAGES = {
    "M1": "My parcel is missing.",
    "M2": "I was charged twice.",
    "M3": "Where is my invoice?",
    "M4": "My shipment is late.",
}
PARAMS = [
    arg
    for key, message in MESSAGES.items()
    for arg in ("--param", f"{key}={json.dumps(message)}")
]
LABELS = {"M1": "delivery", "M2": "billing", "M3": "billing", "M4": "delivery"}
RUN = ["run", "graph.py", "--idempotency-key", "feedback-001", *PARAMS]
INSPECT = ["runs", "--graph", "feedback"]


def result_command(run_id: str) -> list[str]:
    return ["result", run_id, "--json"]


def command(argv: list[str]) -> str:
    return shlex.join(["kora", *argv])


def shell_blocks(text: str) -> list[str]:
    return re.findall(
        r"^```(?:sh|bash)[ \t]*\n(.*?)\n^```[ \t]*$", text, re.MULTILINE | re.DOTALL
    )


def joined(block: str) -> str:
    return re.sub(r" \\\n[ \t]*", " ", block)


def documented(source: Path, *lines: str) -> None:
    expected = "\n".join(lines)
    blocks = shell_blocks(source.read_text(encoding="utf-8"))
    if not any(f"\n{expected}\n" in f"\n{joined(block)}\n" for block in blocks):
        pytest.fail(f"Missing example in {source}:\n{expected}")


def documented_inspection(text: str) -> None:
    section = text.partition("\n## Personal CLI quickstart\n")[2]
    quickstart = section.partition("\n## Manual service and deployment\n")[0]
    blocks = shell_blocks(quickstart)
    if not blocks or joined(blocks[0]) != f"kora up\n{command(RUN)}":
        pytest.fail("Unexpected README personal startup commands")
    export = f'export KORA_STATE_DIR="$HOME/{STATE_PATH}"'
    runs = command(INSPECT)
    inspection = [
        block
        for block in blocks[1:]
        if re.search(r"KORA_(?:STATE_DIR|URL|TOKEN)|kora (?:open|runs|result)\b", block)
    ]
    if inspection != [f"{export}\n{runs}\n{command(result_command('run_ID'))}"]:
        pytest.fail("Unexpected README personal inspection commands")


def support_graph(directory: Path) -> Path:
    source = directory / "graph.py"
    source.write_text(
        FEEDBACK.read_text().replace("def feedback(", "def support_topics(")
    )
    return source


@dataclass
class Personal:
    service: PersonalService
    client: KoraClient
    clock: SystemClock
    delivered: asyncio.Queue[WorkerClaim]
    turns: list[str]
    env: dict[str, str] = field(repr=False)

    def https(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.env["KORA_URL"],
            verify=verified_context(Path(self.env[CA_BUNDLE])),
            trust_env=False,
            follow_redirects=False,
            timeout=10,
        )

    async def cli(self, *args: str, stdin: bytes | None = None) -> bytes:
        result = await kora(list(args), self.env, stdin=stdin)
        if self.env["KORA_TOKEN"].encode() in result.stdout + result.stderr:
            raise AssertionError("Personal credential in CLI output")
        assert result.code == 0, result.stderr
        assert result.stderr == b""
        return result.stdout

    async def deploy(self, graph: str, source: Path) -> str:
        compiled = compile_graph(source)
        assert isinstance(compiled, CompiledGraph)
        request = DeployRequest(
            graph=graph, ir=OpaqueObject(compiled.document), resources=()
        )
        return (await self.client.deploy("default", request)).response.graph_version_id

    async def feedback_result(
        self, params: dict[str, str], harness: Literal["codex", "pi"] = "codex"
    ) -> RunResult:
        claim = await asyncio.wait_for(self.delivered.get(), 40)
        run_id = "run_" + claim.run_id
        saved = RunResult.model_validate_json(await self.cli(*result_command(run_id)))

        if any(self.env["KORA_TOKEN"] in turn for turn in self.turns):
            raise AssertionError("Personal credential in agent input")
        assert self.delivered.empty()
        assert claim.params == params
        assert claim.resolved_config["harness"] == harness
        (prompt,) = self.turns
        assert json.loads(prompt.rsplit("\n", 1)[-1]) == params
        assert saved.run_id == run_id
        assert (
            saved.graph_version_id == "gv_" + claim.execution_context.graph_version_id
        )
        assert saved.attempt_id == "att_" + claim.attempt_id
        assert saved.node_path == "triage"
        assert saved.output == LABELS
        (usage,) = saved.usage
        assert usage.billing_class == "subscription"
        assert (usage.input_tokens, usage.output_tokens) == (50, 10)
        return saved


@asynccontextmanager
async def personal(
    directory: Path,
    capture: Capture,
    deployment: DeploymentPreparer,
    answers: list[str] | Callable[[str], tuple[str, tuple[str, int] | None]],
    *,
    harness: Literal["codex", "pi"] = "codex",
    https: bool = False,
    hooks: Path | None = None,
    save_credentials: bool = False,
    clock: SystemClock | None = None,
) -> AsyncGenerator[Personal]:
    if clock is None:
        clock = AuthorityClock()
    settings, exists = prepare_directory(directory)
    issued = await prepare_database(settings, exists, clock)
    credential = issued.cli_credential
    assert credential is not None
    if save_credentials:
        with open(
            directory / "credentials",
            "x",
            opener=lambda path, flags: os.open(path, flags, 0o600),
        ) as output:
            publish(issued, output)
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []
    async with AsyncExitStack() as stack:
        database = Database(settings, observe_sqlite_serving=True)
        stack.push_async_callback(database.close_sqlite_serving)
        service = recorded_service(
            directory,
            database,
            clock,
            capture,
            answers,
            turns,
            delivered,
            harness=harness,
        )
        env = {"KORA_TOKEN": credential, "KORA_NAMESPACE": "default"}
        authority = None
        if hooks is None and not https:
            origin = await stack.enter_async_context(
                running_app(service.application(deployment))
            )
        else:
            tls = write_tls_material(directory)
            authority = tls.authority
            env[CA_BUNDLE] = str(authority)
            listener = stack.enter_context(socket.socket())
            listener.bind((README_HTTPS.host, 0))
            origin = str(README_HTTPS.copy_with(port=listener.getsockname()[1]))
            console = InstalledConsole(origin, ConsoleAssets(b"document", {}))
            app = service.application(deployment, console, webhook_secrets=hooks)
            await stack.enter_async_context(serve(app, listener, tls))
        await service.recover()
        env["KORA_URL"] = origin
        async with KoraClient(origin, credential, ca_bundle=authority) as client:
            yield Personal(service, client, clock, delivered, turns, env)


async def inspect_saved_feedback(home: Path, saved: RunResult) -> None:
    directory = home / STATE_PATH
    default = {"HOME": str(home)}
    profile = {"KORA_STATE_DIR": str(directory)}
    try:
        started = await start_personal(home)
        implicit = await kora(INSPECT, default)
        missing = await kora(INSPECT, {**default, "KORA_TOKEN": CREDENTIAL})
        listing = await kora(INSPECT, profile)
        result = await kora(result_command(saved.run_id), profile)
        page = await kora([*INSPECT, "--json"], profile)
    finally:
        stopped = await kora(["down", "--json"], default)

    responses = (started, implicit, listing, result, page, stopped)
    log = (directory / "service.log").read_bytes()
    outputs = b"".join(r.stdout + r.stderr for r in (*responses, missing))
    if any(
        line.partition(b"=")[2] in log + outputs
        for line in (directory / "credentials").read_bytes().splitlines()
    ):
        raise AssertionError("Personal credential in service log or CLI output")
    assert missing.code == 78
    assert b"KORA_URL" in missing.stderr
    assert [r.code for r in responses] == [0] * len(responses)
    assert not any(r.stderr for r in responses)
    assert implicit.stdout == listing.stdout
    assert json.loads(stopped.stdout)["stopped"] is True
    assert saved.run_id.encode() in listing.stdout.split()
    assert RunResult.model_validate_json(result.stdout) == saved
    (run,) = RunListPage.model_validate_json(page.stdout).items
    assert run.status == "succeeded"
    assert run.run_id == saved.run_id
    assert run.graph_version_id == saved.graph_version_id


@pytest.mark.asyncio
async def test_feedback_retries_after_losing_the_answer(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    documented_inspection(FEEDBACK_README.read_text(encoding="utf-8"))
    directory = storage_dir / STATE_PATH
    directory.mkdir(mode=0o700, parents=True)
    started = asyncio.Event()
    barrier = storage_dir / "answer"
    barrier.mkdir()
    args = ["run", str(FEEDBACK), *RUN[2:]]

    def reply(prompt: str) -> tuple[str, tuple[str, int]]:
        started.set()
        return json.dumps(LABELS), (str(barrier), 2)

    async with (
        personal(directory, api_capture, preparer, reply, save_credentials=True) as app,
        running_worker(app.service),
    ):
        try:
            async with asyncio.TaskGroup() as tasks:
                first = tasks.create_task(app.cli(*args))
                await asyncio.wait_for(started.wait(), 40)
                first.cancel()
        finally:
            (barrier / "release").touch()
        replay = RunResult.model_validate_json(await app.cli(*args, "--json"))
        saved = await app.feedback_result(MESSAGES)
    await inspect_saved_feedback(storage_dir, saved)

    assert first.cancelled()
    assert replay == saved


@pytest.mark.asyncio
async def test_feedback_retry_counts_both_attempts_in_cost(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    text = FEEDBACK_README.read_text(encoding="utf-8")
    documented_inspection(text)
    section = text.partition("\n## Retries and cost\n")[2].partition("\n## ")[0]
    retry = "retry=Retry(max_attempts=2)"
    for literal in (retry, "kora events run_ID --json", "kora cost run_ID --json"):
        if f"`{literal}`" not in section:
            pytest.fail("Unexpected README retry or usage example")
    source = tmp_path / "graph.py"
    triage = '"triage",'
    graph = FEEDBACK.read_text(encoding="utf-8").replace(
        "from kora.dsl import ", "from kora.dsl import Retry, ", 1
    )
    source.write_text(graph.replace(triage, f"{triage} {retry},", 1), encoding="utf-8")
    args = [RUN[0], str(source), *RUN[2:]]
    answers = [json.dumps({**LABELS, "M1": "invalid-topic"}), json.dumps(LABELS)]

    async with (
        personal(
            storage_dir, api_capture, preparer, answers, clock=SystemClock()
        ) as app,
        running_worker(app.service),
    ):
        answer = await app.cli(*args)
        replay = RunResult.model_validate_json(await app.cli(*args, "--json"))
        run_id = replay.run_id
        saved = RunResult.model_validate_json(await app.cli(*result_command(run_id)))
        events = RunEventPage.model_validate_json(
            await app.cli("events", run_id, "--json")
        )
        cost = RunCostTree.model_validate_json(await app.cli("cost", run_id, "--json"))

    assert len(app.turns) == app.delivered.qsize() == 2
    first, second = app.delivered.get_nowait(), app.delivered.get_nowait()
    assert "run_" + first.run_id == "run_" + second.run_id == run_id
    assert first.params == second.params == MESSAGES
    assert replay == saved
    assert saved.run_id == cost.run_id == run_id
    assert json.loads(answer) == saved.output == LABELS
    (step,) = cost.nodes
    failed, succeeded = step.attempts
    assert first.node_path == second.node_path == step.node_path == "triage"
    assert saved.node_path == step.node_path
    assert failed.node_instance_id == succeeded.node_instance_id
    assert failed.attempt_id == "att_" + first.attempt_id
    assert succeeded.attempt_id == saved.attempt_id == "att_" + second.attempt_id
    assert failed.attempt_id != succeeded.attempt_id
    assert (failed.number, failed.status) == (1, "failed")
    assert (succeeded.number, succeeded.status) == (2, "succeeded")
    assert [
        (item.kind, item.attempt_id, item.reason)
        for item in reversed(events.items)
        if item.node_path == "triage" and item.kind in ("node.queued", "attempt.failed")
    ] == [
        ("node.queued", failed.attempt_id, None),
        ("attempt.failed", failed.attempt_id, "artifact_invalid"),
        ("node.queued", succeeded.attempt_id, None),
    ]
    (usage,) = saved.usage
    assert usage.billing_class == "subscription"
    assert (usage.input_tokens, usage.output_tokens) == (50, 10)
    for attempt in step.attempts:
        (model,) = attempt.cost.models
        assert model.billing_classes == ("subscription",)
        assert (model.input_tokens, model.output_tokens) == (50, 10)
    totals = cost.token_totals
    assert (totals.input_tokens, totals.output_tokens) == (100, 20)
    assert cost.cost.pricing_status == "not_billable"
    assert cost.cost.usd_estimate is cost.cost.known_usd_estimate is None
    api_capture.finish()
    logs = api_capture.reader.data + caplog.text.encode()
    private = (app.env["KORA_TOKEN"], RUN[3], *MESSAGES.values(), "invalid-topic")
    if any(app.env["KORA_TOKEN"] in turn for turn in app.turns):
        raise AssertionError("Personal credential in agent input")
    if any(value.encode() in logs for value in private):
        raise AssertionError("Private feedback data in diagnostics")


@pytest.mark.asyncio
async def test_feedback_with_pi(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    documented(FEEDBACK_README, command(RUN))
    source = tmp_path / "graph.py"
    source.write_text(FEEDBACK.read_text().replace("Harness.CODEX", "Harness.PI"))
    args = ["run", str(source), "--idempotency-key", "feedback-pi-001", *PARAMS]

    async with (
        personal(
            storage_dir, api_capture, preparer, [json.dumps(LABELS)], harness="pi"
        ) as app,
        running_worker(app.service),
    ):
        answer = await app.cli(*args)
        saved = await app.feedback_result(MESSAGES, "pi")

    assert json.loads(answer) == saved.output


@pytest.mark.asyncio
async def test_support_topics_from_compiled_json(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    source = support_graph(tmp_path)
    document = tmp_path / "graph.json"
    inspect = ["launchable-graphs", "support_topics"]
    trigger = [
        "trigger",
        "support_topics",
        "--wait",
        "--idempotency-key",
        "support-topics-001",
        *PARAMS,
    ]
    documented(
        FEEDBACK_README,
        f"kora compile {source.name} --format json >{document.name}",
        f"kora deploy {document.name}",
        command(inspect),
        command(trigger),
    )

    async with (
        personal(storage_dir, api_capture, preparer, [json.dumps(LABELS)]) as app,
        running_worker(app.service),
    ):
        document.write_bytes(await app.cli("compile", str(source), "--format", "json"))
        deployed = await app.cli("deploy", str(document))
        details = await app.cli(*inspect)
        answer = await app.cli(*trigger)
        source.write_text(source.read_text().replace("Classify each", "Label each"))
        newer = await app.deploy("support_topics", source)
        saved = await app.feedback_result(MESSAGES)

    assert saved.graph_version_id != newer
    assert saved.graph_version_id.encode() in deployed
    assert saved.graph_version_id.encode() in details
    assert b"support_topics" in details
    assert all(key.encode() in details for key in MESSAGES)
    assert json.loads(answer) == saved.output


def run_body(run_id: str) -> str:
    return LoginSelection(namespace="default", run_id=run_id).model_dump_json()


def documented_login(text: str) -> None:
    section = text.partition("\n### Open the console from automation\n")[2]
    literals = re.findall(r"`([^`\n]+)`", section.partition("\n### ")[0])
    if literals != [
        f"POST {LOGIN_LINK_PATH}",
        "$KORA_URL",
        "Authorization: Bearer $KORA_TOKEN",
        "Content-Type: application/json",
        SESSION_BODY,
        run_body("run_01J00000000000000000000000"),
        "url",
    ]:
        pytest.fail("Unexpected README console login example")


@pytest_asyncio.fixture
async def automation(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    caplog: pytest.LogCaptureFixture,
) -> AsyncGenerator[Personal]:
    documented_login(FEEDBACK_README.read_text(encoding="utf-8"))
    async with personal(
        storage_dir, api_capture, preparer, [json.dumps(LABELS)], https=True
    ) as app:
        with (
            caplog.at_level("WARNING", logger="uvicorn.access"),
            caplog.at_level("WARNING", logger="httpx"),
            caplog.at_level("WARNING", logger="httpcore"),
        ):
            yield app


def login_path(issued: httpx.Response, origin: str) -> SecretStr:
    try:
        url = SecretStr(LoginLinkReceipt.model_validate_json(issued.content).url)
    except ValidationError:
        raise_safe(AssertionError("Invalid console login receipt"))
    prefix = origin + REDEEM_PATH.format(code="")
    if not re.fullmatch(re.escape(prefix) + CODE_PATTERN, url.get_secret_value()):
        raise AssertionError("Expected a login link on the local HTTPS origin")
    return SecretStr(url.get_secret_value()[len(origin) :])


async def open_console(
    app: Personal, http: httpx.AsyncClient, body: str, destination: str
) -> None:
    try:
        async with app.https() as issuer:
            issued = await issuer.post(
                LOGIN_LINK_PATH,
                content=body.encode(),
                headers={
                    "Authorization": "Bearer " + app.env["KORA_TOKEN"],
                    "Content-Type": "application/json",
                },
            )
            assert issued.status_code == 201
            path = login_path(issued, app.env["KORA_URL"])

            redeemed = await http.get(path.get_secret_value(), headers=REDEMPTION)
            replay = await issuer.get(path.get_secret_value(), headers=REDEMPTION)
    except httpx.HTTPError:
        raise_safe(AssertionError("Console link exchange failed"))

    assert redeemed.status_code == 303
    if redeemed.headers.get("location") != destination:
        raise AssertionError("Unexpected console destination")
    assert replay.status_code == 401


@pytest.mark.asyncio
async def test_console_login_rejects_an_untrusted_ca_without_exposing_the_token(
    automation: Personal, tmp_path: Path
) -> None:
    other_ca = write_tls_material(tmp_path).authority
    issuer = replace(
        automation,
        env={**automation.env, CA_BUNDLE: str(other_ca), "KORA_TOKEN": CREDENTIAL},
    )

    async with automation.https() as http:
        with pytest.raises(
            AssertionError, match="^Console link exchange failed$"
        ) as error:
            await open_console(issuer, http, SESSION_BODY, "/console/session")

    assert error.value.__cause__ is error.value.__context__ is None
    assert CREDENTIAL not in str(error.getrepr(showlocals=True, truncate_locals=False))


@pytest.mark.asyncio
async def test_console_automation_opens_the_session(automation: Personal) -> None:
    expected = await automation.client.get_current_session()

    async with automation.https() as http:
        await open_console(automation, http, SESSION_BODY, "/console/session")
        current = await http.get(CURRENT_SESSION, headers=SAME_ORIGIN)

    assert current.status_code == 200
    assert CurrentSessionPage.model_validate_json(current.content) == expected.response


@pytest.mark.asyncio
async def test_console_automation_opens_the_saved_run(automation: Personal) -> None:
    async with running_worker(automation.service):
        await automation.cli("run", str(FEEDBACK), *RUN[2:])
        listing = await automation.cli(*INSPECT)
        saved = await automation.feedback_result(MESSAGES)
    destination = f"/console/runs/default/{saved.run_id}"
    result = f"/console/api/v1/namespaces/default/runs/{saved.run_id}/result"

    async with automation.https() as http:
        await open_console(automation, http, run_body(saved.run_id), destination)
        response = await http.get(result, headers=SAME_ORIGIN)

    assert response.status_code == 200
    assert saved.run_id.encode() in listing.split()
    assert RunResult.model_validate_json(response.content) == saved


CONFIGURE = ["webhook", "set", "support_topics", "orders", "--json"]
ORDERS = {
    "M1": "Missing parcel",
    "M2": "Double charge",
    "M3": "Invoice?",
    "M4": "Late shipment",
}
CREATE_KEY = """import base64, secrets, sys

with open(sys.argv[1], "xb") as file:
    file.write(b"whsec_" + base64.b64encode(secrets.token_bytes(32)))
"""
SEND_ORDERS = """import base64, hmac, http.client, os, ssl, sys, time
from pathlib import Path

key = base64.b64decode(Path(sys.argv[1]).read_bytes().removeprefix(b"whsec_"))
body = b'{"M1":"Missing parcel","M2":"Double charge",\
"M3":"Invoice?","M4":"Late shipment"}'
delivery = "orders-001"
stamp = str(int(time.time()))
signed = f"{delivery}.{stamp}.".encode() + body
signature = base64.b64encode(hmac.digest(key, signed, "sha256")).decode()
tls = ssl.create_default_context(cafile=os.getenv("KORA_CA_BUNDLE"))
client = http.client.HTTPSConnection("127.0.0.1", 8000, context=tls, timeout=10)
client.request("POST", "/api/v1/hooks/default/support_topics/orders", body, {
    "Content-Type": "application/json", "webhook-id": delivery,
    "webhook-timestamp": stamp, "webhook-signature": "v1," + signature,
})
response = client.getresponse()
print(response.status, response.read().decode())
client.close()
"""


def documented_orders(text: str) -> None:
    after = text.partition("\n### Receive a signed webhook locally\n")[2]
    section = after.partition("\n### ")[0]
    if f"`{CA_BUNDLE}`" not in section or shell_blocks(section) != [
        rf"""(
  set -eu
  umask 077
  mkdir -p -m 700 "$base/webhook-keys"
  cd "$base/manual"
  output="$(mktemp ./startup.XXXXXX)"
  KORA_PERSONAL_CODEX="$codex" KORA_API_CONSOLE=1 \
    KORA_API_HTTPS_ORIGIN={README_HTTPS} \
    KORA_API_TLS_CERT_FILE=/path/to/cert.pem KORA_API_TLS_KEY_FILE=/path/to/key.pem \
    KORA_API_WEBHOOK_SECRETS="$base/webhook-keys" \
    exec "$base/app/bin/kora" api --port {README_HTTPS.port} >"$output"
)""",
        f"""export KORA_URL={README_HTTPS}
binding=$({command(CONFIGURE)} | jq -er '.items[0].binding_id') &&
  key="$base/webhook-keys/WEBHOOK_$binding" &&
  (umask 077; python3 - "$key" <<'PY'
{CREATE_KEY}PY
)""",
        f"""python3 - "$key" <<'PY'
{SEND_ORDERS}PY""",
    ]:
        pytest.fail("Unexpected README webhook commands")


async def orders_example(
    app: Personal, key: Path, action: Literal["create", "alter", "send"]
) -> bytes:
    if action == "create":
        source = CREATE_KEY
    else:
        source = SEND_ORDERS.replace("time.time()", "sys.argv[2]").replace(
            "8000, context=tls", "int(sys.argv[3]), context=tls"
        )
        if action == "alter":
            source = source.replace(", body, {", ', body + b" ", {')
    child = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            "-c",
            source,
            str(key),
            str(int(app.clock.now().timestamp())),
            str(httpx.URL(app.env["KORA_URL"]).port),
            env={CA_BUNDLE: app.env[CA_BUNDLE]},
            umask=0o077,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    )
    result = await collect_cli(child, 15)
    if result.code != 0 or result.stderr or (action == "create" and result.stdout):
        raise AssertionError(f"Webhook example failed during {action}")
    return result.stdout


@pytest.mark.asyncio
async def test_orders_webhook_signs_the_exact_body_and_replays_once(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    documented_orders(FEEDBACK_README.read_text(encoding="utf-8"))
    payload = json.dumps(ORDERS, separators=(",", ":")).encode()
    assert f"body = {payload!r}" in SEND_ORDERS.splitlines()
    source = support_graph(tmp_path)
    hooks = storage_dir / "webhook-keys"
    hooks.mkdir(mode=0o700)
    async with personal(
        storage_dir, api_capture, preparer, [json.dumps(LABELS)], hooks=hooks
    ) as app:
        assert isinstance(app.clock, AuthorityClock)
        version = await app.deploy("support_topics", source)
        binding = WebhookResponse.model_validate_json(await app.cli(*CONFIGURE))
        (sender,) = binding.items
        key = hooks / f"WEBHOOK_{sender.binding_id}"
        await orders_example(app, key, "create")
        assert stat.S_IMODE(key.stat().st_mode) == 0o600

        async with running_worker(app.service):
            altered = await orders_example(app, key, "alter")
            accepted = await orders_example(app, key, "send")
            assert accepted.startswith(b"201 ")
            receipt = AcceptedRun.model_validate_json(accepted[4:])
            saved = await app.feedback_result(ORDERS)
            replay = await orders_example(app, key, "send")
            page = await app.client.list_runs("default", graph="support_topics")

    assert altered.startswith(b"401 ")
    assert replay.startswith(b"200 ")
    assert json.loads(replay[4:]) == json.loads(accepted[4:])
    (run,) = page.response.items
    assert run.run_id == saved.run_id == receipt.run_id
    assert saved.graph_version_id == receipt.graph_version_id == version
    assert len(app.turns) == 1
    api_capture.finish()
    logs = api_capture.reader.data + caplog.text.encode()
    encoded = SecretBytes(key.read_bytes().removeprefix(b"whsec_"))
    raw = SecretBytes(base64.b64decode(encoded.get_secret_value(), validate=True))
    assert len(raw.get_secret_value()) == 32
    if encoded.get_secret_value().decode() in app.turns[0]:
        raise AssertionError("Webhook key in agent input")
    if any(
        value in logs
        for value in (
            app.env["KORA_TOKEN"].encode(),
            encoded.get_secret_value(),
            raw.get_secret_value(),
            signed(
                app.clock, payload, message="orders-001", key=raw.get_secret_value()
            )["webhook-signature"].encode(),
            b"orders-001",
            *[message.encode() for message in ORDERS.values()],
        )
    ):
        raise AssertionError("Private webhook data in logs")


async def start_report(
    app: Personal, version: str, params: OpaqueObject
) -> AcceptedRun:
    request = TriggerRequest(graph_version=version, params=params)
    start = await app.client.trigger("default", "weekly_report", request)
    assert isinstance(start.response, AcceptedRun)
    return start.response


@pytest.mark.asyncio
async def test_weekly_report_release_gate_on_saved_runs(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    compare = ["eval", "compare", "weekly_report", "--namespace", "default", "--json"]
    gate = ".counts.regressed == 0 and .counts.incomplete == 0"
    strict = ".counts | .total > 0 and .incomplete == 0 and .candidate_passed == .total"
    report_path = tmp_path / "report.json"
    documented(
        WEEKLY_REPORT_README,
        f"{command(compare)} <comparison.json >{report_path.name} &&",
        f"  jq -e '{gate}' {report_path.name}",
    )
    friday = ROOT / "examples/friday-report"
    params = OpaqueObject(
        {"messages": json.loads((friday / "messages.json").read_bytes())}
    )
    expected = OpaqueObject(json.loads((friday / "expected.json").read_bytes()))
    source = ROOT / "examples/weekly-report/graph.py"
    candidate = tmp_path / "graph.py"
    candidate.write_text(
        source.read_text().replace("Classify the messages", "Label the messages")
    )
    correct = json.dumps(
        {
            "groups": [
                {"topic": "delivery", "message_ids": ["M1", "M3", "M4"]},
                {"topic": "billing", "message_ids": ["M2", "M5"]},
            ]
        }
    )
    wrong = json.dumps(
        {
            "groups": [
                {"topic": "delivery", "message_ids": ["M1", "M3", "M4", "M5"]},
                {"topic": "billing", "message_ids": ["M2"]},
            ]
        }
    )
    jq = shutil.which("jq")
    reports: list[EvalReport] = []
    jq_exits: dict[str, list[int]] = {gate: [], strict: []}
    answers = [correct, wrong, wrong]

    async with personal(storage_dir, api_capture, preparer, answers) as app:
        before = await app.deploy("weekly_report", source)
        after = await app.deploy("weekly_report", candidate)
        runs: list[AcceptedRun] = []
        async with running_worker(app.service):
            for version in (before, after, before):
                started = await start_report(app, version, params)
                finished = await completed_report(app.delivered, params)
                assert "run_" + finished.run_id == started.run_id
                assert started.graph_version_id == version
                runs.append(started)
        a_pass, b_fail, a_fail = runs
        pending = await start_report(app, after, params)
        pairs = [
            (b_fail, a_pass),
            (a_pass, b_fail),
            (a_pass, pending),
            (pending, a_pass),
            (a_fail, b_fail),
        ]

        for baseline, other in pairs:
            comparison = EvalCompareRequest(
                baseline_version_id=baseline.graph_version_id,
                candidate_version_id=other.graph_version_id,
                cases=(
                    EvalCase(
                        id="friday-distinct-customers",
                        baseline_run_id=baseline.run_id,
                        candidate_run_id=other.run_id,
                        expected=expected,
                    ),
                ),
            )
            result = await app.cli(
                *compare, stdin=comparison.model_dump_json().encode()
            )
            reports.append(EvalReport.model_validate_json(result))
            if jq is not None:
                report_path.write_bytes(result)
                for expression, exits in jq_exits.items():
                    checked = subprocess.run(
                        [jq, "-e", expression, str(report_path)],
                        capture_output=True,
                        timeout=5,
                        check=False,
                        env={},
                    )
                    exits.append(checked.returncode)
        retained = await app.client.list_runs("default", graph="weekly_report")

    counts = [report.counts for report in reports]
    gate_exits = [int(c.regressed > 0 or c.incomplete > 0) for c in counts]
    strict_exits = [
        int(c.total == 0 or c.incomplete > 0 or c.candidate_passed != c.total)
        for c in counts
    ]

    assert before != after
    assert {item.run_id: item.status for item in retained.response.items} == {
        a_pass.run_id: "succeeded",
        b_fail.run_id: "succeeded",
        a_fail.run_id: "succeeded",
        pending.run_id: "pending",
    }
    assert [
        (case.baseline, case.candidate, case.change)
        for report in reports
        for case in report.cases
    ] == [
        ("fail", "pass", "fixed"),
        ("pass", "fail", "regressed"),
        ("pass", "pending", "incomplete"),
        ("pending", "pass", "incomplete"),
        ("fail", "fail", "still_failing"),
    ]
    assert [{key: n for key, n in c.model_dump().items() if n} for c in counts] == [
        {"total": 1, "candidate_passed": 1, "fixed": 1},
        {"total": 1, "baseline_passed": 1, "regressed": 1},
        {"total": 1, "baseline_passed": 1, "incomplete": 1},
        {"total": 1, "candidate_passed": 1, "incomplete": 1},
        {"total": 1, "still_failing": 1},
    ]
    assert len(app.turns) == 3
    assert gate_exits == [0, 1, 1, 1, 0]
    assert strict_exits == [0, 1, 1, 1, 1]
    if jq is not None:
        assert jq_exits == {gate: gate_exits, strict: strict_exits}
