import asyncio
import json
import os
import re
import socket
import struct
import subprocess
import sys
from collections.abc import AsyncGenerator, Generator
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Literal, Protocol, runtime_checkable
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from kora.client import ClientError, KoraClient
from kora.client.errors import Failure, Outcome
from kora.db.connection import DatabaseSettings
from kora.ir.json import JsonObject, parse_json_object
from kora.models.workers import WorkerRegistration
from kora.protocols.history import GrantHistoryPage
from kora.runner.channels import BoundedChannel
from kora.runner.filesystem import DirectoryAnchor
from kora.runner.identity import NativeIdentityReader
from kora.runner.native_io import NativeExecutor
from kora.runner.peers import live_identity
from kora.standalone.private_worker_unix import (
    BOOTSTRAP_BYTES,
    BOOTSTRAP_DEADLINE,
    CLOCK,
    CLOSE_NS,
    SOCKET_NAME,
    STARTUP_NS,
    ApiSite,
    FixtureRole,
    OriginalWorker,
    WorkerBootstrap,
    exact_process,
    gated_worker,
    socket_identity,
    verified_destination,
)
from tests.client.private_worker_unix_child import (
    COMMAND,
    DIAGNOSTICS,
    RESULT,
    STOP,
    Scenario,
    open_fifo,
    receive_line,
    send_line,
)

API_ENTRY = Path(__file__).with_name("private_worker_unix_api.py").resolve()
WORKER_ENTRY = Path(__file__).with_name("private_worker_unix_child.py").resolve()
BEARER = "private-worker-fixture-token"
WORKER_ID = "private-worker"
INCARNATION = "private-incarnation"
DOMAIN = "private-domain"
BOUND = 15
SHORT_STARTUP_NS = 10_000_000_000


@runtime_checkable
class OpenDescriptor(Protocol):
    def fileno(self) -> int: ...


@pytest.fixture
def native_home() -> Generator[Path]:
    with TemporaryDirectory(prefix="kw-", dir="/tmp") as root:
        yield Path(root).resolve()


@dataclass
class ApiChild:
    process: subprocess.Popen[bytes]
    site: ApiSite
    ready: JsonObject
    errors: Path

    async def record(self) -> JsonObject:
        stream = self.process.stdout
        assert stream is not None
        return await read_record(stream.fileno())

    async def stop(self) -> JsonObject:
        assert self.process.stdin is not None
        await send_line(self.process.stdin.fileno(), b"stop")
        return await self.record()

    async def wait(self) -> int:
        return await asyncio.to_thread(self.process.wait, BOUND)


async def read_record(descriptor: int) -> JsonObject:
    async with asyncio.timeout(BOUND):
        return parse_record(await receive_line(descriptor))


def parse_record(line: str | bytes) -> JsonObject:
    record: object = json.loads(line)
    return parse_json_object(record)


@asynccontextmanager
async def api_child(
    root: Path,
    role: Literal["history", "wrong"],
    settings: DatabaseSettings | None = None,
) -> AsyncGenerator[ApiChild]:
    root.mkdir(mode=0o700)
    errors = root / "api.debug"
    assert (settings is not None) == (role == "history")
    arguments = [sys.executable, "-I", str(API_ENTRY), role, str(root)]
    with ExitStack() as startup:
        sender, inherited = (
            socket.socketpair() if settings is not None else (None, None)
        )
        descriptors: tuple[int, ...] = ()
        if inherited is not None and sender is not None:
            startup.enter_context(sender)
            startup.enter_context(inherited)
            descriptors = (inherited.fileno(),)
            arguments.append(str(inherited.fileno()))
        with errors.open("wb") as diagnostics:
            process = subprocess.Popen(
                arguments,
                pass_fds=descriptors,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=diagnostics,
            )
        try:
            if sender is not None and inherited is not None and settings is not None:
                inherited.close()
                await send_settings(sender, settings)
            assert process.stdout is not None
            assert process.stdin is not None
            os.set_blocking(process.stdout.fileno(), False)
            os.set_blocking(process.stdin.fileno(), False)
            ready = await read_record(process.stdout.fileno())
            site = ApiSite.model_validate(ready["site"])
            assert site.api.pid == process.pid
            assert exact_process(
                live_identity(NativeIdentityReader(), process.pid), site.api
            )
            yield ApiChild(process, site, ready, errors)
        finally:
            if process.returncode is None:
                process.kill()
                await asyncio.to_thread(process.wait, BOUND)
            if process.stdin is not None:
                process.stdin.close()
            if process.stdout is not None:
                process.stdout.close()


async def send_settings(sender: socket.socket, settings: DatabaseSettings) -> None:
    with sender:
        value = settings.url.render_as_string(hide_password=False).encode("utf-8")
        assert 0 < len(value) <= BOOTSTRAP_BYTES
        channel = BoundedChannel(sender, CLOCK)
        await channel.write_frame(value, CLOCK.monotonic_ns() + CLOSE_NS)
        sender.shutdown(socket.SHUT_WR)


def bootstrap(worker: OriginalWorker, site: ApiSite) -> WorkerBootstrap:
    return WorkerBootstrap(
        format="worker-registration/1",
        site=site,
        worker=WorkerRegistration(
            name=WORKER_ID,
            incarnation_id=INCARNATION,
            runtime="local",
            execution_domain_id=DOMAIN,
            version=worker.role.version,
            capacity=1,
            process=worker.process,
        ),
        bearer=BEARER,
    )


@dataclass
class WorkerWitness:
    worker: OriginalWorker
    root: Path
    command: BinaryIO
    result: int
    placeholder: BinaryIO
    command_ready: bool = False
    request_started: bool = False

    def close_command(self) -> None:
        try:
            if (
                self.command_ready
                and not self.request_started
                and not self.command.closed
            ):
                record = STOP + b"\n"
                if os.write(self.command.fileno(), record) != len(record):
                    raise OSError("test stop frame refused")
        except BrokenPipeError:
            return
        finally:
            self.command.close()

    async def closed_bootstrap(self, record: WorkerBootstrap) -> None:
        endpoint: object = self.worker.writer.get_extra_info("socket")
        assert isinstance(endpoint, OpenDescriptor)
        assert endpoint.fileno() >= 0
        await self.worker.bootstrap(record)
        self.command_ready = True
        assert self.worker.writer.is_closing()
        assert self.worker.reader.at_eof()
        assert endpoint.fileno() == -1
        assert exact_process(
            live_identity(NativeIdentityReader(), self.worker.process.pid),
            self.worker.process,
        )
        assert exact_process(
            live_identity(NativeIdentityReader(), record.site.api.pid), record.site.api
        )
        self.placeholder.close()

    async def exchange(self, record: WorkerBootstrap, request: Scenario) -> JsonObject:
        await self.closed_bootstrap(record)
        self.request_started = True
        await send_line(
            self.command.fileno(), request.model_dump_json().encode("utf-8")
        )
        response = await read_record(self.result)
        assert await self.worker.reap() == 0
        return response


@asynccontextmanager
async def worker_child(
    root: Path, *, startup_ns: int = STARTUP_NS
) -> AsyncGenerator[WorkerWitness]:
    root.mkdir(mode=0o700)
    for leaf in (COMMAND, RESULT):
        os.mkfifo(root / leaf, mode=0o600)
    with closing(DirectoryAnchor.open_path(root)) as anchor, ExitStack() as owned:
        placeholder = owned.enter_context(
            os.fdopen(open_fifo(anchor, COMMAND, os.O_RDONLY), "rb")
        )
        command = owned.enter_context(
            os.fdopen(open_fifo(anchor, COMMAND, os.O_WRONLY), "wb", buffering=0)
        )
        result = open_fifo(anchor, RESULT, os.O_RDONLY)
        owned.callback(os.close, result)
        async with gated_worker(
            anchor,
            FixtureRole(Path(sys.executable), WORKER_ENTRY),
            cutoff_ns=CLOCK.monotonic_ns() + startup_ns,
        ) as worker:
            witness = WorkerWitness(worker, root, command, result, placeholder)
            try:
                yield witness
            finally:
                witness.close_command()


def scenario(api: ApiChild, mode: str) -> Scenario:
    return Scenario.model_validate(
        {"mode": mode, "attempt": api.ready["attempt_id"], "query": api.ready["query"]}
    )


def assert_safe_diagnostics(
    root: Path, api: ApiChild, request: Scenario, worker: OriginalWorker
) -> None:
    api_log = api.errors.read_text()
    worker_log = (root / DIAGNOSTICS).read_text()
    values = (
        api.site.path,
        urlencode(request.query.model_dump(mode="json", exclude_none=True)),
        request.query.snapshot_digest,
        BEARER,
    )
    for log, expected in (
        (api_log, "engine.worker_history.read"),
        (worker_log, "client.request.completed"),
    ):
        for value in values:
            assert value not in log
        records = tuple(parse_record(line) for line in log.splitlines())
        assert any(
            record["event"] == expected and record["level"] == "DEBUG"
            for record in records
        )
        for record in records:
            assert not record.keys() & {"pid", "process", "process_id", "ppid", "pgid"}
            message = record["message"]
            assert isinstance(message, str)
            for pid in (api.site.api.pid, worker.process.pid):
                assert re.search(rf"(?<![0-9]){pid}(?![0-9])", message) is None


@pytest.mark.asyncio
async def test_original_worker_reads_current_grant_over_verified_unix(
    native_home: Path, database_settings: DatabaseSettings
) -> None:
    async with (
        api_child(native_home / "api", "history", database_settings) as api,
        worker_child(native_home / "worker") as owned,
    ):
        request = scenario(api, "read")
        record = bootstrap(owned.worker, api.site)

        reply = await owned.exchange(record, request)
        final = await api.stop()
        status = await api.wait()

    assert status == 0
    assert final["unchanged"] is True
    assert final["descriptor_closed"] is True
    assert isinstance(reply["page"], str)
    page = GrantHistoryPage.model_validate_json(reply["page"])
    assert page.complete
    assert len(page.grants) == 1
    assert page.start == request.query.start()
    assert page.end == request.query.tip()
    assert page.grants[0].dispatcher_id == request.query.dispatcher_id
    assert page.snapshot.digest == request.query.snapshot_digest
    assert reply["physical_close"] is True
    assert reply["connections"] == 1
    assert_safe_diagnostics(owned.root, api, request, owned.worker)


@pytest.mark.asyncio
async def test_original_worker_rejects_substituted_api_before_bearer(
    native_home: Path, database_settings: DatabaseSettings
) -> None:
    async with (
        api_child(native_home / "api", "history", database_settings) as original,
        api_child(native_home / "wrong", "wrong") as wrong,
        worker_child(native_home / "worker") as owned,
    ):
        substitute = wrong.site.model_copy(update={"api": original.site.api})
        record = bootstrap(owned.worker, substitute)

        reply = await owned.exchange(record, scenario(original, "read"))
        received = await wrong.record()
        wrong_status = await wrong.wait()
        final = await original.stop()
        original_status = await original.wait()

    assert wrong_status == original_status == 0
    assert final["unchanged"] is True
    assert received["received"] == 0
    assert received["descriptor_closed"] is True
    assert reply == {
        "code": "CLT001",
        "outcome": "not_sent",
        "physical_close": True,
        "connections": 1,
    }


@pytest.mark.asyncio
async def test_original_worker_joins_cancelled_private_peer_observation(
    native_home: Path,
    database_settings: DatabaseSettings,
) -> None:
    async with (
        api_child(native_home / "api", "history", database_settings) as api,
        api_child(native_home / "raw", "wrong") as raw,
        worker_child(native_home / "worker") as owned,
    ):
        reply = await owned.exchange(
            bootstrap(owned.worker, raw.site), scenario(api, "cancel")
        )
        received = await raw.record()
        assert await raw.wait() == 0
        final = await api.stop()
        assert await api.wait() == 0

    assert received["received"] == 0
    assert received["descriptor_closed"] is True
    assert final["unchanged"] is True
    assert reply["physical_close"] is True
    assert reply["one_exchange"] is True
    assert reply["cancelled"] is True
    assert reply["connections"] == 1
    assert reply["cancel_deliveries_while_parked"] == 0


@pytest.mark.asyncio
async def test_private_worker_unix_refuses_competition_and_reattests_after_close(
    native_home: Path,
    database_settings: DatabaseSettings,
) -> None:
    async with (
        api_child(native_home / "api", "history", database_settings) as api,
        worker_child(native_home / "worker") as owned,
    ):
        record = bootstrap(owned.worker, api.site)

        reply = await owned.exchange(record, scenario(api, "competition"))
        final = await api.stop()
        status = await api.wait()

    assert status == 0
    assert final["unchanged"] is True
    assert reply["physical_close"] is True
    assert reply["one_exchange"] is True
    assert reply["reattested"] is True
    assert reply["connections"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["malformed", "duplicate", "extra", "oversize", "partial", "missing_eof"]
)
async def test_original_worker_bootstrap_requires_exact_frame_and_eof(
    mode: str, native_home: Path
) -> None:
    with bound_peer(native_home) as (receiver, site):
        startup_ns = SHORT_STARTUP_NS if mode == "missing_eof" else STARTUP_NS
        async with worker_child(native_home / "worker", startup_ns=startup_ns) as owned:
            original = owned.worker
            body = bootstrap(original, site).model_dump_json().encode()
            duplicate = b'{"bearer":"other",' + body[1:]
            frame = {
                "malformed": struct.pack("!I", 1) + b"{",
                "duplicate": struct.pack("!I", len(duplicate)) + duplicate,
                "extra": struct.pack("!I", len(body)) + body + b"X",
                "missing_eof": struct.pack("!I", len(body)) + body,
                "partial": struct.pack("!I", len(body)) + body[:-1],
                "oversize": struct.pack("!I", BOOTSTRAP_BYTES + 1),
            }[mode]

            original.writer.write(frame)
            await original.writer.drain()
            if mode != "missing_eof":
                original.writer.write_eof()
            async with asyncio.timeout_at((original.cutoff_ns + CLOSE_NS) / 1e9):
                receipt = await original.reader.read(1)
                original.writer.close()
                await original.writer.wait_closed()
                status = await original.reap()

        assert receipt == b""
        assert status == 3
        assert (
            "client.private_bootstrap_refused" in (owned.root / DIAGNOSTICS).read_text()
        )
        with pytest.raises(BlockingIOError):
            receiver.accept()


@contextmanager
def bound_peer(root: Path) -> Generator[tuple[socket.socket, ApiSite]]:
    with (
        closing(DirectoryAnchor.open_path(root)) as anchor,
        socket.socket(socket.AF_UNIX) as receiver,
    ):
        path = root / SOCKET_NAME
        receiver.bind(str(path))
        path.chmod(0o600)
        receiver.listen(1)
        receiver.setblocking(False)
        site = ApiSite(
            generation=uuid4().hex,
            api=live_identity(NativeIdentityReader(), os.getpid()),
            path=str(path),
            directory=anchor.identity,
            socket=socket_identity(anchor),
        )
        yield receiver, site


@pytest.mark.asyncio
async def test_original_worker_drains_after_unreleased_control_closes(
    native_home: Path,
) -> None:
    with bound_peer(native_home) as (listener, site):
        async with worker_child(native_home / "worker") as owned:
            await owned.closed_bootstrap(bootstrap(owned.worker, site))
            owned.close_command()
            assert owned.command.closed
            assert await owned.worker.reap() == 0
            assert owned.worker.owner.closed
        with pytest.raises(BlockingIOError):
            listener.accept()


@pytest.mark.asyncio
async def test_private_worker_unix_uncertain_submission_fences_before_connect(
    native_home: Path,
) -> None:
    with bound_peer(native_home) as (listener, site):
        native = NativeExecutor(1, 1)
        native.executor.shutdown(wait=False)
        async with (
            verified_destination(site, native) as destination,
            KoraClient("http://127.0.0.1", BEARER, _unix=destination) as client,
        ):
            with pytest.raises(ClientError) as first:
                await client.openapi()
            assert first.value.reason is Failure.CONNECTION
            assert first.value.outcome is Outcome.NOT_SENT
            assert native.joined
            connection, _ = listener.accept()
            with connection:
                connection.setblocking(False)
                async with asyncio.timeout(BOUND):
                    assert (
                        await asyncio.get_running_loop().sock_recv(connection, 1) == b""
                    )
            with pytest.raises(ClientError) as second:
                await client.openapi()
            assert second.value.reason is Failure.CONNECTION
            assert second.value.outcome is Outcome.NOT_SENT
            with pytest.raises(BlockingIOError):
                listener.accept()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "symlink", "wrong_mode", "oversized"])
async def test_private_worker_unix_refuses_unopened_site(
    case: str, native_home: Path
) -> None:
    root = native_home / "api"
    root.mkdir(mode=0o700)
    with bound_peer(root) as (receiver, site):
        selected = native_home / "alternate"
        if case == "symlink":
            selected.symlink_to(root, target_is_directory=True)
        elif case == "wrong_mode":
            selected.mkdir(mode=0o700)
            selected.chmod(0o755)
        elif case == "oversized":
            selected = native_home / ("a" * 100)
        invalid = site.model_copy(update={"path": str(selected / SOCKET_NAME)})
        baseline = set(os.listdir("/dev/fd"))
        native = NativeExecutor(1, 1)
        with pytest.raises(ClientError) as refusal:
            async with verified_destination(invalid, native):
                raise AssertionError("unavailable site opened")
        assert refusal.value.reason is Failure.CONNECTION
        assert refusal.value.outcome is Outcome.NOT_SENT
        assert native.joined
        assert set(os.listdir("/dev/fd")) == baseline
        with pytest.raises(BlockingIOError):
            receiver.accept()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "malformed", "expired"])
async def test_original_worker_refuses_invalid_startup_cutoff(
    case: str, native_home: Path
) -> None:
    values = {
        "missing": {},
        "malformed": {BOOTSTRAP_DEADLINE: "1e3"},
        "expired": {BOOTSTRAP_DEADLINE: str(CLOCK.monotonic_ns() - 1)},
    }
    parent, child = socket.socketpair()
    with parent, child:
        process = subprocess.Popen(
            [sys.executable, "-I", str(WORKER_ENTRY)],
            cwd=native_home,
            env=values[case],
            stdin=child.fileno(),
            stdout=child.fileno(),
            stderr=subprocess.DEVNULL,
        )
        child.close()
        parent.setblocking(False)
        try:
            async with asyncio.timeout(BOUND):
                assert await asyncio.get_running_loop().sock_recv(parent, 1) == b""
            assert await asyncio.to_thread(process.wait, BOUND) == 3
            log = (native_home / DIAGNOSTICS).read_text()
            assert "client.private_bootstrap_refused" in log
            assert "Traceback" not in log
        finally:
            if process.returncode is None:
                process.kill()
                await asyncio.to_thread(process.wait, BOUND)


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", [b"", b"\x00\x00\x00\x03abcX"])
async def test_private_api_refuses_unframed_startup_settings(
    frame: bytes, native_home: Path
) -> None:
    parent, child = socket.socketpair()
    with parent, child:
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(API_ENTRY),
                "history",
                str(native_home),
                str(child.fileno()),
            ],
            pass_fds=(child.fileno(),),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        child.close()
        parent.setblocking(False)
        try:
            async with asyncio.timeout(BOUND):
                await asyncio.get_running_loop().sock_sendall(parent, frame)
                parent.shutdown(socket.SHUT_WR)
            stdout, stderr = await asyncio.to_thread(process.communicate, timeout=BOUND)
            assert process.returncode == 65
            assert stdout == b""
            assert stderr == b""
            assert not (native_home / SOCKET_NAME).exists()
        finally:
            if process.returncode is None:
                process.kill()
                await asyncio.to_thread(process.communicate, timeout=BOUND)
