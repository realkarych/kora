import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.bootstrap import initialize
from kora.db.connection import Database
from kora.graph import CompiledGraph, compile_graph
from kora.models.action_status import DryRunAction
from kora.models.graphs import DeployRequest, DeployResponse, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.protocols.time import SystemClock
from kora.runner.identity import IdentityObservation, NativeIdentityReader
from kora.standalone._startup import prepare_directory
from kora.standalone.personal_service import PersonalService
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_mcp import running_worker, tool, tools
from tests.api.test_personal_lease_recovery import LeaseClock, isolated_process
from tests.cli.process import kora
from tests.client.support import running_app

__all__ = ["api_capture", "preparer", "storage_dir"]

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "personal-extensions"


class LocalService(PersonalService):
    def data_directory(self, database: Database) -> Path:
        return self.executable.parent / ".kora-data"

    pid: int

    def process_identity(self) -> IdentityObservation:
        return NativeIdentityReader().read(self.pid)


@asynccontextmanager
async def worker(service: LocalService) -> AsyncGenerator[None, None]:
    async with isolated_process() as process:
        service.pid = process.pid
        async with running_worker(service):
            yield


async def until(client: KoraClient, run_id: str, expected: str) -> None:
    async with asyncio.timeout(35):
        while True:
            history = (await client.list_run_events("default", run_id)).response.items
            if any(item.kind == expected for item in history):
                return
            assert not any(item.kind == "run.failed" for item in history), [
                (item.kind, item.node_path, item.reason) for item in history
            ]
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_personal_extension_chain(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential is not None
    prepare_directory(storage_dir)
    env = {"KORA_STATE_DIR": str(storage_dir)}
    secret = b"private-example-value-403"
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    async with (
        running_app(service.application(preparer)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
    ):
        operator = {
            "KORA_URL": url,
            "KORA_TOKEN": issued.cli_credential,
            "KORA_NAMESPACE": "default",
        }
        deployed = await kora(["deploy", str(EXAMPLE / "graph.py"), "--json"], operator)
        assert deployed.code == 0, deployed
        version = DeployResponse.model_validate_json(deployed.stdout).graph_version_id
        for node in ("read", "write", "append", "check"):
            installed = await kora(
                [
                    "extensions",
                    "install",
                    version,
                    node,
                    str(EXAMPLE / f"{node}.py"),
                    "--json",
                ],
                env,
            )
            assert installed.code == 0, installed
        registered = await kora(
            ["secrets", "set", version, "write", "token", "--json"], env, stdin=secret
        )
        assert registered.code == 0, registered
        args = ["poll", "personal_extensions", version, "demo", "--json"]
        item = (EXAMPLE / "item.json").read_bytes()

        polled = await kora(args, operator, stdin=item)
        replay = await kora(args, operator, stdin=item)
        accepted = AcceptedRun.model_validate_json(polled.stdout)
        run_id = accepted.run_id
        await until(client, run_id, "node.waiting")
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    await service.recover()
    async with (
        running_app(service.application(preparer)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
    ):
        operator["KORA_URL"] = url
        rejected = await kora(
            ["runs", "signal", run_id, "release", "confirmed", "--json"],
            operator,
            stdin=b'{"value":false}',
        )
        async with tools(url, issued, "operating") as session:
            response = await tool(
                session,
                "kora_signal_run",
                {
                    "namespace": "default",
                    "run_id": run_id,
                    "node": "release",
                    "event": "confirmed",
                    "payload": {"value": 42},
                },
            )
        await until(client, run_id, "run.succeeded")
        result = (await client.get_run_result("default", run_id)).response
        actions = (await client.list_run_actions("default", run_id)).response
        receipt = actions.items[0]
        assert isinstance(receipt, DryRunAction)
        lookup = await kora(
            ["actions", run_id, "--lookup", receipt.intent_digest, "--receipt"],
            operator,
        )
        async with tools(url, issued, "operating") as session:
            observed = await tool(
                session,
                "kora_actions",
                {
                    "namespace": "default",
                    "run_id": run_id,
                    "lookup": receipt.intent_digest,
                },
            )
        removed = await kora(
            ["secrets", "remove", version, "write", "token", "--json"], env
        )

    assert polled.code == replay.code == lookup.code == 0
    assert polled.stdout == replay.stdout
    assert rejected.code != 0
    assert b"API006" in rejected.stdout
    assert receipt.intent_digest.encode() in lookup.stdout
    assert observed["items"] == actions.model_dump(mode="json")["items"]
    assert removed.code == 0
    assert response["run_id"] == run_id
    assert (
        secret
        not in registered.stdout + registered.stderr + removed.stdout + removed.stderr
    )
    assert len(actions.items) == 1
    assert receipt.status == "reconciled"
    assert result.output == {
        "destination": "confluence:reports",
        "dry_run": True,
        "status": "reconciled",
        "intent_digest": receipt.intent_digest,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["cancel", "expire", "signal"])
async def test_personal_signal_lifecycle(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    decision: str,
) -> None:
    clock = LeaseClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential is not None
    prepare_directory(storage_dir)
    source = storage_dir / "graph.py"
    source.write_text(
        (EXAMPLE / "graph.py").read_text().split("    read =")[0]
        + """
    _release = node.wait(
        "release", inputs=[Input("data", PARAMS)], event="confirmed",
        timeout_seconds=60, output_schema=Data,
    )
"""
    )
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph)
    request = DeployRequest(
        graph="personal_extensions", ir=OpaqueObject(compiled.document), resources=()
    )
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    async with (
        running_app(service.application(preparer)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
    ):
        version = (await client.deploy("default", request)).response.graph_version_id
        start = TriggerRequest(
            params=OpaqueObject({"value": 40}), graph_version=version
        )
        accepted = (
            await client.trigger("default", "personal_extensions", start, "trial")
        ).response
        assert isinstance(accepted, AcceptedRun)
        run_id = accepted.run_id
        await until(client, run_id, "node.waiting")
        env = {
            "KORA_URL": url,
            "KORA_TOKEN": issued.cli_credential,
            "KORA_NAMESPACE": "default",
        }
        args = ["runs", "signal", run_id, "release", "confirmed", "--json"]

        if decision == "expire":
            clock.expire()
            await until(client, run_id, "run.failed")
        elif decision == "cancel":
            await kora(["cancel", run_id, "--json"], env)
            await until(client, run_id, "run.cancelled")
        else:
            delivered = await kora(args, env, stdin=b'{"value":42}')
            assert delivered.code == 0, delivered
            await until(client, run_id, "run.succeeded")
        late = await kora(args, env, stdin=b'{"value":43}')
        history = (await client.list_run_events("default", run_id)).response.items

    assert late.code != 0
    assert b"API006" in late.stdout
    assert sum(item.kind == "wait.resolved" for item in history) == int(
        decision == "signal"
    )
    assert sum(item.kind == "wait.timed_out" for item in history) == int(
        decision == "expire"
    )
    assert sum(item.kind == "attempt.claimed" for item in history) == int(
        decision != "cancel"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider", ["github", "github_issue", "gitlab", "confluence", "telegram"]
)
async def test_offline_receipt(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    provider: str,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential is not None
    prepare_directory(storage_dir)
    source = storage_dir / "graph.py"
    source.write_text(
        (EXAMPLE / "graph.py").read_text().split("    read =")[0]
        + f"""
    _publish = node.publish(
        "publish", inputs=[Input("data", PARAMS)], destination="{provider}:reports",
        output_schema=Receipt,
    )
"""
    )
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph)
    request = DeployRequest(
        graph="personal_extensions", ir=OpaqueObject(compiled.document), resources=()
    )
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    async with (
        running_app(service.application(preparer)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
    ):
        version = (await client.deploy("default", request)).response.graph_version_id
        start = TriggerRequest(
            params=OpaqueObject({"value": 40}), graph_version=version
        )

        accepted = (
            await client.trigger("default", "personal_extensions", start, "publish")
        ).response
        assert isinstance(accepted, AcceptedRun)
        await until(client, accepted.run_id, "run.succeeded")
        actions = (await client.list_run_actions("default", accepted.run_id)).response
        result = (await client.get_run_result("default", accepted.run_id)).response

    [receipt] = actions.items
    assert isinstance(receipt, DryRunAction)
    assert receipt.status == ("created" if provider == "telegram" else "reconciled")
    assert result.output == {
        "dry_run": True,
        "destination": provider + ":reports",
        "status": receipt.status,
        "intent_digest": receipt.intent_digest,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [False, True])
async def test_step_rejects_secret_output_or_changed_module(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    mismatch: bool,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential is not None
    prepare_directory(storage_dir)
    source = storage_dir / "graph.py"
    module = storage_dir / "module.py"
    script = (
        b"import json, sys\nrequest = json.load(sys.stdin)\n"
        b'print(json.dumps({"outcome": request["secrets"]["token"]}))\n'
    )
    module.write_bytes(b'print(\'{"outcome":"pass"}\')' if mismatch else script)
    source.write_text(
        (EXAMPLE / "graph.py").read_text().split("    read =")[0]
        + f"""
    _read = node.step(
        "read", inputs=[Input("data", PARAMS)], effect="read_only",
        output_schema=Verdict, sha256="{sha256(script).hexdigest()}", secrets=["token"],
    )
"""
    )
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph)
    request = DeployRequest(
        graph="personal_extensions", ir=OpaqueObject(compiled.document), resources=()
    )
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    env = {"KORA_STATE_DIR": str(storage_dir)}
    secret = b"private-secret-test-700"
    async with (
        running_app(service.application(preparer)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
    ):
        version = (await client.deploy("default", request)).response.graph_version_id
        install = await kora(
            ["extensions", "install", version, "read", str(module)], env
        )
        token = await kora(
            ["secrets", "set", version, "read", "token"], env, stdin=secret
        )
        assert install.code == token.code == 0
        start = TriggerRequest(
            params=OpaqueObject({"value": 40}), graph_version=version
        )

        accepted = (
            await client.trigger("default", "personal_extensions", start, "private")
        ).response
        assert isinstance(accepted, AcceptedRun)
        await until(client, accepted.run_id, "run.failed")
        history = (await client.list_run_events("default", accepted.run_id)).response

    assert (
        secret not in token.stdout + token.stderr + history.model_dump_json().encode()
    )
    assert secret.decode() not in str(api_capture.finish())
    assert sum(item.kind == "attempt.failed" for item in history.items) == 1
    assert not any(item.kind == "attempt.succeeded" for item in history.items)
