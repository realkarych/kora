import asyncio
import json
import os
import socket
import subprocess
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, closing
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

import httpx
import pytest

from kora.db.connection import Database
from kora.ir.json import JsonObject, parse_json_object
from kora.models.workers import RegisteredWorker
from kora.protocols.identity_records import ProcessIdentity
from kora.runner.filesystem import DirectoryAnchor
from kora.runner.identity import NativeIdentityReader
from kora.runner.peers import live_identity
from kora.runner.processes import ExitAnchor
from kora.standalone.private_worker_unix import ApiSite
from tests.api.private_registration_launcher import ALTERNATE, SERVICE
from tests.api.private_registration_support import (
    API_ENTRY,
    API_PEER_VERIFIED,
    LAUNCHER_ENTRY,
    WORKER_STDERR,
    SocketSite,
    WorkerCall,
    record,
    registration,
    registration_http,
)
from tests.api.test_worker_registration import registry_state
from tests.client.private_worker_unix_child import (
    COMMAND,
    DIAGNOSTICS,
    RESULT,
    open_fifo,
    send_line,
)
from tests.client.test_private_worker_unix import native_home
from tests.support.databases import copy_sqlite_template, sqlite_settings

__all__ = ["native_home"]

PERSONAL = "private-authentication-credential-personal-registration"


class StreamDescriptor(Protocol):
    def fileno(self) -> int: ...


@dataclass
class Child:
    process: subprocess.Popen[bytes]
    input: StreamDescriptor
    output: StreamDescriptor
    identity: ProcessIdentity
    exit: ExitAnchor
    error: Path

    async def read(self) -> JsonObject:
        return await record(self.output.fileno())

    async def write(self, payload: bytes) -> None:
        await send_line(self.input.fileno(), payload)

    async def wait(self) -> int:
        return await asyncio.to_thread(self.process.wait, 10)


@asynccontextmanager
async def child(
    arguments: list[str],
    descriptor: int,
    errors: Path,
    *,
    directory: Path | None = None,
) -> AsyncGenerator[Child]:
    with errors.open("wb") as output:
        process = subprocess.Popen(
            arguments,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=output,
            pass_fds=(descriptor,),
            cwd=directory,
        )
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)
        identity = live_identity(NativeIdentityReader(), process.pid)
        with closing(ExitAnchor(process.pid, direct_child=True)) as anchor:
            assert not anchor.unknown
            yield Child(
                process, process.stdin, process.stdout, identity, anchor, errors
            )
    finally:
        if process.poll() is None:
            process.kill()
            await asyncio.to_thread(process.wait, 10)
        if process.stdin is not None:
            process.stdin.close()
        if process.stdout is not None:
            process.stdout.close()


@dataclass
class Witness:
    api: Child
    launcher: Child
    worker: ProcessIdentity
    site: ApiSite
    port: int
    commands: BinaryIO
    results: int
    service_token_id: str
    worker_finished: bool = False
    worker_killed: bool = False
    launcher_finished: bool = False
    api_finished: bool = False
    requests: int = 0

    async def api_command(self, command: str) -> JsonObject:
        await self.api.write(command.encode("ascii"))
        result = await self.api.read()
        assert result["kind"] == command.partition(" ")[0]
        return result

    async def call(self, call: WorkerCall | None = None) -> None:
        assert self.requests < 2
        stage = "first" if self.requests == 0 else "replay"
        original = WorkerCall(operation="register") if call is None else call
        settled = original.model_copy(update={"stage": stage})
        self.requests += 1
        await send_line(self.commands.fileno(), settled.model_dump_json().encode())

    async def response(self) -> JsonObject:
        return await record(self.results)

    async def finish_api(self) -> JsonObject:
        await self.api.write(b"finish")
        settled = await self.api.read()
        assert settled["kind"] == "settled"
        assert await self.api.wait() == 0
        self.api_finished = True
        return settled

    async def finish_worker(self) -> None:
        await send_line(self.commands.fileno(), b"finish")
        assert await self.response() == {"kind": "worker_finished"}
        self.worker_finished = True

    async def exchange(self, call: WorkerCall | None = None) -> JsonObject:
        await self.call(call)
        result = await self.response()
        await self.api_command("idle")
        return result

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


@asynccontextmanager
async def scenario(
    root: Path, template: Path, *, variant: str = "normal"
) -> AsyncGenerator[Witness]:
    root.mkdir(mode=0o700)
    api_root = root / "api"
    worker_root = root / "worker"
    api_root.mkdir(mode=0o700)
    worker_root.mkdir(mode=0o700)
    database = copy_sqlite_template(template, root / "registration.db")
    for leaf in (COMMAND, RESULT):
        os.mkfifo(worker_root / leaf, mode=0o600)
    with ExitStack() as endpoints:
        directory = endpoints.enter_context(
            closing(DirectoryAnchor.open_path(worker_root))
        )
        placeholder = endpoints.enter_context(
            os.fdopen(open_fifo(directory, COMMAND, os.O_RDONLY), "rb")
        )
        commands = endpoints.enter_context(
            os.fdopen(open_fifo(directory, COMMAND, os.O_WRONLY), "wb", buffering=0)
        )
        results = open_fifo(directory, RESULT, os.O_RDONLY)
        endpoints.callback(os.close, results)
        api_control, launcher_control = socket.socketpair()
        endpoints.enter_context(api_control)
        endpoints.enter_context(launcher_control)
        inherited = launcher_control.fileno()
        async with AsyncExitStack() as children:
            launcher = await children.enter_async_context(
                child(
                    [
                        sys.executable,
                        "-I",
                        str(LAUNCHER_ENTRY),
                        str(inherited),
                        str(worker_root),
                        variant,
                    ],
                    inherited,
                    root / "launcher.debug",
                )
            )
            launcher_control.close()
            api = await children.enter_async_context(
                child(
                    [
                        sys.executable,
                        "-I",
                        str(API_ENTRY),
                        str(api_control.fileno()),
                        str(root),
                        str(database.sqlite_path),
                        variant,
                    ],
                    api_control.fileno(),
                    api_root / "api.debug",
                    directory=api_root,
                )
            )
            api_control.close()
            seeded = await api.read()
            assert seeded["kind"] == "seeded"
            token = seeded["token"]
            assert isinstance(token, str)
            await api.write(
                json.dumps(
                    {
                        "launcher": launcher.identity.model_dump(mode="json"),
                        "descriptor": inherited,
                    }
                ).encode()
            )
            announcement = await launcher.read()
            assert announcement["kind"] == "bound"
            site = ApiSite.model_validate(announcement["site"])
            worker = ProcessIdentity.model_validate(announcement["worker"])
            assert site.api.pid == api.identity.pid
            await fifo_started(results, worker)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as early:
                with pytest.raises(ConnectionRefusedError):
                    early.connect(site.path)
            foreign_inode: int | None = None
            displaced = api_root / "displaced.sock"
            if variant == "directory_mode":
                api_root.chmod(0o755)
            elif variant == "path_replaced":
                Path(site.path).rename(displaced)
                foreign = endpoints.enter_context(
                    socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                )
                foreign.bind(site.path)
                Path(site.path).chmod(0o600)
                foreign_inode = Path(site.path).lstat().st_ino
                assert foreign_inode != site.socket.inode
            await launcher.write(
                json.dumps({"kind": "enroll", "token": token}).encode()
            )
            started = await api.read()
            if variant in (
                "enrollment",
                "generation",
                "directory_mode",
                "path_replaced",
            ):
                assert started == {"kind": "refused"}
                assert await record(results) == {"kind": "bootstrap_refused"}
                assert await launcher.read() == {"kind": "enrollment_refused"}
                assert await api.wait() == 1
                assert await launcher.wait() == 0
                if foreign_inode is None:
                    assert not Path(site.path).exists()
                else:
                    assert Path(site.path).lstat().st_ino == foreign_inode
                    assert displaced.lstat().st_ino == site.socket.inode
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                        with pytest.raises(ConnectionRefusedError):
                            probe.connect(str(displaced))
                assert_no_disclosure(api.error, site, worker)
                assert_no_disclosure(worker_root / DIAGNOSTICS, site, worker)
                assert_no_disclosure(launcher.error, site, worker)
                worker_stderr = (worker_root / WORKER_STDERR).read_text()
                assert worker_stderr in ("", "private registration worker refused\n")
                yield Witness(
                    api,
                    launcher,
                    worker,
                    site,
                    0,
                    commands,
                    results,
                    token,
                    worker_finished=True,
                    launcher_finished=True,
                    api_finished=True,
                )
                return
            assert started["kind"] == "listening"
            port = started["port"]
            assert type(port) is int
            if variant == "short":
                assert await launcher.read() == {"kind": "short_reaped"}
                assert await record(results) == {"kind": "bootstrap_refused"}
                assert await launcher.wait() == 0
            else:
                assert await launcher.read() == {"kind": "bootstrapped"}
            placeholder.close()
            current = Witness(
                api,
                launcher,
                worker,
                site,
                port,
                commands,
                results,
                token,
                worker_finished=variant == "short",
                launcher_finished=variant == "short",
            )
            try:
                yield current
            finally:
                if not current.worker_finished:
                    try:
                        await current.finish_worker()
                    except (BrokenPipeError, EOFError):
                        pass
                if not current.launcher_finished:
                    await launcher.write(b"reap")
                    expected_exit = -9 if current.worker_killed else 0
                    assert await launcher.read() == {
                        "kind": "reaped",
                        "status": expected_exit,
                    }
                    assert await launcher.wait() == 0
                if not current.api_finished:
                    await current.finish_api()
                assert_no_disclosure(api.error, site, worker)
                assert_no_disclosure(worker_root / DIAGNOSTICS, site, worker)
                assert_no_disclosure(launcher.error, site, worker)
                worker_stderr = (worker_root / WORKER_STDERR).read_text()
                assert worker_stderr in ("", "private registration worker refused\n")


async def fifo_started(results: int, identity: ProcessIdentity) -> None:
    assert identity.pid > 1
    assert await record(results) == {"kind": "worker_started"}


def assert_no_disclosure(
    errors: Path, site: ApiSite, identity: ProcessIdentity
) -> None:
    output = errors.read_text()
    body = registration(identity)
    forbidden = (
        SERVICE,
        ALTERNATE,
        PERSONAL,
        site.path,
        body.incarnation_id,
        body.execution_domain_id,
        body.name,
        identity.host_id,
        identity.boot_id,
        f"Started server process [{site.api.pid}]",
        f"Started server process [{identity.pid}]",
    )
    for content in forbidden:
        if content is not None:
            assert content not in output
    assert "Traceback" not in output
    for line in output.splitlines():
        diagnostic = parse_json_object(json.loads(line))
        for key in (
            "pid",
            "process_id",
            "worker_pid",
            "launcher_pid",
            "request_digest",
        ):
            assert key not in diagnostic


def phases(value: JsonObject) -> JsonObject:
    return parse_json_object(value["phases"])


def database_report(value: JsonObject) -> JsonObject:
    return parse_json_object(value["database"])


async def tcp_parity(current: Witness) -> None:
    async with httpx.AsyncClient(trust_env=False) as tcp:
        assert (await tcp.get(current.url("/healthz"))).status_code == 200
        assert (
            await tcp.get(
                current.url("/api/v1/openapi.json"),
                headers={"Authorization": f"Bearer {PERSONAL}"},
            )
        ).status_code == 200
    before = await current.api_command("stats")
    header, payload = registration_http(
        registration(current.worker), SERVICE, close=True
    )
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as peer:
        peer.setblocking(False)
        await loop.sock_connect(peer, ("127.0.0.1", current.port))
        await loop.sock_sendall(peer, header + payload)
        response = bytearray()
        async with asyncio.timeout(5):
            while chunk := await loop.sock_recv(peer, 4096):
                response.extend(chunk)
        assert response.startswith(b"HTTP/1.1 403 ")
    assert await current.api_command("stats") == before


def receipt(value: JsonObject) -> RegisteredWorker:
    encoded = value["receipt"]
    assert isinstance(encoded, str)
    return RegisteredWorker.model_validate_json(encoded)


def assert_registration_audit(
    rows: JsonObject, current: Witness, registered: RegisteredWorker
) -> None:
    events = rows["event"]
    assert isinstance(events, list)
    (row,) = events
    audit = parse_json_object(row)
    assert audit["kind"] == "worker.registered"
    assert audit["namespace_id"] is None
    assert audit["at"] == registered.registered_at.isoformat()
    assert audit["actor"] == {
        "kind": "service",
        "owner": registered.worker_id,
        "token_id": current.service_token_id,
    }
    request = registration(current.worker)
    assert audit["payload"] == {"runtime": request.runtime, "version": request.version}


def assert_registration_diagnostic(current: Witness, *, replayed: bool) -> None:
    records = [
        parse_json_object(json.loads(line))
        for line in current.api.error.read_text().splitlines()
    ]
    (outcome,) = [
        record for record in records if record["event"] == "engine.worker.registered"
    ]
    assert outcome["replayed"] is replayed
    request_id = outcome["request_id"]
    assert isinstance(request_id, str)
    assert request_id
    (completion,) = [
        record
        for record in records
        if record["event"] == "api.request.completed"
        and record["request_id"] == request_id
    ]
    assert completion["route"] == "/api/v1/workers"
    assert completion["status"] == 200


@pytest.mark.asyncio
async def test_private_registration_enrolls_the_original_worker(
    native_home: Path, sqlite_template: Path
) -> None:
    async with scenario(native_home / "first", sqlite_template) as current:
        before = await current.api_command("stats")
        await tcp_parity(current)
        after = await current.api_command("stats")
        assert phases(after) == phases(before)
        first = receipt(await current.exchange())
        assert first.worker_id == registration(current.worker).name
        assert first.incarnation_id == registration(current.worker).incarnation_id
        rows = record_rows(await current.api_command("state"))
        for table in (
            "worker",
            "worker_execution_domain",
            "worker_incarnation",
            "event",
        ):
            records = rows[table]
            assert isinstance(records, list)
            assert len(records) == 1
        worker_rows = rows["worker"]
        assert isinstance(worker_rows, list)
        assert parse_json_object(worker_rows[0])["version"] == "1"
        assert_registration_audit(rows, current, first)

    assert_registration_diagnostic(current, replayed=False)


@pytest.mark.asyncio
async def test_private_registration_refuses_replaced_directory_before_bind(
    native_home: Path, sqlite_template: Path
) -> None:
    root = native_home / "replace"
    root.mkdir(mode=0o700)
    api_root = root / "api"
    api_root.mkdir(mode=0o700)
    original = root / "held"
    database = copy_sqlite_template(sqlite_template, root / "registration.db")
    controller, inherited = socket.socketpair()
    with controller, inherited:
        controller.setblocking(False)
        async with child(
            [
                sys.executable,
                "-I",
                str(API_ENTRY),
                str(inherited.fileno()),
                str(root),
                str(database.sqlite_path),
                "normal",
            ],
            inherited.fileno(),
            root / "api.debug",
            directory=api_root,
        ) as api:
            inherited.close()
            assert (await api.read())["kind"] == "seeded"
            api_root.rename(original)
            api_root.mkdir(mode=0o700)
            identity = live_identity(NativeIdentityReader(), os.getpid())
            await api.write(
                json.dumps(
                    {
                        "launcher": identity.model_dump(mode="json"),
                        "descriptor": controller.fileno(),
                    }
                ).encode()
            )
            assert await api.read() == {"kind": "refused"}
            assert await api.wait() == 1
            async with asyncio.timeout(5):
                assert await asyncio.get_running_loop().sock_recv(controller, 1) == b""

    assert list(api_root.iterdir()) == []
    assert list(original.iterdir()) == []


async def rejected_peer(current: Witness, *, bundled: bool = False) -> None:
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.setblocking(False)
        await loop.sock_connect(peer, current.site.path)
        if bundled:
            payload = registration(current.worker).model_dump_json().encode()
            request = (
                "POST /api/v1/workers HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                f"Authorization: Bearer {SERVICE}\r\n"
                f"Content-Length: {len(payload)}\r\n\r\n"
            ).encode() + payload
            try:
                await loop.sock_sendall(peer, request)
            except (BrokenPipeError, ConnectionResetError):
                pass
        try:
            async with asyncio.timeout(5):
                assert await loop.sock_recv(peer, 4096) == b""
        except ConnectionResetError:
            assert bundled


def expect_lost_reply(result: JsonObject) -> None:
    assert result["code"] == "CLT004"
    assert result["outcome"] == "unknown"
    assert result["request_id"] is None
    assert result["sockets"] == 1


def count(source: JsonObject, name: str) -> int:
    value = source.get(name, 0)
    assert type(value) is int
    return value


def record_rows(state: JsonObject) -> JsonObject:
    encoded = state["encoded"]
    assert isinstance(encoded, str)
    return parse_json_object(json.loads(encoded))


def no_writes(stats: JsonObject) -> None:
    sql = parse_json_object(database_report(stats)["sql"])
    assert all(not sql.get(key) for key in ("INSERT", "UPDATE", "DELETE", "REPLACE"))


def positive_state(rows: JsonObject) -> None:
    data = record_rows(rows)
    for table in ("worker", "worker_execution_domain", "worker_incarnation", "event"):
        values = data[table]
        assert isinstance(values, list)
        assert len(values) == 1


async def recoverable_commit(current: Witness) -> JsonObject:
    await current.api_command("hold committed")
    await current.call()
    committed = await current.api_command("wait committed")
    assert database_report(committed)["outstanding"] == 0
    assert count(parse_json_object(database_report(committed)["sql"]), "COMMIT") >= 1
    state = await current.api_command("state")
    positive_state(state)
    await current.api_command("abort")
    expect_lost_reply(await current.response())
    await current.api_command("release committed")
    await current.api_command("idle")
    return state


async def expect_stale_refusal(current: Witness, before: JsonObject) -> None:
    await current.call(WorkerCall(operation="register", report_peer_verification=True))
    result = await current.response()
    verified = result == {"kind": API_PEER_VERIFIED}
    if verified:
        await current.launcher.write(b"release_stale")
        result = await current.response()
    settled = await current.api_command("idle")
    unchanged = await current.api_command("state") == before

    assert {
        "peer_verified": verified,
        "result": {
            key: result[key]
            for key in ("code", "reason", "outcome", "request_id", "sockets")
            if key in result
        },
        "phases": phases(settled),
        "fenced": settled["fenced"],
        "occupied": settled["occupied"],
        "yielded_checkout": settled["yielded_checkout"],
        "outstanding_checkouts": database_report(settled)["outstanding"],
        "unchanged_state": unchanged,
    } == {
        "peer_verified": True,
        "result": {
            "code": "CLT004",
            "reason": "stream",
            "outcome": "unknown",
            "request_id": None,
            "sockets": 1,
        },
        "phases": {"peer_refused": 1},
        "fenced": True,
        "occupied": False,
        "yielded_checkout": False,
        "outstanding_checkouts": 0,
        "unchanged_state": True,
    }
    no_writes(settled)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        "pipeline",
        "wrong_api",
        "cancel",
        "generation",
        "enrollment",
        "directory_mode",
        "path_replaced",
        "stale",
        "missing",
        "bad_site",
    ],
)
async def test_private_registration_refuses_substituted_and_competing_peers(
    native_home: Path, sqlite_template: Path, kind: str
) -> None:
    from tests.client.test_private_worker_unix import api_child

    variant = (
        kind
        if kind
        in (
            "generation",
            "enrollment",
            "directory_mode",
            "path_replaced",
            "stale",
            "missing",
        )
        else "normal"
    )
    async with scenario(
        native_home / "peer", sqlite_template, variant=variant
    ) as current:
        if kind in ("generation", "enrollment", "directory_mode", "path_replaced"):
            assert current.api_finished
            return
        if kind in ("stale", "missing"):
            before = await current.api_command("state")
            await current.api_command("reset")
            if kind == "stale":
                await expect_stale_refusal(current, before)
                return
            failure = await current.exchange()
            assert failure["code"] == "CLT004"
            assert not phases(await current.api_command("stats")).get("parser")
            assert await current.api_command("state") == before
            return
        before = await current.api_command("stats")
        await rejected_peer(current, bundled=True)
        rejected = await current.api_command("idle")
        assert phases(rejected) == {"peer_refused": 1}
        assert (
            count(rejected, "native_requests") == count(before, "native_requests") + 1
        )
        assert (
            database_report(rejected)["checkout"] == database_report(before)["checkout"]
        )
        if kind == "pipeline":
            await current.api_command("reset")
            assert await current.exchange(WorkerCall(operation="pipeline")) == {
                "responses": 1,
                "eof": True,
            }
            admitted = await current.api_command("stats")
            assert phases(admitted)["parser"] == 1
            assert phases(admitted)["body"] == 1
            assert phases(admitted)["writer_handoff"] == 1
            positive_state(await current.api_command("state"))
            return
        if kind == "bad_site":
            site = SocketSite(
                path=str(native_home / "absent" / "registration.sock"),
                directory=current.site.directory,
                socket=current.site.socket,
            )
            assert await current.exchange(
                WorkerCall(operation="register", site=site)
            ) == {
                "code": "CLT001",
                "outcome": "not_sent",
                "sockets": 0,
            }
            return
        async with api_child(native_home / "substitute", "wrong") as substitute:
            site = SocketSite(
                path=substitute.site.path,
                directory=substitute.site.directory,
                socket=substitute.site.socket,
            )
            failure = await current.exchange(
                WorkerCall(operation="register", site=site, cancel=kind == "cancel")
            )
            assert failure["sockets"] == 1
            if kind == "cancel":
                assert failure["cancelled"] is True
            else:
                assert failure["outcome"] == "not_sent"
            assert await substitute.record() == {
                "received": 0,
                "descriptor_closed": True,
            }
            assert await substitute.wait() == 0


@pytest.mark.asyncio
async def test_private_registration_refuses_a_different_valid_service_token(
    native_home: Path, sqlite_template: Path
) -> None:
    async with scenario(
        native_home / "other", sqlite_template, variant="alternate"
    ) as current:
        before = await current.api_command("state")
        await current.api_command("reset")
        assert await current.exchange(WorkerCall(operation="bundled")) == {
            "responses": 1,
            "eof": True,
            "forbidden": True,
        }
        status = await current.api_command("stats")
        assert phases(status) == {"parser": 1}
        sql = parse_json_object(database_report(status)["sql"])
        assert sql.get("PROTECTED_READER") == 1
        assert not sql.get("WRITER_CHECKOUT")
        no_writes(status)
        assert await current.api_command("state") == before
    diagnostics = [
        parse_json_object(json.loads(line))
        for line in current.api.error.read_text().splitlines()
    ]
    assert any(
        item.get("operation") == "authenticate" and item.get("outcome") == "accepted"
        for item in diagnostics
    )


async def withdraw(current: Witness, termination: str) -> None:
    if termination == "worker":
        await current.launcher.write(b"worker_exit")
        assert await current.launcher.read() == {"kind": "reaped", "status": -9}
        assert await current.launcher.wait() == 0
        current.worker_finished = current.launcher_finished = True
    elif termination == "launcher":
        current.launcher.process.kill()
        await current.launcher.exit.readiness
        assert current.launcher.exit.exited
        assert await current.launcher.wait() == -9
        current.launcher_finished = True
    else:
        await current.launcher.write(b"stop")
        assert await current.launcher.read() == {"kind": "stopped"}


async def loss_before_selector(current: Witness, termination: str) -> None:
    before = await current.api_command("state")
    await current.api_command("reset")
    await current.call()
    assert await current.api.read() == {"kind": "authority_checked", "fenced": False}
    if termination == "worker":
        await current.launcher.write(b"worker_exit_keep")
        assert await current.launcher.read() == {"kind": "worker_exited", "status": -9}
        assert current.launcher.process.poll() is None
        current.worker_finished = True
        current.worker_killed = True
    else:
        await withdraw(current, termination)
        assert (
            live_identity(NativeIdentityReader(), current.worker.pid) == current.worker
        )
    await current.api.write(b"release")
    assert await current.api.read() == {"kind": "authority_released", "fenced": False}
    if termination != "worker":
        assert (await current.response())["code"] in ("API005", "CLT004")
    await current.api_command("wait_fenced")
    settled = await current.api_command("idle")
    assert not phases(settled).get("writer_handoff")
    assert database_report(settled)["outstanding"] == 0
    no_writes(settled)
    assert await current.api_command("state") == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("termination", "stage"),
    [
        (termination, stage)
        for termination in ("stop", "worker", "launcher")
        for stage in ("writer_wait", "writer_handoff", "committed")
    ]
    + [("revocation", "authority"), ("expiry", "authority")]
    + [("worker", "authority_kernel"), ("launcher", "authority_kernel")],
)
async def test_private_registration_orders_stop_and_owner_loss(
    native_home: Path, sqlite_template: Path, termination: str, stage: str
) -> None:
    variant = "authority_kernel" if stage == "authority_kernel" else "normal"
    async with scenario(
        native_home / "loss", sqlite_template, variant=variant
    ) as current:
        if stage == "authority_kernel":
            await loss_before_selector(current, termination)
            return
        before = await current.api_command("state")
        blocker: JsonObject | None = None
        phase = "writer_wait" if stage == "authority" else stage
        if stage == "writer_wait":
            blocker = await current.api_command("block_writer")
        else:
            await current.api_command(f"hold {phase}")
        await current.call()
        parked = await current.api_command(f"wait {phase}")
        if stage == "writer_wait":
            queued = await current.api_command("contending")
            assert database_report(queued)["outstanding"] == 1
            assert blocker is not None
            assert (
                count(database_report(queued), "checkout")
                == count(database_report(blocker), "checkout") + 1
            )
        elif stage == "writer_handoff":
            assert database_report(parked)["outstanding"] == 1
        else:
            assert database_report(parked)["outstanding"] == 0
        if stage == "authority":
            await current.api_command(
                "revoke" if termination == "revocation" else "expire"
            )
            await current.api_command("reset")
            await current.api_command(f"release {phase}")
            assert (await current.response())["code"] == "API005"
            status = await current.api_command("idle")
            assert not phases(status).get("writer_handoff")
            no_writes(status)
            assert await current.api_command("state") == before
            return
        await withdraw(current, termination)
        await current.api_command("wait_fenced")
        if termination != "worker":
            expect_lost_reply(await current.response())
        if stage == "writer_wait":
            await current.api_command("unblock_writer")
        else:
            await current.api_command(f"release {stage}")
        settled = await current.api_command("idle")
        assert settled["fenced"] is True
        assert database_report(settled)["outstanding"] == 0
        after = await current.api_command("state")
        if stage == "writer_wait":
            assert after == before
        else:
            positive_state(after)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as late:
            with pytest.raises(ConnectionRefusedError):
                late.connect(current.site.path)


async def recover_exact(current: Witness, committed: JsonObject) -> None:
    exact = receipt(await current.exchange())
    assert exact.worker_id == registration(current.worker).name
    assert exact.incarnation_id == registration(current.worker).incarnation_id
    incarnations = record_rows(committed)["worker_incarnation"]
    assert isinstance(incarnations, list)
    assert (
        exact.registered_at.isoformat()
        == parse_json_object(incarnations[0])["registered_at"]
    )
    assert_registration_audit(record_rows(committed), current, exact)
    assert await current.api_command("state") == committed
    stable = await current.api_command("stats")
    no_writes(stable)
    assert parse_json_object(database_report(stable)["sql"])["PROTECTED_READER"] == 3
    assert phases(stable).get("writer_handoff") is None
    assert phases(stable)["recovery_release"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "exact",
        "group",
        "capacity",
        "dto_domain",
        "revocation",
        "expiry",
        "retired",
        "domain",
        "contradict_domain",
    ],
)
async def test_private_registration_lost_reply_replays_only_the_original_result(
    native_home: Path, sqlite_template: Path, change: str
) -> None:
    async with scenario(native_home / "replay", sqlite_template) as current:
        committed = await recoverable_commit(current)
        await current.api_command("reset")
        if change == "exact":
            await recover_exact(current, committed)
        elif change in ("group", "capacity", "dto_domain"):
            call = WorkerCall.model_validate(
                {
                    "operation": "register",
                    "change": "domain" if change == "dto_domain" else change,
                }
            )
            assert (await current.exchange(call))["code"] == "API005"
        elif change == "revocation":
            await current.api_command("hold recovery_wait")
            await current.call()
            await current.api_command("wait recovery_wait")
            await current.api_command("revoke")
            await current.api_command("reset")
            await current.api_command("release recovery_wait")
            assert (await current.response())["code"] == "API005"
            await current.api_command("idle")
        elif change == "expiry":
            await current.api_command("hold recovery_release")
            await current.call()
            await current.api_command("wait recovery_release")
            await current.api_command("expire")
            await current.api_command("release recovery_release")
            assert (await current.response())["code"] == "API005"
            await current.api_command("idle")
        else:
            command = {
                "retired": "retire",
                "domain": "remove_domain",
                "contradict_domain": "contradict_domain",
            }[change]
            await current.api_command(command)
            altered = await current.api_command("state")
            await current.api_command("reset")
            assert (await current.exchange())["code"] == "API002"
            assert await current.api_command("state") == altered
        no_writes(await current.api_command("stats"))

    if change == "exact":
        assert_registration_diagnostic(current, replayed=True)


@pytest.mark.asyncio
async def test_private_registration_refuses_missing_original_receipt(
    native_home: Path, sqlite_template: Path
) -> None:
    async with scenario(native_home / "missing", sqlite_template) as current:
        durable = await recoverable_commit(current)
        await current.api_command("delete_receipt")
        missing = await current.api_command("state")
        assert record_rows(missing) == {
            **record_rows(durable),
            "worker_incarnation": [],
        }
        await current.api_command("reset")
        assert (await current.exchange())["code"] == "API002"
        no_writes(await current.api_command("stats"))
        assert await current.api_command("state") == missing


async def held_owner_settles(current: Witness, *, drain_error: bool) -> None:
    before = await current.api_command("stats")
    await current.api_command("hold writer_handoff")
    await current.call()
    held = await current.api_command("wait writer_handoff")
    assert database_report(held)["outstanding"] == 1
    await current.api_command("abort")
    expect_lost_reply(await current.response())
    charged = await current.api_command("stats")
    assert count(charged, "native_requests") == count(before, "native_requests") + 1
    assert charged["occupied"] is True
    assert charged["fenced"] is False
    assert database_report(charged)["outstanding"] == 1
    assert live_identity(NativeIdentityReader(), current.worker.pid) == current.worker
    assert current.launcher.process.poll() is None
    await rejected_peer(current)
    refused = await current.api_command("stats")
    assert {key: value for key, value in refused.items() if key != "kind"} == {
        key: value for key, value in charged.items() if key != "kind"
    }
    async with httpx.AsyncClient(trust_env=False) as tcp:
        assert (await tcp.get(current.url("/healthz"))).status_code == 200
    draining = await current.api_command("drain")
    assert draining["fenced"] is True
    assert draining["occupied"] is True
    assert draining["drain_failed"] is drain_error
    assert database_report(draining)["closing"] is None
    assert database_report(draining)["outstanding"] == 1
    await current.api_command("release writer_handoff")
    settled = await current.finish_api()
    assert settled.get("drain_error", False) is drain_error
    assert settled["lifespan_shutdown"] == 1
    database = database_report(settled)
    assert database["outstanding"] == 0
    assert database["closed_while_checked_out"] == 0
    assert database["opened"] == database["closed"]
    sql = parse_json_object(database["sql"])
    charged_sql = parse_json_object(database_report(charged)["sql"])
    assert count(sql, "COMMIT") == count(charged_sql, "COMMIT") + 1
    verification = Database(
        sqlite_settings(Path(current.site.path).parents[1] / "registration.db")
    )
    try:
        rows = await registry_state(verification)
        assert all(
            len(rows[name]) == 1
            for name in (
                "worker",
                "worker_incarnation",
                "worker_execution_domain",
                "event",
            )
        )
    finally:
        await verification.close()
    closing_checks = database["closing"]
    assert isinstance(closing_checks, list)
    assert closing_checks[0] == 0
    assert count(database, "closed") > count({"value": closing_checks[1]}, "value")


async def original_orphan_settles(current: Witness) -> None:
    with closing(ExitAnchor(current.worker.pid, direct_child=False)) as worker:
        assert not worker.unknown
        assert not current.launcher.exit.unknown
        await withdraw(current, "launcher")
        await current.api_command("wait_fenced")
        settled = await current.finish_api()
        assert database_report(settled)["opened"] == database_report(settled)["closed"]
        assert not Path(current.site.path).exists()
        assert (
            live_identity(NativeIdentityReader(), current.worker.pid) == current.worker
        )
        await current.finish_worker()
        async with asyncio.timeout(5):
            await worker.readiness
            while not worker.reaped:
                assert not worker.unknown
                await worker.next_change
        assert worker.exited
        assert worker.reaped
        assert not worker.unknown


async def withdraw_during_sqlite_entry(current: Witness, *, recovering: bool) -> None:
    before = (
        await recoverable_commit(current)
        if recovering
        else await current.api_command("state")
    )
    await current.api_command("reset")
    idle = await current.api_command("stats")
    owner = "BEGIN DEFERRED" if recovering else "writer"
    await current.api_command(f"park_entry {owner}")
    await current.call()
    parked = await current.api_command("wait_entry")
    assert parked["occupied"] is True
    assert parked["yielded_checkout"] is False
    assert database_report(parked)["outstanding"] == 1
    await current.api_command("exchange_deadline" if recovering else "abort")
    expect_lost_reply(await current.response())
    charged = await current.api_command("stats")
    assert count(charged, "native_requests") == count(idle, "native_requests") + 1
    assert charged["fenced"] is False
    assert charged["occupied"] is True
    assert charged["yielded_checkout"] is False
    assert database_report(charged)["outstanding"] == 1
    await rejected_peer(current)
    assert await current.api_command("stats") == charged
    completed = await current.api_command("release_entry")
    settled = await current.api_command("idle")

    assert completed["task_completed"] is True
    assert database_report(completed)["outstanding"] == 0
    assert (completed["occupied"], completed["exchange_present"]) == (False, False)
    assert settled["occupied"] is False
    assert database_report(settled)["outstanding"] == 0
    assert not phases(settled).get("writer_handoff")
    no_writes(settled)
    assert await current.api_command("state") == before


async def reject_late_stop(current: Witness) -> None:
    receipt(await current.exchange())
    await send_line(current.commands.fileno(), b"stop")
    await current.launcher.write(b"reap")
    assert await current.launcher.read() == {"kind": "reaped", "status": 1}
    assert await current.launcher.wait() == 0
    current.worker_finished = True
    current.launcher_finished = True
    stderr = Path(current.site.path).parents[1] / "worker" / WORKER_STDERR
    assert stderr.read_text() == "private registration worker refused\n"
    positive_state(await current.api_command("state"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cause",
    [
        "held",
        "drain_error",
        "orphan",
        "partial_headers",
        "partial_body",
        "short",
        "writer_entry",
        "reader_entry",
        "late_stop",
    ],
)
async def test_private_registration_joins_private_owners(
    native_home: Path, sqlite_template: Path, cause: str
) -> None:
    variant = cause if cause in ("drain_error", "short") else "normal"
    async with scenario(
        native_home / "joins", sqlite_template, variant=variant
    ) as current:
        if cause in ("held", "drain_error"):
            await held_owner_settles(current, drain_error=cause == "drain_error")
        elif cause == "orphan":
            await original_orphan_settles(current)
        elif cause in ("writer_entry", "reader_entry"):
            await withdraw_during_sqlite_entry(
                current, recovering=cause == "reader_entry"
            )
        elif cause == "late_stop":
            await reject_late_stop(current)
        elif cause == "short":
            settled = await current.api_command("wait_fenced")
            assert not phases(settled)
            assert database_report(settled)["outstanding"] == 0
        else:
            before = await current.api_command("state")
            await current.api_command("reset")
            call = WorkerCall.model_validate({"operation": cause})
            frozen = await current.api_command("freeze")
            origin = frozen["origin"]
            assert isinstance(origin, float)
            await current.call(call)
            family = "headers" if cause == "partial_headers" else "body"
            first = await current.api_command(f"fragment {family}_first")
            await send_line(current.commands.fileno(), b"fragment")
            later = await current.api_command(f"fragment {family}_later")
            assert first["deadline"] == origin + 15
            assert later["deadline"] == origin + 15
            result = await current.response()
            await current.api_command("idle")
            assert result["eof"] is True
            assert result["responses"] == 0
            status = await current.api_command("stats")
            assert not phases(status).get("writer_handoff")
            if cause == "partial_headers":
                assert not phases(status).get("parser")
            else:
                assert phases(status)["parser"] == 1
                assert phases(status)["body"] == 1
            no_writes(status)
            assert await current.api_command("state") == before
