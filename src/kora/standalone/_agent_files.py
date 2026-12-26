import json
import os
import re
import stat
import sys
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from typing import Final

from kora.protocols.time import Clock
from kora.runner.installed_executable import (
    DIRECTORY_FLAGS,
    EXECUTABLE_FLAGS,
    MAX_PATH_BYTES,
    MAX_PATH_COMPONENTS,
)

MAX_MEMBERS: Final = 1024
MAX_MEMBER_SIZE: Final = 4 * 1024 * 1024
MAX_PACKAGE_SIZE: Final = 16 * 1024 * 1024
MAX_NATIVE_SIZE: Final = 32 * 1024 * 1024
CHUNK_SIZE: Final = 64 * 1024
MAX_MEMBER_NAME_BYTES: Final = 256
MAX_NAMES_SIZE: Final = 128 * 1024
MAX_MANIFEST_SIZE: Final = 256 * 1024
REQUIRED_MEMBERS: Final = frozenset(
    {
        "kora/__init__.py",
        "kora/plugins/runtime/local/runtime.py",
        "kora/plugins/runtime/local/spawn.py",
        "kora/plugins/runtime/local/supervisor.py",
        "kora/plugins/vcs/git/provider.py",
        "kora/plugins/harness/fake/adapter.py",
        "kora/testing/runner.py",
        "kora/testing/script.py",
    }
)
METADATA: Final = frozenset({"METADATA", "WHEEL", "entry_points.txt"})


class Reason(StrEnum):
    VERIFIED = "verified"
    UNCHECKED = "unchecked"
    BUSY = "busy"
    STOPPED = "stopped"
    CANCELLED = "cancelled"
    DEADLINE = "deadline"
    UNSETTLED = "unsettled"
    REFERENCE = "reference"
    LOCATION = "location"
    INTERPRETER = "interpreter"
    LIBRARY = "library"
    PACKAGE = "package"
    RELEASE = "mac_agent_release_unverified"


class InstallationRefused(RuntimeError):
    def __init__(self, reason: Reason) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, slots=True, repr=False)
class PackageMember:
    path: str
    size_bytes: int
    digest: bytes


@dataclass(frozen=True, slots=True, repr=False)
class AgentFiles:
    interpreter: str
    interpreter_sha256: bytes
    library: str
    library_sha256: bytes
    site: str
    members: tuple[PackageMember, ...]
    manifest_sha256: bytes


def _digest(value: bytes) -> bool:
    return type(value) is bytes and len(value) == 32


def _physical_path(path: str) -> tuple[str, ...]:
    if (
        type(path) is not str
        or not 1 < len(path) <= MAX_PATH_BYTES
        or not path.startswith("/")
        or "\0" in path
        or len(os.fsencode(path)) > MAX_PATH_BYTES
    ):
        raise InstallationRefused(Reason.LOCATION)
    parts = tuple(path[1:].split("/"))
    if len(parts) > MAX_PATH_COMPONENTS or any(
        part in ("", ".", "..") for part in parts
    ):
        raise InstallationRefused(Reason.LOCATION)
    return parts


def _stamp(entry: os.stat_result) -> tuple[int, ...]:
    return (
        entry.st_dev,
        entry.st_ino,
        entry.st_mode,
        entry.st_uid,
        entry.st_gid,
        entry.st_nlink,
        entry.st_size,
        entry.st_mtime_ns,
        entry.st_ctime_ns,
    )


@dataclass(slots=True)
class FileComparison:
    clock: Clock
    deadline_ns: int
    stop: threading.Event
    checked_files: int = 0
    checked_bytes: int = 0
    close_failed: bool = False

    def check(self) -> None:
        if self.stop.is_set():
            raise InstallationRefused(Reason.STOPPED)
        if self.clock.monotonic_ns() >= self.deadline_ns:
            raise InstallationRefused(Reason.DEADLINE)

    def check_reference(self, files: AgentFiles) -> None:
        if (
            not _digest(files.interpreter_sha256)
            or not _digest(files.library_sha256)
            or not _digest(files.manifest_sha256)
            or type(files.members) is not tuple
            or not 1 <= len(files.members) <= MAX_MEMBERS
        ):
            raise InstallationRefused(Reason.REFERENCE)
        manifest = sha256(b"kora.installed-artifacts/1\0[")
        previous = ""
        names = 0
        total = 0
        encoded = 2
        missing = set(REQUIRED_MEMBERS)
        metadata = set(METADATA)
        distribution: str | None = None
        seen: set[str] = set()
        for member in files.members:
            self.check()
            if type(member) is not PackageMember:
                raise InstallationRefused(Reason.REFERENCE)
            name = member.path
            if (
                type(name) is not str
                or not 1 <= len(name) <= MAX_MEMBER_NAME_BYTES
                or name <= previous
                or not re.fullmatch(r"[a-zA-Z0-9._/-]+", name)
                or type(member.size_bytes) is not int
                or not 0 <= member.size_bytes <= MAX_MEMBER_SIZE
                or not _digest(member.digest)
            ):
                raise InstallationRefused(Reason.REFERENCE)
            names += len(name)
            total += member.size_bytes
            parts = name.split("/")
            if (
                names > MAX_NAMES_SIZE
                or total > MAX_PACKAGE_SIZE
                or not 2 <= len(parts) <= 12
                or any(part in ("", ".", "..") for part in parts)
                or name.lower() in seen
            ):
                raise InstallationRefused(Reason.REFERENCE)
            seen.add(name.lower())
            if parts[0] == "kora":
                missing.discard(name)
            elif (
                len(parts) == 2
                and re.fullmatch(r"kora-[a-zA-Z0-9._]+\.dist-info", parts[0])
                and parts[1] in metadata
                and distribution in (None, parts[0])
            ):
                distribution = parts[0]
                metadata.remove(parts[1])
            else:
                raise InstallationRefused(Reason.REFERENCE)
            record = json.dumps(
                {
                    "path": name,
                    "sha256": member.digest.hex(),
                    "size_bytes": member.size_bytes,
                },
                separators=(",", ":"),
                sort_keys=True,
            ).encode("ascii")
            encoded += len(record) + int(bool(previous))
            if encoded > MAX_MANIFEST_SIZE:
                raise InstallationRefused(Reason.REFERENCE)
            if previous:
                manifest.update(b",")
            manifest.update(record)
            previous = name
        manifest.update(b"]")
        if missing or metadata or manifest.digest() != files.manifest_sha256:
            raise InstallationRefused(Reason.REFERENCE)

    def close(self, descriptor: int) -> None:
        try:
            os.close(descriptor)
        except OSError:
            self.close_failed = True
            raise InstallationRefused(Reason.UNSETTLED) from None

    @contextmanager
    def directory(
        self, parts: tuple[str, ...], parent: int | None = None
    ) -> Generator[int]:
        self.check()
        if parent is None:
            root = os.open("/", DIRECTORY_FLAGS)
            try:
                with self.directory(parts, root) as directory:
                    yield directory
            finally:
                self.close(root)
        elif not parts:
            yield parent
        else:
            name = parts[0]
            descriptor = os.open(name, DIRECTORY_FLAGS, dir_fd=parent)
            try:
                with self.directory(parts[1:], descriptor) as directory:
                    yield directory
                if not os.path.samestat(
                    os.fstat(descriptor),
                    os.stat(name, dir_fd=parent, follow_symlinks=False),
                ):
                    raise InstallationRefused(Reason.LOCATION)
            finally:
                self.close(descriptor)

    def read(
        self,
        parent: int,
        name: str,
        digest: bytes,
        reason: Reason,
        *,
        size: int | None = None,
        selected: str | None = None,
    ) -> None:
        self.check()
        entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (
            not stat.S_ISREG(entry.st_mode)
            or (size is None and not 0 < entry.st_size <= MAX_NATIVE_SIZE)
            or (size is not None and size != entry.st_size)
            or (selected is not None and not os.path.samestat(entry, os.stat(selected)))
        ):
            raise InstallationRefused(reason)
        fd = os.open(name, EXECUTABLE_FLAGS, dir_fd=parent)
        try:
            stamp = _stamp(entry)
            if _stamp(os.fstat(fd)) != stamp:
                raise InstallationRefused(reason)
            actual = sha256()
            remaining = entry.st_size
            while remaining:
                self.check()
                length = min(CHUNK_SIZE, remaining)
                chunk = os.read(fd, length)
                if len(chunk) != length:
                    raise InstallationRefused(reason)
                actual.update(chunk)
                remaining -= length
                del chunk
            self.check()
            if (
                os.read(fd, 1)
                or actual.digest() != digest
                or _stamp(os.fstat(fd)) != stamp
            ):
                raise InstallationRefused(reason)
        finally:
            self.close(fd)
        if _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != stamp or (
            selected is not None and _stamp(os.stat(selected)) != stamp
        ):
            raise InstallationRefused(reason)
        self.checked_bytes += entry.st_size
        self.checked_files += 1

    def package(self, site: int, members: tuple[PackageMember, ...]) -> None:
        for member in members:
            parts = tuple(member.path.split("/"))
            with self.directory(parts[:-1], site) as parent:
                self.read(
                    parent,
                    parts[-1],
                    member.digest,
                    Reason.PACKAGE,
                    size=member.size_bytes,
                )

    def compare_distribution(self, files: AgentFiles) -> None:
        self.check_reference(files)
        try:
            with self.directory(_physical_path(files.site)) as site:
                self.package(site, files.members)
        except UnicodeError:
            raise InstallationRefused(Reason.LOCATION) from None
        except OSError:
            raise InstallationRefused(Reason.PACKAGE) from None
        self.check()

    def compare(self, files: AgentFiles) -> None:
        self.check()
        self.check_reference(files)
        interpreter = _physical_path(files.interpreter)
        library = _physical_path(files.library)
        site = _physical_path(files.site)
        version = f"{sys.version_info.major}.{sys.version_info.minor}"
        selected_library = f"{sys.base_prefix}/lib/libpython{version}.dylib"
        selected_site = f"{sys.prefix}/lib/python{version}/site-packages"
        stage = Reason.INTERPRETER
        try:
            with self.directory(interpreter[:-1]) as parent:
                self.read(
                    parent,
                    interpreter[-1],
                    files.interpreter_sha256,
                    stage,
                    selected=sys.executable,
                )
            stage = Reason.LIBRARY
            with self.directory(library[:-1]) as parent:
                self.read(
                    parent,
                    library[-1],
                    files.library_sha256,
                    stage,
                    selected=selected_library,
                )
            stage = Reason.PACKAGE
            with self.directory(site) as descriptor:
                selected = os.fstat(descriptor)
                if selected_site not in sys.path or not os.path.samestat(
                    selected, os.stat(selected_site)
                ):
                    raise InstallationRefused(Reason.LOCATION)
                self.package(descriptor, files.members)
                if not os.path.samestat(selected, os.stat(selected_site)):
                    raise InstallationRefused(Reason.LOCATION)
        except OSError:
            raise InstallationRefused(stage) from None
        self.check()
