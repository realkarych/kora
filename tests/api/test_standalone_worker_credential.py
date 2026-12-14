import asyncio
import fcntl
import os
import re
import signal
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import NamedTuple

import pytest
from sqlalchemy import select

from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.bootstrap import BootstrapResult
from kora.db.connection import Database, DatabaseSettings, Lifecycle
from kora.db.standalone_worker import WorkerCredentialRefused
from kora.db.tables import worker, worker_incarnation
from kora.observability.catalog import RESERVED_KEYS
from kora.observability.redaction import MASK
from kora.protocols.time import SystemClock
from kora.runner.filesystem import open_local_directory
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone._worker_credential import WorkerCredential, worker_installation
from tests.api.standalone_worker_credential_child import ORIGIN, application
from tests.api.support import api_capture
from tests.api.test_packaging import SERVE_TIMEOUT, diagnostics, serving_installation
from tests.api.test_standalone_startup import Registry, broken_pipe, prepare_nonserving
from tests.db.test_bootstrap import snapshot
from tests.support.databases import sqlite_settings
from tests.support.event_loop import turn

__all__ = ["api_capture", "serving_installation"]
CHILD = Path(__file__).with_name("standalone_worker_credential_child.py")
EVENT = "standalone.worker_credential"


class State(NamedTuple):
    registry: Registry
    workers: list[tuple[object, ...]]
    incarnations: list[tuple[object, ...]]

    @property
    def service(self) -> dict[str, object]:
        [row] = [row for row in self.registry[1] if row["kind"] == "service"]
        return row

    @property
    def personal(self) -> Registry:
        namespaces, tokens, markers = self.registry
        return namespaces, [row for row in tokens if row["kind"] == "user"], markers


async def fresh(directory: Path) -> tuple[DatabaseSettings, BootstrapResult]:
    settings, existing = prepare_directory(directory)
    return settings, await prepare_database(settings, existing, SystemClock())


async def inspect_installation(settings: DatabaseSettings) -> State:
    database = Database(settings, observe_sqlite_serving=True)
    try:
        registry = await snapshot(database)
        async with database.read_transaction() as reader:
            registered = await reader.execute(select(worker.c.id, worker.c.token_id))
            retained = await reader.execute(
                select(
                    worker_incarnation.c.worker_id, worker_incarnation.c.incarnation_id
                )
            )
        return State(
            registry,
            [tuple(row) for row in registered],
            [tuple(row) for row in retained],
        )
    finally:
        await database.close_sqlite_serving()


@asynccontextmanager
async def child(
    python: Path, directory: Path, *, stderr: int = asyncio.subprocess.PIPE
) -> AsyncGenerator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(
        python,
        "-I",
        CHILD,
        cwd=directory,
        env={"PATH": os.defpath},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=stderr,
    )
    try:
        async with asyncio.timeout(SERVE_TIMEOUT):
            yield process
    finally:
        if process.returncode is None:
            process.kill()
            async with asyncio.timeout(SERVE_TIMEOUT):
                await process.communicate()


async def wait_for_issuance(process: asyncio.subprocess.Process) -> None:
    assert process.stdout is not None
    if await process.stdout.readline() != b"acquired\n":
        raise AssertionError("worker credential handoff failed")


async def collect(
    process: asyncio.subprocess.Process, command: bytes | None = None
) -> bytes:
    output, error = await process.communicate(command)
    if output:
        raise AssertionError("unexpected command output")
    if error and re.search(rb"[0-9a-f]{64}", error):
        raise AssertionError("unexpected credential material on stderr")
    return error or b""


async def finish(process: asyncio.subprocess.Process) -> bytes:
    error = await collect(process, b"register\n")
    assert process.returncode == 0
    return error


def outcomes(error: bytes) -> list[object]:
    records = [row for row in diagnostics(error) if row["event"] == EVENT]
    assert all(row.keys() == RESERVED_KEYS | {"outcome"} for row in records)
    assert all(row["level"] == "INFO" for row in records)
    return [row["outcome"] for row in records]


@pytest.mark.asyncio
async def test_standalone_worker_reauthenticates_after_restart(
    serving_installation: Path, tmp_path: Path, api_capture: Capture
) -> None:
    settings, personal = await fresh(tmp_path)
    original = await inspect_installation(settings)

    async with child(serving_installation, tmp_path) as first:
        await wait_for_issuance(first)
        active = await inspect_installation(settings)
        first_logs = await finish(first)
    retired = await inspect_installation(settings)
    async with child(serving_installation, tmp_path) as second:
        await wait_for_issuance(second)
        rotated = await inspect_installation(settings)
        second_logs = await finish(second)
    final = await inspect_installation(settings)
    database = Database(settings)
    try:
        app = application(database, api_capture.diagnostics, SystemClock())
        for token in (personal.cli_credential, personal.mcp_credential):
            assert token is not None
            async with KoraClient(ORIGIN, token, asgi_app=app) as client:
                schema = await client.openapi()
            assert "openapi" in schema
            assert token.encode() not in first_logs + second_logs
    finally:
        await database.close()

    assert outcomes(first_logs) == ["issued", "retired"]
    assert outcomes(second_logs) == ["rotated", "retired"]
    observations = (active, retired, rotated, final)
    assert all(item.personal == original.registry for item in observations)
    assert all(len(item.registry[1]) == 3 for item in observations)
    assert all(item.service["id"] == active.service["id"] for item in observations)
    assert len({item.service["digest"] for item in observations}) == 4
    assert all(
        str(item.service["digest"]).encode() not in first_logs + second_logs
        for item in observations
    )
    assert (
        retired.workers
        == final.workers
        == [(active.service["owner"], active.service["id"])]
    )
    assert len(retired.incarnations) == 1
    assert len(set(final.incarnations)) == 2
    assert retired.incarnations[0] in final.incarnations


@pytest.mark.asyncio
async def test_worker_installation_holds_directory_through_cancelled_cleanup(
    tmp_path: Path, api_capture: Capture
) -> None:
    settings, _ = await fresh(tmp_path)
    clock = SystemClock()
    diagnostics_owner = api_capture.diagnostics
    ready: asyncio.Future[tuple[Database, WorkerCredential]] = (
        asyncio.get_running_loop().create_future()
    )

    async def own() -> None:
        async with worker_installation(settings, clock, diagnostics_owner) as state:
            ready.set_result(state)
            await asyncio.Event().wait()

    def require_lock() -> None:
        with closing(open_local_directory(settings.sqlite_path.parent)) as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    async with asyncio.timeout(SERVE_TIMEOUT), asyncio.TaskGroup() as group:
        owner = group.create_task(own())
        database, credential = await ready
        registry = diagnostics_owner.registry
        masked_on_entry = registry.mask(credential.token) == MASK
        async with database.read_transaction():
            async with database.transaction():
                owner.cancel()
                while database.units_in_flight() < 3:
                    await turn()
                waiting = asyncio.all_tasks()
                for _ in range(8):
                    owner.cancel()
                    await turn()
                no_added_waiters = asyncio.all_tasks() <= waiting
                masked_at_retirement = registry.mask(credential.token) == MASK
                require_lock()
                with pytest.raises(WorkerCredentialRefused):
                    async with worker_installation(settings, clock, diagnostics_owner):
                        pytest.fail("overlapping owner during credential retirement")
            while database.lifecycle is Lifecycle.OPEN:
                await turn()
            owner.cancel()
            await turn()
            require_lock()
            closing_database = database.lifecycle is Lifecycle.CLOSING

    released = registry.mask(credential.token) == credential.token
    async with worker_installation(settings, clock, diagnostics_owner) as (
        _,
        next_credential,
    ):
        same_identity = credential.principal == next_credential.principal

    assert masked_on_entry
    assert masked_at_retirement
    assert no_added_waiters
    assert closing_database
    assert owner.cancelled()
    assert database.lifecycle is Lifecycle.CLOSED
    assert database.units_in_flight() == 0
    assert released
    assert same_identity


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["catalog", "managed"])
async def test_worker_credential_refuses_nonserving_schema(
    tmp_path: Path, api_capture: Capture, case: str
) -> None:
    settings, existing = prepare_directory(tmp_path)
    assert not existing
    main = settings.sqlite_path
    await prepare_nonserving(main, case)
    image = main.read_bytes()
    with pytest.raises(WorkerCredentialRefused):
        async with worker_installation(
            settings, SystemClock(), api_capture.diagnostics
        ):
            pytest.fail("the unadmitted installation acquired service authority")
    assert main.read_bytes() == image
    assert list(main.parent.iterdir()) == [main]
    with closing(open_local_directory(main.parent)) as root:
        fcntl.flock(root.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.asyncio
async def test_worker_credential_refuses_directory_alias(
    tmp_path: Path, api_capture: Capture
) -> None:
    original = tmp_path / "original"
    original.mkdir(mode=0o700)
    settings, _ = await fresh(original)
    before = await inspect_installation(settings)
    alias = tmp_path / ".kora-data"
    alias.symlink_to(settings.sqlite_path.parent)
    linked = sqlite_settings(alias / "kora.db")

    with pytest.raises(WorkerCredentialRefused):
        async with worker_installation(linked, SystemClock(), api_capture.diagnostics):
            pytest.fail("the alias acquired service authority")
    after = await inspect_installation(settings)

    assert before == after


@pytest.mark.asyncio
async def test_worker_credential_excludes_second_owner(
    serving_installation: Path, tmp_path: Path
) -> None:
    settings, _ = await fresh(tmp_path)

    async with child(serving_installation, tmp_path) as first:
        await wait_for_issuance(first)
        before = await inspect_installation(settings)
        async with child(serving_installation, tmp_path) as second:
            error = await collect(second)
        after = await inspect_installation(settings)
        await finish(first)

    assert second.returncode == 78
    assert outcomes(error) == ["refused"]
    assert before == after


@pytest.mark.asyncio
async def test_worker_credential_recovers_after_crash(
    serving_installation: Path, tmp_path: Path
) -> None:
    settings, _ = await fresh(tmp_path)

    async with child(serving_installation, tmp_path) as first:
        await wait_for_issuance(first)
        active = await inspect_installation(settings)
        first.kill()
        await collect(first)
    crashed = await inspect_installation(settings)
    pipe = broken_pipe()
    try:
        async with child(serving_installation, tmp_path, stderr=pipe) as second:
            await wait_for_issuance(second)
            rotated = await inspect_installation(settings)
            await finish(second)
    finally:
        os.close(pipe)
    final = await inspect_installation(settings)

    assert first.returncode == -signal.SIGKILL
    assert crashed == active
    assert not crashed.workers
    assert crashed.service["id"] == rotated.service["id"]
    assert crashed.service["owner"] == rotated.service["owner"]
    assert crashed.service["digest"] != rotated.service["digest"]
    assert final.service["digest"] != rotated.service["digest"]
    assert final.workers == [(active.service["owner"], active.service["id"])]


@pytest.mark.asyncio
async def test_installed_worker_credential_restart(
    serving_installation: Path, tmp_path: Path
) -> None:
    settings, _ = await fresh(tmp_path)

    async with child(serving_installation, tmp_path) as failed:
        await wait_for_issuance(failed)
        active = await inspect_installation(settings)
        error = await collect(failed, b"abort\n")
    retired = await inspect_installation(settings)
    async with child(serving_installation, tmp_path) as second:
        await wait_for_issuance(second)
        await finish(second)
    final = await inspect_installation(settings)

    assert failed.returncode == 70
    assert outcomes(error) == ["issued", "retired"]
    assert not retired.workers
    assert retired.service["digest"] != active.service["digest"]
    assert final.workers == [(active.service["owner"], active.service["id"])]
