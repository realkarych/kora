import asyncio
import json
import signal
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from typing import Literal

import pytest

from kora.__main__ import main
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.cli.graphs import deploy_with_retry
from kora.client import ApiError, KoraClient
from kora.client.documents import graph_deployment
from kora.client.transport import DeployedGraphVersion
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.models.errors import ApiErrorEnvelope
from kora.models.graphs import DeployRequest, DeployResponse
from tests.api.deployment_cases import (
    HARNESS,
    deployment_token,
    preparer,
    skeleton_ir,
    write_graph,
)
from tests.api.support import api_capture, application, deployment_services
from tests.cli.process import PROCESS_DEADLINE_SECONDS, collect_cli, kora, stop_cli
from tests.client.support import BOUND, running_app
from tests.support.observability import ProcessResult

__all__ = ["api_capture", "preparer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["timeout", "cancel"])
async def test_cli_collection_reaps_the_child_on_interruption(
    interruption: Literal["timeout", "cancel"],
) -> None:
    child_stdin, release_child = socket.socketpair()
    collecting = asyncio.Event()

    async def collect() -> ProcessResult:
        collecting.set()
        timeout = 0 if interruption == "timeout" else PROCESS_DEADLINE_SECONDS
        return await collect_cli(launch, timeout)

    with child_stdin, release_child:
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-c",
                "import sys; sys.stdin.buffer.read()",
                stdin=child_stdin.fileno(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        )
        process = await launch
        collection = asyncio.create_task(collect())
        try:
            await asyncio.wait_for(collecting.wait(), PROCESS_DEADLINE_SECONDS)
            if interruption == "cancel":
                collection.cancel("original cancellation")
                asyncio.get_running_loop().call_soon(
                    collection.cancel, "cancellation during cleanup"
                )
            done, _ = await asyncio.wait({collection}, timeout=PROCESS_DEADLINE_SECONDS)
            assert collection in done
            if interruption == "timeout":
                with pytest.raises(TimeoutError):
                    await collection
            else:
                with pytest.raises(
                    asyncio.CancelledError, match="original cancellation"
                ):
                    await collection
            returncode = process.returncode
        finally:
            release_child.close()
            await asyncio.gather(collection, return_exceptions=True)
            await stop_cli(launch, None)

    assert returncode == -signal.SIGKILL


@pytest.mark.asyncio
async def test_cli_cancellation_preserves_a_failed_launch_as_its_cause(
    tmp_path: Path,
) -> None:
    collecting = asyncio.Event()
    finish_launch = asyncio.Event()

    async def missing_executable() -> asyncio.subprocess.Process:
        await finish_launch.wait()
        return await asyncio.create_subprocess_exec(str(tmp_path / "absent-cli"))

    async def collect() -> ProcessResult:
        collecting.set()
        return await collect_cli(launch, PROCESS_DEADLINE_SECONDS)

    launch = asyncio.create_task(missing_executable())
    collection = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(collecting.wait(), PROCESS_DEADLINE_SECONDS)
        collection.cancel("cancelled during launch")
        finish_launch.set()
        with pytest.raises(
            asyncio.CancelledError, match="cancelled during launch"
        ) as cancelled:
            await collection
    finally:
        finish_launch.set()
        await asyncio.gather(launch, collection, return_exceptions=True)

    assert isinstance(cancelled.value.__cause__, FileNotFoundError)


@pytest.mark.asyncio
async def test_cli_deploy_without_files(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> None:
    token = await deployment_token(database)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    graph = write_graph(tmp_path, "skeleton.ir.json", skeleton_ir())
    refused = write_graph(tmp_path, "refused.ir.json", skeleton_ir(harness="claude"))

    async with running_app(app) as origin:
        environment = {"KORA_URL": origin, "KORA_TOKEN": token}
        human = await kora(
            ["deploy", str(graph)], environment | {"KORA_LOG_LEVEL": "DEBUG"}
        )
        machine = await kora(["deploy", str(graph), "--json"], environment)
        refusal = await kora(["deploy", str(refused), "--json"], environment)
        plain_refusal = await kora(["deploy", str(refused)], environment)

    response = DeployResponse.model_validate_json(machine.stdout)
    envelope = ApiErrorEnvelope.model_validate_json(refusal.stdout)
    assert (human.code, machine.code, refusal.code) == (0, 0, 1)
    assert human.stdout.decode().startswith(
        f"published graph version {response.graph_version_id} (number 1"
    )
    records = {str(record["event"]): record for record in human.records()}
    assert records["cli.deploy.finished"]["outcome"] == "ok"
    assert str(records["client.request.completed"]["request_id"]).startswith("req_")
    assert response.reused
    assert envelope.error.code == "API003"
    assert plain_refusal.code == 1
    assert plain_refusal.stdout == b""
    assert plain_refusal.stderr.startswith(b"kora: API003: ")
    assert b"KORA_TOKEN" not in human.stderr + machine.stderr + refusal.stderr
    assert token.encode() not in human.stderr + machine.stderr + refusal.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_busy_deployment_releases_the_slot_before_retry_or_cancellation(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    cancel: bool,
) -> None:
    token = await deployment_token(database)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    deployment = graph_deployment(skeleton_ir())
    refused = asyncio.Event()
    attempts: list[DeployRequest] = []
    errors: list[tuple[int, str]] = []

    class ConcurrentClient(KoraClient):
        async def deploy(
            self, namespace: str, request: DeployRequest
        ) -> DeployedGraphVersion:
            attempts.append(request)
            if len(attempts) == 1:
                async with preparer.hold():
                    try:
                        return await super().deploy(namespace, request)
                    except ApiError as error:
                        errors.append((error.status, error.code))
                        refused.set()
                        raise
            return await super().deploy(namespace, request)

    async with ConcurrentClient("http://127.0.0.1", token, asgi_app=app) as client:
        async with asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(deploy_with_retry(client, deployment))
            await asyncio.wait_for(refused.wait(), BOUND)
            if cancel:
                pending.cancel()

    assert errors == [(503, "API011")]
    assert attempts == [deployment.request] * (1 if cancel else 2)
    assert pending.cancelled() is cancel
    if not cancel:
        assert pending.result().response.number == 1
        assert not pending.result().response.reused
    assert not preparer.busy
    assert database.units_in_flight() == 0


@asynccontextmanager
async def refused_deploy_pair() -> AsyncGenerator[tuple[socket.socket, socket.socket]]:
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as peer, ExitStack() as held:
        async with asyncio.timeout(BOUND):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.setblocking(False)
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                address = listener.getsockname()
                peer.setblocking(False)
                await loop.sock_connect(peer, address)
                readable = asyncio.Event()
                loop.add_reader(listener.fileno(), readable.set)
                try:
                    await readable.wait()
                finally:
                    loop.remove_reader(listener.fileno())
                accepted = held.enter_context(listener.accept()[0])
                assert accepted.getpeername() == peer.getsockname()
                assert accepted.getsockname() == peer.getpeername() == address
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as control:
                control.setblocking(False)
                with pytest.raises(ConnectionRefusedError):
                    await loop.sock_connect(control, address)
        yield accepted, peer


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["error", "cancel"])
async def test_refused_deploy_pair_releases_both_endpoints_on_interruption(
    interruption: Literal["error", "cancel"],
) -> None:
    endpoints: list[socket.socket] = []

    async def interrupt() -> None:
        async with refused_deploy_pair() as pair:
            endpoints.extend(pair)
            if interruption == "error":
                raise ValueError("deploy interrupted")
            task = asyncio.current_task()
            assert task is not None
            task.cancel("deploy interrupted")
            await asyncio.Event().wait()

    expected = ValueError if interruption == "error" else asyncio.CancelledError
    async with asyncio.timeout(BOUND):
        with pytest.raises(expected, match="deploy interrupted"):
            await asyncio.create_task(interrupt())

    assert len(endpoints) == 2
    assert all(endpoint.fileno() == -1 for endpoint in endpoints)


@pytest.mark.asyncio
async def test_cli_deploy_refuses_locally_before_sending(tmp_path: Path) -> None:
    graph = write_graph(tmp_path, "skeleton.ir.json", skeleton_ir())
    malformed = tmp_path / "malformed.ir.json"
    malformed.write_text('{"graph": {"id": "skeleton"}, "graph": {}}', encoding="utf-8")

    async with refused_deploy_pair() as (accepted, peer):
        origin = f"http://127.0.0.1:{accepted.getsockname()[1]}"
        unconfigured = await kora(["deploy", str(graph)], {"KORA_URL": origin})
        invalid = await kora(
            ["deploy", str(malformed)], {"KORA_URL": origin, "KORA_TOKEN": "token"}
        )
        unreachable = await kora(
            ["deploy", str(graph), "--json"],
            {"KORA_URL": origin, "KORA_TOKEN": "token"},
        )
        refused_origin = await kora(
            ["deploy", str(graph)],
            {"KORA_URL": "http://localhost:9", "KORA_TOKEN": "token"},
        )
        levelled = await kora(
            ["deploy", str(graph)],
            {
                "KORA_URL": origin,
                "KORA_TOKEN": "token",
                "KORA_LOG_COMPONENT_LEVELS": "client=DEBUG,mcp=DEBUG",
            },
        )
        quiet = await kora(
            ["deploy", str(graph)], {"KORA_URL": origin, "KORA_TOKEN": "token"}
        )
        assert accepted.getpeername() == peer.getsockname()

    assert accepted.fileno() == peer.fileno() == -1
    record = json.loads(unreachable.stdout)
    assert (unconfigured.code, unconfigured.stdout) == (78, b"")
    assert b"KORA_TOKEN: missing" in unconfigured.stderr
    assert (invalid.code, invalid.stdout) == (2, b"")
    assert b"not valid JSON" in invalid.stderr
    assert b"kora compile" in invalid.stderr
    assert unreachable.code == 1
    assert record["error"]["origin"] == "client"
    assert record["error"]["code"] == "CLT001"
    assert (quiet.code, quiet.stdout) == (1, b"")
    assert (refused_origin.code, refused_origin.stdout) == (78, b"")
    assert b"KORA_URL: invalid" in refused_origin.stderr
    assert levelled.code == 1
    assert (
        quiet.stderr == b"kora: CLT001: The API connection could not be established.\n"
    )
    assert b"client.request" in levelled.stderr


@pytest.mark.asyncio
async def test_deploy_distinguishes_absent_and_empty_files(tmp_path: Path) -> None:
    env = {"KORA_URL": "http://127.0.0.1:8000", "KORA_TOKEN": "token"}
    empty = tmp_path / "empty.json"
    empty.touch()

    missing = await kora(["deploy", str(tmp_path / "private.json")], env)
    invalid = await kora(["deploy", str(empty)], env)

    assert missing.code == invalid.code == 2
    assert b"file not found" in missing.stderr
    assert b"input is empty or not valid JSON" in invalid.stderr
    assert b"kora compile" in invalid.stderr
    assert str(tmp_path).encode() not in missing.stderr + invalid.stderr


def test_deploy_syntax_errors_report_only_numeric_positions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = {"KORA_URL": "http://127.0.0.1:8000", "KORA_TOKEN": "token"}
    cases = [
        ("json", '{"private_key": "private_value",\n  ]}', 3),
        ("yaml", "private_key: [private_value,\n  }", 3),
        ("yaml", "private_key: private_value\nprivate_key: other", 1),
        ("yaml", '{"private_key": "private_value",\n  "private_key": 1}', 3),
        ("yml", '{"private_key": "private_value",\n    "private_key": 1}', 5),
        ("yaml", '{"private_key": NaN}', None),
    ]
    for suffix, body, column in cases:
        path = tmp_path / f"private_path.{suffix}"
        path.write_text(body, encoding="utf-8")
        args = ["deploy", str(path)]
        position = "" if column is None else f" (line 2, column {column})"
        problem = "not_json" if suffix == "json" else "not_yaml"

        human = main(args, env)
        plain = capsys.readouterr()
        machine = main([*args, "--json"], env)
        raw = capsys.readouterr()

        assert human == machine == 2
        assert plain.out == raw.err == ""
        if column is not None:
            assert position in plain.err
        error = json.loads(raw.out)["error"]
        assert error["code"] == "API003"
        assert error["details"] == {
            "problem": problem,
            **({} if column is None else {"line": 2, "column": column}),
        }
        assert "private" not in plain.err + raw.out
