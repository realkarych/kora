import asyncio
import fcntl
import json
import os
import signal
import stat
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from kora.client import ClientError, KoraClient
from kora.client.errors import Failure, Outcome
from kora.db.bootstrap import default_credential
from kora.db.connection import Database
from kora.db.first_claim_basis import FirstClaimBasis, read_first_claim_basis
from kora.db.identifiers import encode
from kora.db.migrations import current_revision
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.tables import first_claim_catalog_tables
from kora.models.graphs import DeployResponse
from kora.models.run_events import RunEventPage
from kora.models.runs import AcceptedRun
from kora.models.worker_claims import WorkerClaimRequest
from kora.runner.filesystem import open_local_directory
from kora.runner.identity import NativeIdentityReader
from kora.runner.peers import live_identity
from tests.api.claim_restart_process import lose_claim_response
from tests.api.scheduler_claim_support import service_identity
from tests.api.serving_lifecycle_child import serving_event
from tests.api.test_installed_workers import assert_port_closed, available_port
from tests.api.test_packaging import (
    LOOPBACK,
    SCHEMA,
    SERVE_TIMEOUT,
    diagnostics,
    installed_cli,
    read_bound_port,
    serving_installation,
    terminate_installed_api,
)
from tests.api.worker_support import registration
from tests.cli.process import collect_cli
from tests.db.test_bootstrap import digest, seed_namespace, snapshot
from tests.db.test_first_claim_basis_migration import upgrade_to_predecessor
from tests.engine.claim_support import read_claim_state, state
from tests.support.databases import (
    copy_sqlite_template,
    marker_only_sqlite,
    sqlite_settings,
)

__all__ = ["serving_installation"]

CHILD = Path(__file__).with_name("standalone_startup_child.py")
EXAMPLE = Path(__file__).parents[2] / "examples" / "walking-skeleton" / "graph.py"
MAIN = Path(".kora-data/kora.db")
Rows = list[dict[str, object]]
Registry = tuple[Rows, Rows, Rows]


async def launch(
    python: Path,
    directory: Path,
    port: int = 0,
    *,
    stdout: int = asyncio.subprocess.PIPE,
    stderr: int = asyncio.subprocess.PIPE,
    new_session: bool = True,
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        python,
        "-I",
        CHILD,
        str(port),
        cwd=directory,
        env={"PATH": os.defpath, "KORA_LOG_COMPONENT_LEVELS": "scheduler=DEBUG"},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        start_new_session=new_session,
    )


@asynccontextmanager
async def running(
    python: Path, directory: Path, records: list[bytes], *, restart: bool = False
) -> AsyncGenerator[tuple[str, asyncio.subprocess.Process]]:
    child = await launch(python, directory)
    try:
        port, early = await read_bound_port(child)
        yield f"http://{LOOPBACK}:{port}", child
    finally:
        if restart and child.returncode is None:
            child.send_signal(signal.SIGINT)
            try:
                async with asyncio.timeout(SERVE_TIMEOUT):
                    output, trailing = await child.communicate()
            finally:
                if child.returncode is None:
                    await terminate_installed_api(child)
        else:
            output, trailing = await terminate_installed_api(child)

    assert child.returncode == (130 if restart else 0)
    if output:
        raise AssertionError("unexpected additional output from the installed process")
    records.extend((early, trailing))
    outcomes = [
        row["outcome"]
        for row in diagnostics(early)
        if row["event"] == "db.bootstrap.completed"
    ]
    assert outcomes == ["already_initialized" if restart else "initialized"]
    assert (b"db.migration.finished" in early) is not restart
    assert b"api.serving_draining" in trailing
    assert b"api.serving_stopped" in trailing
    await assert_port_closed(port)


async def read_credentials(child: asyncio.subprocess.Process) -> tuple[str, str]:
    assert child.stdout is not None
    async with asyncio.timeout(SERVE_TIMEOUT):
        cli = (await child.stdout.readline()).decode().strip()
        mcp = (await child.stdout.readline()).decode().strip()
    if not cli.startswith("KORA_TOKEN=") or not mcp.startswith("KORA_MCP_TOKEN="):
        raise AssertionError("incorrect credential labels")
    return cli.partition("=")[2], mcp.partition("=")[2]


async def saved(directory: Path) -> tuple[Registry, dict[str, Rows]]:
    database = Database(sqlite_settings(directory / MAIN), observe_sqlite_serving=True)
    try:
        return await snapshot(database), await state(database)
    finally:
        await database.close_sqlite_serving()


def assert_grants(registry: Registry, cli: str, mcp: str) -> None:
    namespaces, tokens, markers = registry
    [namespace] = namespaces
    [marker] = markers
    assert namespace["name"] == "default"
    assert namespace["id"] == marker["namespace_id"]
    assert len(tokens) == 2
    grants = {token["digest"]: token for token in tokens}
    for role, credential, elevated in (("cli", cli, True), ("mcp", mcp, False)):
        grant = grants[digest(credential)]
        assert grant["id"] == marker[f"{role}_token_id"]
        assert grant["owner"] == marker["owner"]
        assert grant["kind"] == "user"
        assert grant["approve"] is grant["platform"] is elevated
        assert grant["namespaces"] == [
            {"namespace_id": namespace["id"], "transcripts": True}
        ]


async def deploy(python: Path, directory: Path, env: dict[str, str]) -> DeployResponse:
    source = directory / "graph.py"
    source.write_text(
        EXAMPLE.read_text().replace('namespace="example"', 'namespace="default"')
    )
    compiled = await installed_cli(
        python, directory, {}, ["compile", source.name, "--format", "json"]
    )
    assert compiled.code == 0, compiled.stderr
    graph = directory / "graph.json"
    graph.write_bytes(compiled.stdout)
    result = await installed_cli(
        python, directory, env, ["deploy", graph.name, "--json"]
    )
    assert result.code == 0, result.stderr
    return DeployResponse.model_validate_json(result.stdout)


async def wait_for_admission(
    child: asyncio.subprocess.Process, records: list[bytes]
) -> None:
    assert child.stderr is not None
    observed: list[dict[object, object]] = []
    async with asyncio.timeout(SERVE_TIMEOUT):
        await serving_event(
            child.stderr,
            "scheduler.transition",
            outcome="admitted",
            observed=observed,
        )
    records.append(json.dumps(observed).encode())


@pytest.mark.asyncio
async def test_installed_standalone_startup_and_restart(
    serving_installation: Path, tmp_path: Path
) -> None:
    python = serving_installation
    records: list[bytes] = []
    async with running(python, tmp_path, records) as (origin, child):
        cli, mcp = await read_credentials(child)
        async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
            denied = await client.get(SCHEMA)
            allowed = await client.get(
                SCHEMA, headers={"Authorization": f"Bearer {mcp}"}
            )
        env = {"KORA_URL": origin, "KORA_NAMESPACE": "default", "KORA_TOKEN": cli}
        deployed = await deploy(python, tmp_path, env)
        trigger = [
            "trigger",
            "skeleton",
            "--graph-version",
            deployed.graph_version_id,
            "--idempotency-key",
            "installed-default-start",
            "--json",
        ]
        started = await installed_cli(python, tmp_path, env, trigger)
        assert started.code == 0, started.stderr
        run = AcceptedRun.model_validate_json(started.stdout)
        await wait_for_admission(child, records)
        events = ["events", run.run_id, "--json"]
        before = await installed_cli(python, tmp_path, env, events)
    registry, rows = await saved(tmp_path)

    async with running(python, tmp_path, records, restart=True) as (reopened, _):
        env["KORA_URL"] = reopened
        replay = await installed_cli(python, tmp_path, env, trigger)
        after = await installed_cli(python, tmp_path, env, events)
    reopened_registry, reopened_rows = await saved(tmp_path)

    assert denied.status_code == 401
    assert allowed.status_code == 200
    if any(secret.encode() in record for secret in (cli, mcp) for record in records):
        raise AssertionError("personal credential present in diagnostics")
    root = tmp_path / MAIN.parent
    for directory in (root, root / "artifacts", root / "workspaces"):
        assert directory.is_dir()
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / MAIN).stat().st_mode) == 0o600
    assert_grants(registry, cli, mcp)
    assert registry == reopened_registry
    assert started.stdout == replay.stdout
    assert before.code == after.code == replay.code == 0
    timeline = RunEventPage.model_validate_json(before.stdout)
    recovered = RunEventPage.model_validate_json(after.stdout)
    assert timeline.items == recovered.items
    assert timeline.next_cursor is recovered.next_cursor is None
    ids = [entry.id for entry in timeline.items]
    assert ids == sorted(set(ids), reverse=True)
    assert sorted(entry.kind for entry in timeline.items) == [
        "node.queued",
        "node.ready",
        "run.created",
        "run.started",
    ]
    assert all(entry.run_id == run.run_id for entry in timeline.items)
    [original] = rows["run"]
    [attempt] = rows["attempt"]
    assert original["id"] == run.run_id.removeprefix("run_")
    [queued] = [node for node in rows["node_instance"] if node["status"] == "queued"]
    assert queued["run_id"] == original["id"]
    assert queued["id"] == attempt["node_instance_id"]
    assert queued["current_attempt_id"] == attempt["id"]
    assert attempt["status"] == "created"
    assert attempt["worker_id"] is None
    assert not rows["attempt_dispatcher"]
    assert reopened_rows == rows


async def ordinary_claim_state(directory: Path, dispatcher_id: str) -> dict[str, Rows]:
    database = Database(sqlite_settings(directory / MAIN), observe_sqlite_serving=True)
    try:
        async with database.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            rows = await read_claim_state(reader)
            basis = await read_first_claim_basis(reader, dispatcher_id)
            for table in first_claim_catalog_tables:
                assert await reader.scalar(select(func.count()).select_from(table)) == 0
    finally:
        await database.close_sqlite_serving()

    assert revision == PERSONAL_PUBLICATION_REVISION
    [source] = rows["attempt_claim_read_admission"]
    [stored] = rows["attempt_first_claim_basis"]
    assert stored["dispatcher_id"] == dispatcher_id
    revision_number = source["source_revision"]
    assert isinstance(revision_number, int)
    assert basis == FirstClaimBasis(
        source_revision=revision_number,
        configured_stall_us=900_000_000,
        renderer_behavior_sha256=None,
        runtime_selection_id=None,
        runtime_selection_revision=None,
        vcs_selection_id=None,
        vcs_selection_revision=None,
        harness_selection_id=None,
        harness_selection_revision=None,
    )
    return rows


@pytest.mark.asyncio
async def test_standalone_replays_lost_ordinary_agent_claim_after_restart(
    serving_installation: Path, tmp_path: Path
) -> None:
    python = serving_installation
    records: list[bytes] = []
    async with running(python, tmp_path, records) as (origin, child):
        cli, mcp = await read_credentials(child)
        env = {"KORA_URL": origin, "KORA_NAMESPACE": "default", "KORA_TOKEN": cli}
        deployed = await deploy(python, tmp_path, env)
        started = await installed_cli(
            python, tmp_path, env, ["trigger", "skeleton", "--json"]
        )
        assert started.code == 0, started.stderr
        run = AcceptedRun.model_validate_json(started.stdout)
        await wait_for_admission(child, records)
    registry, queued = await saved(tmp_path)
    assert_grants(registry, cli, mcp)
    namespace_id = registry[0][0]["id"]
    assert isinstance(namespace_id, str)
    credential = default_credential()
    database = Database(sqlite_settings(tmp_path / MAIN), observe_sqlite_serving=True)
    try:
        service = await service_identity(database, namespace_id, credential=credential)
    finally:
        await database.close_sqlite_serving()
    identity = registration(service).model_copy(
        update={
            "process": live_identity(NativeIdentityReader(), os.getpid()),
            "execution_domain_id": encode(1),
        }
    )
    request = WorkerClaimRequest(
        runtime=identity.runtime,
        incarnation_id=identity.incarnation_id,
        execution_domain_id=identity.execution_domain_id,
        max=1,
        claim_id="standalone-first-claim",
    )

    async with running(python, tmp_path, records, restart=True) as (origin, first):
        async with KoraClient(origin, credential) as client:
            worker = await client.register_worker(identity)
        async with lose_claim_response(origin) as lost:
            async with KoraClient(lost.origin, credential) as client:
                with pytest.raises(ClientError) as failure:
                    await client.claim_worker(worker.worker_id, request)
            original = lost.original.result()
    claim = original.claim
    assert claim is not None
    committed = await ordinary_claim_state(tmp_path, claim.dispatcher_id)
    async with running(python, tmp_path, records, restart=True) as (reopened, second):
        async with KoraClient(reopened, credential) as client:
            replay = await client.claim_worker(worker.worker_id, request)
    recovered = await ordinary_claim_state(tmp_path, claim.dispatcher_id)

    assert first.pid != second.pid
    assert failure.value.reason is Failure.STREAM
    assert failure.value.outcome is Outcome.UNKNOWN
    assert original == replay
    assert original.model_dump(mode="json") == replay.model_dump(mode="json")
    assert committed == recovered
    [pending] = queued["attempt"]
    [attempt] = recovered["attempt"]
    [receipt] = recovered["attempt_dispatcher"]
    assert pending["status"] == "created"
    assert attempt["status"] == "claimed"
    assert claim.mode == "execute"
    assert claim.execution_context.kind == "agent"
    assert (
        claim.execution_context.graph_version_id
        == deployed.graph_version_id.removeprefix("gv_")
    )
    assert claim.run_id == run.run_id.removeprefix("run_")
    assert claim.attempt_id == pending["id"] == attempt["id"] == receipt["attempt_id"]
    assert claim.dispatcher_id == receipt["id"]
    assert receipt["claim_id"] == request.claim_id
    assert claim.current_grant.process is not None
    assert claim.current_grant.process.model_dump() == identity.process.model_dump()
    assert claim.current_grant.worker_id == worker.worker_id == attempt["worker_id"]
    assert claim.current_grant.incarnation_id == identity.incarnation_id
    assert claim.current_grant.execution_domain_id == identity.execution_domain_id
    assert claim.lease_epoch == receipt["lease_epoch"] == attempt["lease_epoch"] == 1
    assert claim.grant_history.count == 1
    [claimed] = [row for row in recovered["event"] if row["kind"] == "attempt.claimed"]
    assert claimed["run_id"] == claim.run_id
    assert claimed["attempt_id"] == claim.attempt_id
    if any(
        secret.encode() in record
        for secret in (cli, mcp, credential)
        for record in records
    ):
        raise AssertionError("credential present in diagnostics")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["occupied", "old", "KMT1", "KJT1", "alias", "sidecar"]
)
async def test_standalone_refuses_existing_state(
    serving_installation: Path, tmp_path: Path, sqlite_template: Path, case: str
) -> None:
    path = tmp_path / MAIN
    path.parent.mkdir(mode=0o700)
    if case == "occupied":
        database = Database(copy_sqlite_template(sqlite_template, path))
        try:
            await seed_namespace(database, "default")
        finally:
            await database.close()
    elif case == "old":
        database = Database(sqlite_settings(path))
        try:
            await upgrade_to_predecessor(database)
        finally:
            await database.close()
    elif case in {"KMT1", "KJT1"}:
        marker_only_sqlite(path, case.encode())
    else:
        candidate = path
        if case == "sidecar":
            copy_sqlite_template(sqlite_template, path)
            candidate = path.with_name("kora.db-wal")
        candidate.symlink_to(tmp_path / "outside")

    image = path.read_bytes() if case in {"KMT1", "KJT1"} else None
    child = asyncio.create_task(launch(serving_installation, tmp_path))
    result = await collect_cli(child, SERVE_TIMEOUT)

    assert result.code == 78
    assert not result.stdout
    assert b"api.serving_refused" in result.stderr
    assert b"api.serving_bound" not in result.stderr
    assert b"db.migration.started" not in result.stderr
    if case == "occupied":
        (_, tokens, markers), _ = await saved(tmp_path)
        assert not tokens
        assert not markers
    elif case == "old":
        database = Database(sqlite_settings(path))
        try:
            async with database.read_transaction() as reader:
                assert await reader.run_sync(current_revision) == "0032"
        finally:
            await database.close()
    elif case in {"KMT1", "KJT1"}:
        assert path.read_bytes() == image
    else:
        assert not (tmp_path / "outside").exists()


def broken_pipe() -> int:
    reader, writer = os.pipe()
    os.close(reader)
    return writer


@pytest.mark.asyncio
@pytest.mark.parametrize("locked", [True, False], ids=["locked", "not-group-leader"])
async def test_standalone_checks_ownership_before_issuing_credentials(
    serving_installation: Path, tmp_path: Path, locked: bool
) -> None:
    root = tmp_path / MAIN.parent
    root.mkdir(mode=0o700)
    with closing(open_local_directory(root)) as owner:
        if locked:
            fcntl.flock(owner.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

        child = asyncio.create_task(
            launch(serving_installation, tmp_path, new_session=locked)
        )
        result = await collect_cli(child, SERVE_TIMEOUT)
        entries = list(root.iterdir())
    async with running(serving_installation, tmp_path, []) as (_, started):
        cli, mcp = await read_credentials(started)
        with closing(open_local_directory(root)) as competitor:
            with pytest.raises(BlockingIOError):
                fcntl.flock(competitor.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    registry, _ = await saved(tmp_path)

    assert result.code == 78
    assert not result.stdout
    assert b"api.serving_bound" not in result.stderr
    assert b"db.bootstrap.completed" not in result.stderr
    assert not entries
    assert_grants(registry, cli, mcp)


@pytest.mark.asyncio
async def test_standalone_broken_stdout_does_not_reissue(
    serving_installation: Path, tmp_path: Path
) -> None:
    writer = broken_pipe()
    try:
        child = asyncio.create_task(
            launch(serving_installation, tmp_path, stdout=writer)
        )
        result = await collect_cli(child, SERVE_TIMEOUT)
    finally:
        os.close(writer)
    registry, _ = await saved(tmp_path)

    async with running(serving_installation, tmp_path, [], restart=True) as (origin, _):
        async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
            denied = await client.get(SCHEMA)
    reopened, _ = await saved(tmp_path)

    assert result.code == 1
    assert b"api.serving_bound" not in result.stderr
    assert b"process.failed" not in result.stderr
    assert b"Traceback" not in result.stderr
    assert denied.status_code == 401
    assert len(registry[1]) == 2
    assert len(registry[2]) == 1
    assert registry == reopened


@pytest.mark.asyncio
async def test_standalone_broken_diagnostics_preserves_service(
    serving_installation: Path, tmp_path: Path
) -> None:
    port = available_port()
    writer = broken_pipe()
    try:
        child = await launch(serving_installation, tmp_path, port, stderr=writer)
    finally:
        os.close(writer)

    try:
        await read_credentials(child)
        async with (
            asyncio.timeout(SERVE_TIMEOUT),
            httpx.AsyncClient(
                base_url=f"http://{LOOPBACK}:{port}", trust_env=False
            ) as client,
        ):
            while child.returncode is None:
                try:
                    schema = await client.get(SCHEMA)
                except httpx.ConnectError:
                    continue
                break
            else:
                raise AssertionError("the installed process exited before serving")
    finally:
        output, _ = await terminate_installed_api(child)

    assert schema.status_code == 401
    assert child.returncode == 0
    assert not output
    await assert_port_closed(port)
