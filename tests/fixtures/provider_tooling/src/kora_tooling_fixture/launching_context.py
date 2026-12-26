import asyncio
import json
import os
import signal
import socket
import sys
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar, get_args

from pydantic import BaseModel, ConfigDict

from kora.conformance.harness import HarnessCase, HarnessCaseContext
from kora.protocols.common import ProtocolContext
from kora.protocols.harness import Launch, LaunchEnd, LaunchInputs, Placement
from kora.protocols.lifetime import (
    ActivationResult,
    CleanupOutcome,
    ConformanceLifetime,
    ReservationRequest,
    ReservationToken,
    ResourceKind,
    TemporaryTreeRegistration,
    TemporaryTreeRequest,
    new_operation_id,
)
from kora.protocols.vcs import WorkspaceTarget
from kora.runner.filesystem import (
    DirectoryAnchor,
    DirectoryIdentity,
    FilesystemError,
    create_directory,
    open_private_directory,
    remove_directory,
)

from .local_runtime_case import local_runtime_case

T = TypeVar("T")


async def settled(task: asyncio.Task[T]) -> T:
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class Handshake(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pid: int
    cwd: str
    placements: list[str]


class FixtureLaunch:
    def __init__(self, cli_path: Path, startup_pause: asyncio.Event | None) -> None:
        self.cli_path = cli_path
        self.startup_pause = startup_pause
        self.process: asyncio.subprocess.Process | None = None
        self.starting: asyncio.Task[asyncio.subprocess.Process] | None = None
        self.ready = asyncio.Event()
        self.closed = False
        self.killed = False
        self.handshake: Handshake | None = None

    async def start(
        self, inputs: LaunchInputs, placements: Mapping[Placement, Path]
    ) -> None:
        assert self.starting is None
        assert not self.closed
        self.starting = asyncio.create_task(
            asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-S",
                "-B",
                str(self.cli_path),
                *(str(path) for path in placements.values()),
                cwd=inputs.cwd,
                env=dict(inputs.environment),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=8192,
            )
        )
        try:
            await settled(self.starting)
        finally:
            if self.starting.done() and not self.starting.cancelled():
                self.process = self.starting.result()
                self.ready.set()
        assert self.process is not None
        assert self.process.stdout is not None
        prefix = await self.process.stdout.readexactly(1)
        if self.startup_pause is not None:
            self.startup_pause.set()
            await asyncio.get_running_loop().create_future()
        self.handshake = Handshake.model_validate_json(
            prefix + await self.process.stdout.readline()
        )
        assert self.handshake.pid == self.process.pid
        assert self.handshake.cwd == str(inputs.cwd)
        assert self.handshake.placements == [str(path) for path in placements.values()]
        assert all(
            (path / "accessed").read_text() == "child" for path in placements.values()
        )

    async def command(self, command: str) -> None:
        assert self.process is not None
        assert self.process.stdin is not None
        self.process.stdin.write((command + "\n").encode())
        await self.process.stdin.drain()
        if command in {"allowed", "denied", "hold"}:
            assert self.process.stdout is not None
            assert await self.process.stdout.readline() == (command + "\n").encode()

    async def ended(self) -> LaunchEnd:
        await self.ready.wait()
        if self.process is None:
            return LaunchEnd("launch_failed", None, None)
        code = await self.process.wait()
        return LaunchEnd(
            "cancel" if self.killed else None,
            code if code >= 0 else None,
            -code if code < 0 else None,
        )

    async def kill(self) -> None:
        if self.process is not None and self.process.returncode is None:
            self.killed = True
            self.process.kill()
        if self.process is not None:
            await self.process.wait()

    async def close(self) -> None:
        if self.closed:
            return
        await self.kill()
        if self.process is not None:
            assert self.process.stdout is not None
            assert self.process.stdin is not None
            self.process.stdin.close()
            await self.process.stdin.wait_closed()
            remaining = 8192
            while payload := await self.process.stdout.read(remaining + 1):
                remaining -= len(payload)
                assert remaining >= 0
            assert self.process.stdout.at_eof()
        self.closed = True
        self.ready.set()


@dataclass(frozen=True)
class CaseTree:
    path: Path
    identity: DirectoryIdentity

    def open(self) -> DirectoryAnchor:
        parent = DirectoryAnchor.open_path(self.path)
        if parent.identity != self.identity:
            parent.close()
            raise FilesystemError("identity_mismatch")
        return parent

    def require_empty(self) -> None:
        with closing(self.open()) as parent, os.scandir(parent.descriptor) as entries:
            if next(entries, None) is not None:
                raise FilesystemError("unsettled_case")


class CaseLaunches:
    def __init__(
        self,
        tree: CaseTree,
        scope: DirectoryAnchor,
        mode: str,
        startup_pause: asyncio.Event,
    ) -> None:
        self.tree = tree
        self.identity = scope.identity
        self.root = tree.path / scope.identity.name
        self.mode = mode
        self.startup_pause = startup_pause
        self.workspace = self.root / "workspace"
        self.placements: Mapping[Placement, Path] = {
            name: self.root / name for name in get_args(Placement)
        }
        self.directories: dict[str, DirectoryIdentity] = {}
        for path in (self.workspace, *self.placements.values()):
            os.mkdir(path.name, mode=0o700, dir_fd=scope.descriptor)
            with closing(open_private_directory(scope, path.name)) as child:
                self.directories[path.name] = child.identity
        self.launch: FixtureLaunch | None = None
        self.closed = False
        self.loop = asyncio.get_running_loop()
        self.cleanup_loop: asyncio.AbstractEventLoop | None = None

    async def allocate(self, inputs: LaunchInputs) -> Launch:
        assert self.launch is None
        assert not self.closed
        assert inputs.cwd == self.workspace
        executable = self.placements["harness_input"] / "child"
        with (
            closing(self.tree.open()) as parent,
            closing(parent.open_child(self.identity)) as scope,
        ):
            for expected in self.directories.values():
                with closing(scope.open_child(expected)) as child:
                    if expected.name == "harness_input":
                        descriptor = os.open(
                            "child",
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                            0o700,
                            dir_fd=child.descriptor,
                        )
                        with os.fdopen(descriptor, "w") as target:
                            target.write(
                                "#!"
                                + sys.executable
                                + "\n"
                                + Path(__file__)
                                .with_name("launching_child.py")
                                .read_text()
                            )
        self.launch = FixtureLaunch(
            executable, self.startup_pause if self.mode == "startup_cancel" else None
        )
        if self.mode == "allocation_failure":
            raise RuntimeError("allocation failed")
        return self.launch

    async def close(self) -> None:
        self.cleanup_loop = asyncio.get_running_loop()
        assert self.cleanup_loop is self.loop
        if self.launch is not None:
            await self.launch.close()
        self.closed = True


class ContextOwner:
    def __init__(self, root: Path | None = None, mode: str = "success") -> None:
        self.root = root
        self.mode = mode
        self.lifetime: ConformanceLifetime | None = None
        self.feedback: str | None = None
        self.observe_pi_fixture = False
        self.reported = False
        self.cases: list[CaseLaunches] = []
        self.active: CaseLaunches | None = None
        self.tree: CaseTree | None = None
        self.resource_id: str | None = None
        self.busy = False
        self.finished = False
        self.entered = asyncio.Event()
        self.startup_pause = asyncio.Event()
        self.cleanup_entered = asyncio.Event()
        self.cleanup_release = asyncio.Event()

    @asynccontextmanager
    async def context(
        self, case: HarnessCase, protocol: ProtocolContext
    ) -> AsyncGenerator[HarnessCaseContext]:
        if self.busy or self.finished:
            raise RuntimeError("case owner unavailable")
        self.busy = True
        scope: DirectoryAnchor | None = None
        current: CaseLaunches | None = None
        try:
            if (
                self.lifetime is not None
                and self.mode in {"runtime_complete", "runtime_fixture_exit"}
                and not self.reported
                and self.feedback is not None
            ):
                self.reported = True
                runtime_tree = await self.lifetime.reserve(
                    ReservationRequest(
                        operation_id=new_operation_id(),
                        kind=ResourceKind.TEMPORARY_TREE,
                    )
                )
                runtime_root, registration = await self.acquire_tree(
                    self.lifetime, runtime_tree.token
                )
                await local_runtime_case(
                    self.lifetime,
                    registration,
                    runtime_root,
                    protocol,
                    self.feedback,
                    exit_fixture=self.mode == "runtime_fixture_exit",
                )
            if self.tree is None:
                self.tree = await self.acquire_cases()
            if self.lifetime is not None:
                self.tree.require_empty()
            with closing(self.tree.open()) as parent:
                scope = create_directory(parent, f"case-{len(self.cases) + 1}")
            if self.mode == "partial_cancel":
                self.entered.set()
                await asyncio.get_running_loop().create_future()
            if self.mode == "partial_pytest_exit":
                await self.report(os.getpid(), self.tree.path / scope.identity.name)
            current = CaseLaunches(self.tree, scope, self.mode, self.startup_pause)
            self.cases.append(current)
            self.active = current
            self.entered.set()
            if self.mode == "acquisition_failure":
                raise RuntimeError("acquisition failed")
            if self.mode == "acquisition_cancel":
                await asyncio.get_running_loop().create_future()
            yield HarnessCaseContext(
                WorkspaceTarget(
                    root=str(current.workspace), host_path=str(current.workspace)
                ),
                current,
            )
        finally:
            await settled(asyncio.create_task(self.close(current, scope)))

    async def acquire_cases(self) -> CaseTree:
        if self.lifetime is None:
            assert self.root is not None
            with closing(DirectoryAnchor.open_path(self.root)) as parent:
                return CaseTree(self.root, parent.identity)
        reservation = await self.lifetime.reserve(
            ReservationRequest(
                operation_id=new_operation_id(),
                kind=ResourceKind.TEMPORARY_TREE,
            )
        )
        self.resource_id = reservation.token.resource_id
        path, registration = await self.acquire_tree(self.lifetime, reservation.token)
        assert registration.resource_id == self.resource_id
        return CaseTree(
            path,
            DirectoryIdentity(
                name=registration.name,
                device=registration.device,
                inode=registration.inode,
                owner_uid=registration.owner_uid,
            ),
        )

    async def acquire_tree(
        self, lifetime: ConformanceLifetime, token: ReservationToken
    ) -> tuple[Path, TemporaryTreeRegistration]:
        acquisition = await lifetime.acquire(
            token, new_operation_id(), TemporaryTreeRequest()
        )
        registration = acquisition.registration
        assert isinstance(registration, TemporaryTreeRegistration)
        root = Path.cwd().parent / registration.name
        metadata = root.lstat()
        assert (metadata.st_dev, metadata.st_ino, metadata.st_uid) == (
            registration.device,
            registration.inode,
            registration.owner_uid,
        )
        activation = await lifetime.acknowledge(
            token, acquisition.operation_id, acquisition.revision
        )
        assert activation.result is ActivationResult.ACTIVE
        return root, registration

    async def close(
        self, current: CaseLaunches | None, scope: DirectoryAnchor | None
    ) -> None:
        self.cleanup_entered.set()
        if self.mode == "cleanup_cancel":
            await self.cleanup_release.wait()
        if scope is None:
            if self.tree is None and self.resource_id is not None:
                await self.release_tree()
            return
        with closing(scope):
            async with asyncio.timeout(5) as timeout:
                if current is not None:
                    await current.close()
                    for expected in current.directories.values():
                        scope.open_child(expected).close()
                assert self.tree is not None
                with closing(self.tree.open()) as parent:
                    remove_directory(parent, scope.identity)
                if self.lifetime is not None:
                    self.tree.require_empty()
                deadline = timeout.when()
                if deadline is None or asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError
        self.active = None
        if current is not None:
            self.busy = False

    async def release_tree(self) -> None:
        assert self.lifetime is not None
        assert self.resource_id is not None
        async with asyncio.timeout(5):
            report = await self.lifetime.close(self.resource_id)
            assert report.state is CleanupOutcome.CLOSED
            if self.tree is not None:
                try:
                    self.tree.path.lstat()
                except FileNotFoundError:
                    return
                raise FilesystemError("unsettled_tree")

    async def finish(self) -> None:
        if self.busy or self.finished:
            raise RuntimeError("case owner unavailable")
        self.finished = True
        if self.resource_id is not None:
            assert self.tree is not None
            self.tree.require_empty()
            await settled(asyncio.create_task(self.release_tree()))

    async def report_started(self, current: CaseLaunches) -> None:
        if self.feedback is None or self.reported:
            return
        if self.mode == "second_pytest_exit" and len(self.cases) < 2:
            return
        launch = current.launch
        assert launch is not None
        assert launch.process is not None
        if self.mode in {"installed_cancel", "pytest_exit", "second_pytest_exit"}:
            await launch.command("hold")
        await self.report(launch.process.pid, current.root)

    async def report(self, pid: int, root: Path) -> None:
        assert self.feedback is not None
        self.reported = True
        loop = asyncio.get_running_loop()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as endpoint:
            endpoint.setblocking(False)
            await loop.sock_connect(endpoint, self.feedback)
            payload = json.dumps({"pid": pid, "root": str(root)}).encode()
            await loop.sock_sendall(endpoint, payload + b"\n")
            assert await loop.sock_recv(endpoint, 1) == b"a"
        if self.mode in {"pytest_exit", "partial_pytest_exit", "second_pytest_exit"}:
            os.kill(os.getpid(), signal.SIGKILL)
        if self.mode == "installed_cancel":
            await loop.create_future()
