import hashlib
import json
import multiprocessing
import os
import re
import secrets
import select
import signal
import socket
import sys
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
from http.client import HTTPConnection
from multiprocessing.connection import Connection
from multiprocessing.context import SpawnProcess
from pathlib import Path
from types import FrameType
from typing import cast

IMAGE = "sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149"
WORK = """import os, signal
signal.signal(signal.SIGTERM, signal.SIG_IGN)
if os.fork() == 0:
    os.setsid()
signal.alarm(120)
signal.pause()
"""
DIGEST = hashlib.sha256(WORK.encode()).hexdigest()
COMMAND = ["/usr/local/bin/python3.11", "-I", "-c", WORK]
USER = "65534:65534"
Object = dict[str, object]


class IdentityMismatch(Exception):
    pass


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise RuntimeError(reason)


def mapping(value: object) -> Object:
    if not isinstance(value, dict):
        raise ValueError("invalid Engine object")
    return cast(Object, value)


def identifier(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("invalid Engine resource ID")
    return value


@dataclass(frozen=True)
class Engine:
    path: str

    def request(
        self, method: str, path: str, status: int = 200, body: Object | None = None
    ) -> Object:
        with (
            closing(HTTPConnection("localhost", timeout=10)) as connection,
            socket.socket(socket.AF_UNIX) as local,
        ):
            local.settimeout(10)
            local.connect(self.path)
            connection.sock = local
            connection.request(
                method,
                "/v1.45/" + path,
                None if body is None else json.dumps(body),
                {"Content-Type": "application/json"},
            )
            with connection.getresponse() as response:
                require(response.status == status, f"Engine returned {response.status}")
                if status not in (200, 201):
                    return {}
                payload = response.read(262145)
                require(len(payload) <= 262144, "oversized Engine reply")
                return mapping(json.loads(payload))


@dataclass(frozen=True)
class Job:
    engine: Engine
    domain: str
    attempt: str
    nonce: str
    container: str

    @property
    def name(self) -> str:
        return "kora-lifecycle-" + self.nonce

    @property
    def labels(self) -> Object:
        return {
            "kora.probe.domain": self.domain,
            "kora.probe.attempt": self.attempt,
            "kora.probe.nonce": self.nonce,
            "kora.probe.digest": DIGEST,
        }

    def inspect(self) -> Object:
        target = identifier(self.container)
        data = self.engine.request("GET", f"containers/{target}/json")
        config = mapping(data["Config"])
        if (
            data["Id"] != target
            or data["Name"] != "/" + self.name
            or data["Image"] != IMAGE
            or config["Labels"] != self.labels
        ):
            raise IdentityMismatch
        return data

    def start(self) -> None:
        data = self.inspect()
        host = mapping(data["HostConfig"])
        require(
            mapping(data["State"])["Status"] == "created"
            and mapping(data["Config"])["User"] == USER
            and mapping(data["Config"])["Entrypoint"] == COMMAND
            and host["NetworkMode"] == "none"
            and host["PidMode"] in ("", "private")
            and host["Privileged"] is False
            and host["ReadonlyRootfs"] is True
            and not host["CapAdd"]
            and host["CapDrop"] == ["ALL"]
            and not host["Binds"]
            and host["SecurityOpt"] == ["no-new-privileges"]
            and mapping(host["RestartPolicy"])["Name"] == "no",
            "unsafe candidate",
        )
        workspace = volume(data)
        require(
            self.engine.request("GET", "volumes/" + workspace)["Name"] == workspace,
            "workspace unavailable",
        )
        self.engine.request("POST", f"containers/{self.container}/start", 204)

    def running(self) -> Object:
        data = self.inspect()
        state = mapping(data["State"])
        require(
            state["Status"] == "running" and data["RestartCount"] == 0,
            "candidate not continuously running",
        )
        return state

    def cancel(self, expected: Object) -> None:
        require(self.running() == expected, "candidate changed")
        self.engine.request("POST", f"containers/{self.container}/stop?t=1", 204)
        state = mapping(self.inspect()["State"])
        require(
            state["Status"] == "exited"
            and state["Pid"] == 0
            and state["ExitCode"] == 137
            and state["OOMKilled"] is False
            and state["StartedAt"] == expected["StartedAt"],
            "whole container stop unconfirmed",
        )


def volume(data: Object) -> str:
    mounts = data["Mounts"]
    if not isinstance(mounts, list) or len(cast(list[object], mounts)) != 1:
        raise ValueError("unexpected mounts")
    mount = mapping(cast(list[object], mounts)[0])
    require(
        mount["Type"] == "volume"
        and mount["Destination"] == "/work"
        and mount["Driver"] == "local",
        "unexpected workspace",
    )
    return identifier(mount["Name"])


@contextmanager
def fixture(engine: Engine, domain: str) -> Generator[Job, None, None]:
    job = Job(engine, domain, secrets.token_hex(16), secrets.token_hex(16), "")
    spec: Object = {
        "Image": IMAGE,
        "User": USER,
        "Entrypoint": COMMAND,
        "Labels": job.labels,
        "Volumes": {"/work": {}},
        "HostConfig": {
            "NetworkMode": "none",
            "CapDrop": ["ALL"],
            "ReadonlyRootfs": True,
            "SecurityOpt": ["no-new-privileges"],
            "RestartPolicy": {"Name": "no"},
            "LogConfig": {"Type": "none"},
            "PidsLimit": 8,
            "Memory": 67108864,
        },
    }
    try:
        reply = engine.request("POST", "containers/create?name=" + job.name, 201, spec)
        job = replace(job, container=identifier(reply["Id"]))
        yield job
    finally:
        if not job.container:
            found = engine.request("GET", f"containers/{job.name}/json")
            job = replace(job, container=identifier(found["Id"]))
        workspace = volume(job.inspect())
        path = "containers/" + job.container
        engine.request("DELETE", path + "?force=1&v=1", 204)
        engine.request("GET", path + "/json", 404)
        engine.request("GET", "volumes/" + workspace, 404)


def launch(job: Job, ready: Connection) -> None:
    job.start()
    ready.send_bytes(b"started")
    signal.pause()


def recover(job: Job, expected: Object, peer: Job) -> None:
    peer_state = peer.running()
    for foreign, state in (
        (replace(peer, attempt=job.attempt), peer_state),
        (replace(job, domain=secrets.token_hex(16)), expected),
        (replace(job, container=peer.container), peer_state),
    ):
        try:
            foreign.cancel(state)
        except IdentityMismatch:
            continue
        raise RuntimeError("foreign identity accepted")
    job.cancel(expected)


@contextmanager
def supervisor(
    target: Callable[..., None], *args: object
) -> Generator[SpawnProcess, None, None]:
    process = multiprocessing.get_context("spawn").Process(target=target, args=args)
    process.start()
    try:
        yield process
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()


def group(job: Job) -> Path:
    root = Path("/sys/fs/cgroup")
    path = root / "docker" / job.container
    if path.is_dir():
        return path
    return root / "system.slice" / f"docker-{job.container}.scope"


def watch(job: Job, state: Object, stack: ExitStack) -> select.poll:
    if sys.platform != "linux":
        raise OSError("Linux pidfds required")
    leader = state["Pid"]
    if not isinstance(leader, int) or leader <= 0:
        raise ValueError("missing container leader")
    members = group(job) / "cgroup.procs"
    children = Path(f"/proc/{leader}/task/{leader}/children")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        pids = {int(pid) for pid in members.read_text().split()}
        if leader in pids and len(pids) == 2:
            child = (pids - {leader}).pop()
            if (
                children.read_text().split() == [str(child)]
                and os.getsid(child) == child
            ):
                watched = select.poll()
                for pid in pids:
                    descriptor = os.pidfd_open(pid)
                    stack.callback(os.close, descriptor)
                    watched.register(descriptor, select.POLLIN)
                require(
                    job.running() == state
                    and {int(pid) for pid in members.read_text().split()} == pids
                    and not watched.poll(0),
                    "job changed",
                )
                return watched
        time.sleep(0.05)
    raise TimeoutError("detached descendant unavailable")


def check(engine: Engine, checkpoint: Callable[[], None]) -> None:
    info = engine.request("GET", "info")
    require(
        sys.platform == "linux"
        and info["OSType"] == "linux"
        and info["Containers"] == 0,
        "use an empty local Linux Engine",
    )
    require(
        engine.request("GET", f"images/{IMAGE}/json")["Id"] == IMAGE,
        "image unavailable",
    )
    domain = secrets.token_hex(16)
    checkpoint()
    with (
        fixture(engine, domain) as job,
        fixture(engine, domain) as peer,
        ExitStack() as stack,
    ):
        checkpoint()
        peer.start()
        original_peer = peer.running()
        peer_processes = watch(peer, original_peer, stack)
        checkpoint()
        reader, writer = multiprocessing.Pipe(duplex=False)
        with reader, writer, supervisor(launch, job, writer) as first:
            writer.close()
            require(
                reader.poll(20) and reader.recv_bytes(7) == b"started", "start failed"
            )
            original = job.running()
            candidate_group = group(job)
            watched = watch(job, original, stack)
            first.kill()
            first.join(5)
            require(first.exitcode == -signal.SIGKILL, "supervisor survived")
        checkpoint()
        require(job.running() == original and not watched.poll(0), "lost job")

        with supervisor(recover, job, original, peer) as second:
            second.join(30)
            require(second.exitcode == 0, "recovery failed")

        exited = watched.poll(0)
        require(
            len(exited) == 2 and all(flags & select.POLLIN for _, flags in exited),
            "candidate processes survived",
        )
        require(not candidate_group.exists(), "candidate cgroup survived")
        require(
            peer.running() == original_peer and not peer_processes.poll(0),
            "foreign job changed",
        )


def main() -> None:
    interrupted = False

    def interrupt(signum: int, frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = True

    def checkpoint() -> None:
        require(not interrupted, "probe interrupted")

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    require(
        len(sys.argv) == 2 and Path(sys.argv[1]).is_socket(), "local socket required"
    )
    check(Engine(sys.argv[1]), checkpoint)
    checkpoint()
    sys.stdout.write("Docker lifecycle verified\n")


if __name__ == "__main__":
    main()
