import asyncio
import json
import os
import stat
import sys
from collections.abc import AsyncGenerator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Final

from kora.executor.launcher import run_sync
from kora.executor.steps import ToolMissing, resolve_tools
from kora.models.first_agent import FirstAgentInstallation
from kora.plugins.runtime.local.bound_checkout import BoundCheckout
from kora.plugins.runtime.local.spawn import SYSTEM_PATH
from kora.plugins.vcs.git import GitVcs
from kora.plugins.vcs.git.environment import git_environment
from kora.plugins.vcs.git.plans import CommitIdentity
from kora.plugins.vcs.git.tools import GitTools, git_version
from kora.plugins.vcs.local import RemoteConfiguration, RemotePin, needs_prlimit
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.time import Clock
from kora.runner.filesystem import DirectoryIdentity
from kora.runner.installed_executable import DIRECTORY_FLAGS, EXECUTABLE_FLAGS
from kora.runner.registry import FIRST_GRANT_ARGUMENT
from kora.testing.first_agent_script import SCRIPT_SHA256, check_first_agent_script
from kora.testing.seed_checkout import FIXTURE_TIMEOUT_NS, SeedCheckout
from kora.testing.seed_repository import create_seed_repository

GRAPH_SHA256: Final = "3c75f1f147304a24536f71666970286f19c37eca7b9caa09c07569b77c967807"
ROLE_MEMBERS: Final = (
    "kora/__init__.py",
    "kora/plugins/harness/fake/adapter.py",
    "kora/plugins/harness/fake/script.py",
    "kora/plugins/runtime/local/runtime.py",
    "kora/plugins/runtime/local/spawn.py",
    "kora/plugins/runtime/local/supervisor.py",
    "kora/plugins/vcs/git/provider.py",
    "kora/runner/gate.py",
    "kora/runner/registry.py",
    "kora/testing/first_agent.py",
    "kora/testing/first_agent_installation.py",
    "kora/testing/first_agent_script.py",
    "kora/testing/runner.py",
    "kora/testing/script.py",
    "kora/testing/seed_checkout.py",
    "kora/testing/seed_repository.py",
)
MAX_MEMBER_BYTES: Final = 4 * 1024 * 1024
MAX_TOOL_BYTES: Final = 32 * 1024 * 1024
LINUX_PYTHON_315_BYTES: Final = 33_871_032
LINUX_PYTHON_315_SHA256: Final = bytes.fromhex(
    "610b28e9e2a4c0dc26e80c0f2b4f9601c379b955cce23755a75212fa984d36ce"
)


@dataclass(frozen=True, slots=True, repr=False)
class TestTool:
    path: Path
    size: int
    digest: bytes

    def read_limit(self, role: str, available: int) -> int:
        if not 0 < self.size <= available:
            raise FirstAgentMismatch()
        if self.size <= MAX_TOOL_BYTES:
            return self.size
        if (
            role == "python"
            and sys.platform == "linux"
            and os.uname().machine == "x86_64"
            and sys.implementation.name == "cpython"
            and sys.version_info == (3, 15, 0, "final", 0)
            and self.path.name == "python3.15"
            and self.size == LINUX_PYTHON_315_BYTES
            and self.digest == LINUX_PYTHON_315_SHA256
        ):
            return self.size
        raise FirstAgentMismatch()


@dataclass(frozen=True, slots=True, repr=False)
class FirstAgentProfile:
    selection: FirstAgentInstallation
    role_manifest: bytes
    tools: tuple[TestTool, ...]


@dataclass(frozen=True, slots=True, repr=False)
class _Entry:
    path: Path
    device: int
    inode: int
    size: int
    modified: int
    changed: int

    def current(self) -> bool:
        try:
            return self == _entry(self.path, self.path.lstat())
        except OSError:
            return False


def _entry(path: Path, info: os.stat_result) -> _Entry:
    return _Entry(
        path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    )


def _read(path: Path, limit: int, clock: Clock, cutoff: int) -> tuple[_Entry, bytes]:
    if not path.is_absolute() or len(path.parts) > 32 or ".." in path.parts:
        raise FirstAgentMismatch()
    with ExitStack() as stack:
        parent = os.open("/", DIRECTORY_FLAGS)
        stack.callback(os.close, parent)
        for part in path.parts[1:-1]:
            parent = os.open(part, DIRECTORY_FLAGS, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(path.name, EXECUTABLE_FLAGS, dir_fd=parent)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        entry = _entry(path, info)
        if not stat.S_ISREG(info.st_mode) or not 0 <= entry.size <= limit:
            raise FirstAgentMismatch()
        remaining = entry.size
        digest = sha256()
        while remaining:
            if clock.monotonic_ns() >= cutoff:
                raise FirstAgentMismatch()
            chunk = os.read(fd, min(remaining, 65536))
            if not chunk:
                raise FirstAgentMismatch()
            digest.update(chunk)
            remaining -= len(chunk)
        if os.read(fd, 1) or entry != _entry(path, os.fstat(fd)) or not entry.current():
            raise FirstAgentMismatch()
        return entry, digest.digest()


def _role_files(
    site: Path, expected: bytes, clock: Clock, cutoff: int
) -> tuple[_Entry, ...]:
    manifest = sha256(b"kora.installed-artifacts/1\0[")
    entries: list[_Entry] = []
    for name in ROLE_MEMBERS:
        entry, digest = _read(site / name, MAX_MEMBER_BYTES, clock, cutoff)
        if entries:
            manifest.update(b",")
        manifest.update(
            json.dumps(
                {"path": name, "sha256": digest.hex(), "size_bytes": entry.size},
                separators=(",", ":"),
                sort_keys=True,
            ).encode("ascii")
        )
        entries.append(entry)
    manifest.update(b"]")
    if manifest.digest() != expected:
        raise FirstAgentMismatch()
    return tuple(entries)


def _tool_files(
    expected: tuple[TestTool, ...], home: Path, clock: Clock, cutoff: int
) -> tuple[GitTools, tuple[_Entry, ...]]:
    names = ["git"]
    if needs_prlimit():
        names.append("prlimit")
    if sys.platform == "darwin":
        names.append("xcrun")
    paths = resolve_tools(names, SYSTEM_PATH.split(":"))
    tools = GitTools(
        paths["git"], os.path.realpath(sys.executable), paths.get("prlimit")
    )
    selected = tools.mapping()
    count = len(selected) + (2 if sys.platform == "darwin" else 0)
    available = count * MAX_TOOL_BYTES
    entries: list[_Entry] = []

    def check(role: str, path: Path) -> None:
        nonlocal available
        if len(entries) >= len(expected):
            raise FirstAgentMismatch()
        pin = expected[len(entries)]
        if path != pin.path or not os.access(path, os.X_OK):
            raise FirstAgentMismatch()
        limit = pin.read_limit(role, available)
        entry, digest = _read(path, limit, clock, cutoff)
        if not entry.size or entry.size != pin.size or digest != pin.digest:
            raise FirstAgentMismatch()
        available -= entry.size
        entries.append(entry)

    for role, name in selected.items():
        check(role, Path(name))
    if sys.platform == "darwin":
        check("xcrun", Path(paths["xcrun"]))
        remaining = cutoff - clock.monotonic_ns()
        if remaining <= 0:
            raise FirstAgentMismatch()
        result = run_sync(
            (paths["xcrun"], "--find", "git"),
            home,
            git_environment(tools.git, str(home), ()),
            remaining,
        )
        if result.exit_code != 0:
            raise FirstAgentMismatch()
        check("git", Path(os.fsdecode(result.stdout.strip())).resolve(strict=True))
    if len(entries) != len(expected):
        raise FirstAgentMismatch()
    return tools, tuple(entries)


@dataclass(frozen=True, slots=True, repr=False)
class _Observed:
    site: Path
    tools: GitTools
    files: tuple[_Entry, ...]

    def current(self) -> bool:
        try:
            current_site = Path(__file__).parents[2].resolve(strict=True)
        except OSError:
            return False
        return current_site == self.site and all(
            entry.current() for entry in self.files
        )


def _compare(
    profile: FirstAgentProfile,
    graph: bytes,
    script: bytes,
    home: Path,
    clock: Clock,
    cutoff: int,
) -> _Observed:
    if (
        not sys.flags.isolated
        or len(graph) != 1588
        or sha256(graph).hexdigest() != GRAPH_SHA256
        or FIRST_GRANT_ARGUMENT != "--closure-profile=local/2"
        or profile.selection.harness.implementation_version != "fake-1"
    ):
        raise FirstAgentMismatch()
    check_first_agent_script(script)
    try:
        site = Path(__file__).parents[2].resolve(strict=True)
        roles = _role_files(site, profile.role_manifest, clock, cutoff)
        tools, binaries = _tool_files(profile.tools, home, clock, cutoff)
    except (OSError, ToolMissing, TimeoutExpired):
        raise FirstAgentMismatch() from None
    observed = _Observed(site, tools, roles + binaries)
    if not observed.current() or clock.monotonic_ns() >= cutoff:
        raise FirstAgentMismatch()
    return observed


@dataclass(frozen=True, slots=True, repr=False)
class FirstAgentSeed:
    profile: FirstAgentProfile
    graph_sha256: str
    script_sha256: str
    root: DirectoryIdentity
    repository: DirectoryIdentity
    remote: RemoteConfiguration
    pin: RemotePin
    identity: CommitIdentity
    git_version: tuple[int, int, int]
    object_format: str
    object_ids: tuple[str, ...]

    @property
    def commit(self) -> str:
        return self.object_ids[0]


class FirstAgentSeedOwner:
    def __init__(
        self,
        profile: FirstAgentProfile,
        observed: _Observed,
        provider: GitVcs,
        checkout: SeedCheckout,
        clock: Clock,
    ) -> None:
        self._clock = clock
        self._observed = observed
        self._provider = provider
        self._checkout = checkout
        self._remote = provider.remotes["local"]
        self._idle = asyncio.Event()
        self._idle.set()
        self._close_task: asyncio.Task[None] | None = None
        self._seed = FirstAgentSeed(
            profile,
            GRAPH_SHA256,
            SCRIPT_SHA256,
            checkout.root.anchor.identity,
            checkout.source.anchor.identity,
            self._remote.configuration,
            self._remote.pin,
            provider.identity,
            git_version(checkout.git, checkout.root.path / "home"),
            checkout.object_format,
            checkout.object_ids,
        )

    def _current(self) -> bool:
        seed = self._seed
        checkout = self._checkout
        return (
            self._close_task is None
            and self._provider.remotes.get("local") is self._remote
            and self._remote.configuration == seed.remote
            and self._remote.path == seed.remote.path == str(checkout.source.path)
            and self._remote.pin == seed.pin
            and (seed.pin.device, seed.pin.inode)
            == (seed.repository.device, seed.repository.inode)
            and self._provider.identity == seed.identity
            and self._provider.git_tools == self._observed.tools
            and checkout.git == self._observed.tools.git
            and checkout.source.anchor.identity == seed.repository
            and checkout.root.anchor.identity == seed.root
            and checkout.object_ids == seed.object_ids
            and checkout.object_format == seed.object_format
            and self._observed.current()
        )

    async def verify(
        self,
        profile: FirstAgentProfile,
        graph: bytes,
        script: bytes,
        *,
        deadline_ns: int,
    ) -> FirstAgentSeed:
        if (
            not self._idle.is_set()
            or not self._current()
            or self._seed.profile != profile
        ):
            raise FirstAgentMismatch()
        cutoff = min(deadline_ns, self._clock.monotonic_ns() + FIXTURE_TIMEOUT_NS)
        if self._clock.monotonic_ns() >= cutoff:
            raise FirstAgentMismatch()
        observed = _compare(
            profile,
            graph,
            script,
            self._checkout.root.path / "home",
            self._clock,
            cutoff,
        )
        if observed != self._observed:
            raise FirstAgentMismatch()
        self._idle.clear()
        try:
            await self._checkout.verify_objects(self._current, deadline_ns=cutoff)
        finally:
            self._idle.set()
        if not self._current() or self._clock.monotonic_ns() >= cutoff:
            raise FirstAgentMismatch()
        return self._seed

    async def close(self) -> None:
        task = self._close_task
        if task is None or (
            task.done() and (task.cancelled() or task.exception() is not None)
        ):
            task = asyncio.create_task(self._close_owned())
            self._close_task = task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.shield(task)
            raise

    async def _close_owned(self) -> None:
        await self._idle.wait()
        await self._checkout.close()


@asynccontextmanager
async def first_agent_seed(
    parent: Path,
    profile: FirstAgentProfile,
    graph: bytes,
    script: bytes,
    clock: Clock,
) -> AsyncGenerator[FirstAgentSeedOwner]:
    cutoff = clock.monotonic_ns() + FIXTURE_TIMEOUT_NS
    with ExitStack() as held:
        base = BoundCheckout.capture(parent)
        held.callback(base.close)
        root = base.create_child(parent / "first-agent")
        held.callback(root.close)
        observed = _compare(profile, graph, script, root.path, clock, cutoff)
        source = root.create_child(root.path / "repository.git")
        held.callback(source.close)

        def before_git(git: str) -> int:
            if git != observed.tools.git or not observed.current():
                raise FirstAgentMismatch()
            root.verify(root.path, cutoff, clock)
            source.verify(source.path, cutoff, clock)
            remaining = cutoff - clock.monotonic_ns()
            if remaining <= 0:
                raise FirstAgentMismatch()
            return remaining

        provider, checkout = create_seed_repository(
            root, source, clock, before_git=before_git
        )
        before_git(checkout.git)
        if provider.git_tools != observed.tools:
            raise FirstAgentMismatch()
        try:
            owner = FirstAgentSeedOwner(profile, observed, provider, checkout, clock)
        except (OSError, TimeoutExpired):
            raise FirstAgentMismatch() from None
        before_git(checkout.git)
        base.close()
        held.pop_all()
    try:
        yield owner
    finally:
        await owner.close()
