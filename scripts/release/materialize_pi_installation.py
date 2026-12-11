import argparse
import fcntl
import hashlib
import os
import platform
import re
import secrets
import select
import signal
import socket
import stat
import sys
from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from struct import Struct
from typing import BinaryIO, Never, cast
from zlib import crc32

from kora.observability import (
    CATALOG,
    EventSpec,
    FieldKind,
    Level,
    LoggingConfigurationError,
    configure_process,
    read_logging_settings,
)
from kora.plugins.harness.pi.installation import (
    DIRECTORY,
    FILE,
    MAX_ENTRIES,
    MAX_INSTALLATION,
    MAX_RECEIPT,
    InstallationRefused,
    verify_pi_installation,
)
from kora.plugins.runtime.local.spool import require_spool_volume
from kora.protocols.time import SystemClock
from kora.runner.filesystem import (
    DirectoryAnchor,
    FilesystemError,
    open_local_directory,
    open_private_directory,
    require_local_filesystem,
)

CHUNK = 256 * 1024
MAX_CONTAINER = MAX_INSTALLATION + MAX_RECEIPT + 64 * 1024 * 1024
MAX_INDEX = 32 * 1024 * 1024
MAX_MEMBERS = MAX_ENTRIES + 2
MAX_NAME = 1035
UTF8_NAME = 1 << 11
END = Struct("<4s4H2IH")
CENTRAL = Struct("<4s2x3H4x3I4H2x2I")
LOCAL = Struct("<4s3H4x3I2H")
PLATFORMS = {("linux", "x86_64"): "linux-x64", ("darwin", "arm64"): "darwin-arm64"}
COMPONENT = CATALOG.register_component("release.pi_materialization")
COMPLETED = CATALOG.register(
    EventSpec(COMPONENT + ".completed", COMPONENT, Level.INFO, "Pi kit verified", {})
)
REFUSED = CATALOG.register(
    EventSpec(
        COMPONENT + ".refused",
        COMPONENT,
        Level.WARNING,
        "Pi kit materialization refused",
        {"reason": FieldKind.STRING},
    )
)


class OutputFailure(Exception):
    pass


class Refused(Exception):
    pass


class CleanupFailure(Refused):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise Refused("arguments")


@dataclass(frozen=True)
class Selection:
    archive: Path
    directory: Path
    archive_digest: str
    manifest_digest: str


def parse_arguments() -> Selection:
    parser = Parser(allow_abbrev=False)
    for option in (
        "archive",
        "platform",
        "archive-sha256",
        "manifest-sha256",
        "destination-parent",
    ):
        parser.add_argument("--" + option, required=True)
    parsed = parser.parse_args()
    if PLATFORMS.get((sys.platform, platform.machine())) != cast(str, parsed.platform):
        raise Refused("platform")
    archive_digest = cast(str, parsed.archive_sha256)
    manifest_digest = cast(str, parsed.manifest_sha256)
    if any(
        re.fullmatch(r"[a-f0-9]{64}", digest) is None
        for digest in (archive_digest, manifest_digest)
    ):
        raise Refused("arguments")
    return Selection(
        Path(cast(str, parsed.archive)),
        Path(cast(str, parsed.destination_parent)).absolute(),
        archive_digest,
        manifest_digest,
    )


class Stop:
    requested: bool = False

    def request(self, *_: object) -> None:
        self.requested = True


def stamp(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_uid,
        metadata.st_nlink,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


class Archive:
    def __init__(self, source: BinaryIO, stop: Stop) -> None:
        metadata = os.fstat(source.fileno())
        self.size = metadata.st_size
        if (
            not stat.S_ISREG(metadata.st_mode)
            or not END.size <= self.size <= MAX_CONTAINER
        ):
            raise Refused("archive")
        self.source = source
        self.original = stamp(metadata)
        self.stop = stop

    def check(self) -> None:
        if stamp(os.fstat(self.source.fileno())) != self.original:
            raise Refused("archive_changed")
        if self.stop.requested:
            raise Refused("stopped")

    def read(self, offset: int, size: int) -> bytes:
        self.source.seek(offset)
        data = self.source.read(size)
        self.check()
        if len(data) != size:
            raise Refused("archive")
        return data

    def authenticate(self, expected: str) -> None:
        digest = hashlib.sha256()
        for start in range(0, self.size, CHUNK):
            digest.update(self.read(start, min(CHUNK, self.size - start)))
        if self.source.read(1) or digest.hexdigest() != expected:
            raise Refused("archive_digest")


@dataclass(frozen=True)
class Member:
    path: PurePosixPath
    mode: int
    directory: bool
    start: int
    size: int
    crc: int


def members(archive: Archive) -> Iterator[Member]:
    footer = archive.size - END.size
    signature, disk, first, local, count, size, index, comment = END.unpack(
        archive.read(footer, END.size)
    )
    if (
        signature != b"PK\x05\x06"
        or disk
        or first
        or local != count
        or comment
        or not 2 <= count <= MAX_MEMBERS
        or not 0 < size <= MAX_INDEX
        or index + size != footer
    ):
        raise Refused("archive")
    central, offset = index, 0
    for _ in range(count):
        member, central = read_member(archive, central, offset, index, footer)
        offset = member.start + member.size
        yield member
    if offset != index or central != footer:
        raise Refused("archive")


def read_member(
    archive: Archive, cursor: int, offset: int, index: int, footer: int
) -> tuple[Member, int]:
    if cursor + CENTRAL.size > footer or offset + LOCAL.size > index:
        raise Refused("archive")
    fields = CENTRAL.unpack(archive.read(cursor, CENTRAL.size))
    signature, version, flags, method, crc, stored, size = fields[:7]
    names, extra, comment, disk, attributes, start = fields[7:]
    name_at = cursor + CENTRAL.size
    next_cursor = name_at + names
    content_at = offset + LOCAL.size + names
    if (
        signature != b"PK\x01\x02"
        or extra
        or comment
        or disk
        or version > 20
        or method != 0
        or flags & ~UTF8_NAME
        or stored != size
        or start != offset
        or not 0 < names <= MAX_NAME
        or next_cursor > footer
        or content_at + size > index
    ):
        raise Refused("member")
    name = archive.read(name_at, names)
    local = LOCAL.unpack(archive.read(offset, LOCAL.size))
    if (
        local[0] != b"PK\x03\x04"
        or local[1:4] != (version, flags, method)
        or local[4:] != (crc, stored, size, names, 0)
        or archive.read(offset + LOCAL.size, names) != name
    ):
        raise Refused("member")
    spelling = name.decode("utf-8" if flags else "ascii")
    path = PurePosixPath(spelling)
    mode = attributes >> 16
    directory = stat.S_ISDIR(mode)
    if (
        spelling != path.as_posix() + ("/" if directory else "")
        or path.is_absolute()
        or ".." in path.parts
        or len(path.parts) > 33
        or any(not part.isprintable() or "\\" in part for part in path.parts)
        or not (directory or stat.S_ISREG(mode))
        or mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
        or (directory and (size or crc))
    ):
        raise Refused("member")
    return Member(path, mode, directory, content_at, size, crc), next_cursor


Identity = tuple[int, int, int]


def identity(metadata: os.stat_result) -> Identity:
    return metadata.st_dev, metadata.st_ino, stat.S_IFMT(metadata.st_mode)


def require_empty(descriptor: int) -> None:
    with os.scandir(descriptor) as entries:
        if next(entries, None) is not None:
            raise Refused("placement")


@dataclass
class OutputTree:
    parent: DirectoryAnchor
    root: DirectoryAnchor
    entries: dict[PurePosixPath, Identity] = field(
        default_factory=dict[PurePosixPath, Identity]
    )

    def check_root(self) -> None:
        owned = self.root.identity
        actual = os.stat(
            owned.name, dir_fd=self.parent.descriptor, follow_symlinks=False
        )
        if identity(actual) != (owned.device, owned.inode, stat.S_IFDIR):
            raise Refused("placement")

    def record(self, path: PurePosixPath, descriptor: int) -> None:
        owned = identity(os.fstat(descriptor))
        if owned[0] != self.root.identity.device:
            raise Refused("placement")
        self.entries[path] = owned

    @contextmanager
    def below(self, parent: PurePosixPath) -> Generator[int]:
        self.check_root()
        directory = os.dup(self.root.descriptor)
        try:
            path = PurePosixPath()
            for part in parent.parts:
                path /= part
                following = os.open(part, DIRECTORY, dir_fd=directory)
                os.close(directory)
                directory = following
                if identity(os.fstat(directory)) != self.entries.get(path):
                    raise Refused("placement")
            yield directory
        finally:
            os.close(directory)

    def add_directory(self, path: PurePosixPath, parent: int) -> None:
        os.mkdir(path.name, 0o700, dir_fd=parent)
        descriptor = os.open(path.name, DIRECTORY, dir_fd=parent)
        try:
            require_empty(descriptor)
            self.record(path, descriptor)
        finally:
            os.close(descriptor)

    def remove(self) -> None:
        for path, owned in reversed(self.entries.items()):
            with self.below(path.parent) as parent:
                actual = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if identity(actual) != owned:
                    raise Refused("placement")
                operation = os.rmdir if stat.S_ISDIR(actual.st_mode) else os.unlink
                operation(path.name, dir_fd=parent)
        self.check_root()
        os.rmdir(self.root.identity.name, dir_fd=self.parent.descriptor)


def unpack(tree: OutputTree, archive: Archive) -> None:
    total = 0
    for member in members(archive):
        path = member.path
        manifest = path.parts == ("manifest.json",) and not member.directory
        installed = path.parts[:1] == ("installed",)
        if not (manifest or installed) or (
            manifest and not 0 < member.size <= MAX_RECEIPT
        ):
            raise Refused("member")
        if installed:
            total += member.size
            if total > MAX_INSTALLATION:
                raise Refused("capacity")
        with tree.below(path.parent) as directory:
            if member.directory:
                tree.add_directory(path, directory)
            else:
                extract(archive, member, tree, directory)


def extract(archive: Archive, member: Member, tree: OutputTree, directory: int) -> None:
    mode = 0o600 | (member.mode & stat.S_IXUSR)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(member.path.name, flags, mode, dir_fd=directory)
    checksum = 0
    with os.fdopen(descriptor, "wb") as target:
        tree.record(member.path, target.fileno())
        for start in range(0, member.size, CHUNK):
            block = archive.read(member.start + start, min(CHUNK, member.size - start))
            checksum = crc32(block, checksum)
            target.write(block)
    if checksum != member.crc:
        raise Refused("member_crc")


def check_writable(disconnected: int) -> None:
    poller = select.poll()
    poller.register(1, select.POLLOUT)
    ready = poller.poll(0)
    if not ready or ready[0][1] & select.POLLNVAL:
        raise OutputFailure
    events = ready[0][1]
    if events & disconnected:
        raise BrokenPipeError
    if events & select.POLLERR or not events & select.POLLOUT:
        raise OutputFailure


def check_unix_stream() -> None:
    output = socket.socket(fileno=1)
    try:
        if output.family == socket.AF_UNIX and output.type == socket.SOCK_STREAM:
            output.send(b"", socket.MSG_DONTWAIT)
            check_writable(select.POLLHUP)
    finally:
        output.detach()


def check_output(response: bytes) -> None:
    try:
        if fcntl.fcntl(1, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
            raise OutputFailure
        mode = os.fstat(1).st_mode
        if stat.S_ISFIFO(mode):
            if len(response) > os.fpathconf(1, "PC_PIPE_BUF"):
                raise OutputFailure
            check_writable(select.POLLERR | select.POLLHUP)
        elif stat.S_ISSOCK(mode):
            check_unix_stream()
    except BrokenPipeError:
        raise
    except OSError as error:
        raise OutputFailure from error


def write_once(descriptor: int, response: bytes, stop: Stop | None = None) -> None:
    blocking = os.get_blocking(descriptor)
    os.set_blocking(descriptor, False)
    try:
        if stop is not None and stop.requested:
            raise Refused("stopped")
        if os.write(descriptor, response) != len(response):
            raise OSError("incomplete diagnostic or result write")
    finally:
        os.set_blocking(descriptor, blocking)


def publish(response: bytes, stop: Stop) -> None:
    try:
        write_once(1, response, stop)
    except BrokenPipeError:
        raise
    except OSError as error:
        raise OutputFailure from error


def clean_up(tree: OutputTree, failure: BaseException | None) -> None:
    try:
        tree.remove()
    except (OSError, FilesystemError, Refused):
        if isinstance(failure, BrokenPipeError):
            raise BrokenPipeError from None
        if isinstance(failure, OutputFailure):
            raise OutputFailure from CleanupFailure("cleanup")
        raise CleanupFailure("cleanup") from None


def materialize(selection: Selection, stop: Stop) -> None:
    name = "kora-pi-" + secrets.token_hex(16)
    output = selection.directory / name
    response = os.fsencode(output) + b"\n"
    check_output(response)
    with ExitStack() as owners:
        source = owners.enter_context(os.fdopen(os.open(selection.archive, FILE), "rb"))
        require_local_filesystem(source.fileno())
        archive = Archive(source, stop)
        archive.authenticate(selection.archive_digest)
        parent = open_local_directory(selection.directory)
        owners.callback(parent.close)
        require_spool_volume(parent)
        os.mkdir(name, 0o700, dir_fd=parent.descriptor)
        try:
            root = open_private_directory(parent, name)
        except (OSError, FilesystemError):
            raise Refused("cleanup") from None
        owners.callback(root.close)
        tree = OutputTree(parent, root)
        complete = False
        try:
            require_empty(root.descriptor)
            require_spool_volume(root)
            unpack(tree, archive)
            clock = SystemClock()
            verified = verify_pi_installation(
                output,
                clock.monotonic_ns() + 15_000_000_000,
                clock,
                expected_digest=selection.manifest_digest,
                expected_directory=root.identity,
            )
            for entry, observed in verified.stamps.items():
                member = PurePosixPath("installed", entry)
                if (
                    observed[0],
                    observed[1],
                    stat.S_IFMT(observed[2]),
                ) != tree.entries.get(member):
                    raise Refused("placement")
            expected = {"installed", "manifest.json"}
            with os.scandir(root.descriptor) as entries:
                for entry in entries:
                    if identity(entry.stat(follow_symlinks=False)) != tree.entries.get(
                        PurePosixPath(entry.name)
                    ):
                        raise Refused("placement")
                    expected.discard(entry.name)
            if expected:
                raise Refused("placement")
            tree.check_root()
            archive.check()
            publish(response, stop)
            complete = True
        finally:
            if not complete:
                clean_up(tree, sys.exception())


def main() -> int:
    stop = Stop()
    os.umask(0o077)
    signal.signal(signal.SIGINT, stop.request)
    signal.signal(signal.SIGTERM, stop.request)
    try:
        logging = read_logging_settings(os.environ, CATALOG.components())
    except LoggingConfigurationError as error:
        try:
            write_once(2, f"kora: invalid logging configuration: {error}\n".encode())
        except OSError:
            return 78
        return 78
    if sys.stdout is None:
        return 1
    failed = CATALOG.register(
        EventSpec(
            "process.failed",
            COMPONENT,
            Level.CRITICAL,
            "the process stopped on an unhandled error",
            {"exception": FieldKind.EXCEPTION, "exit_code": FieldKind.INTEGER},
        )
    )
    diagnostics = configure_process(
        COMPONENT, logging, secrets.token_hex(16), lambda: datetime.now(UTC)
    )
    logger = diagnostics.logger(COMPONENT)
    try:
        materialize(parse_arguments(), stop)
    except BrokenPipeError:
        return 1
    except OutputFailure as error:
        logger.emit(failed, exception=error, exit_code=70)
        return 70
    except Refused as failure:
        if str(failure) == "stopped":
            return 130
        logger.emit(REFUSED, reason=str(failure))
    except InstallationRefused:
        logger.emit(REFUSED, reason="inventory")
    except (OSError, FilesystemError, UnicodeError):
        logger.emit(REFUSED, reason="invalid_input")
    else:
        logger.emit(COMPLETED)
        return 0
    finally:
        diagnostics.shutdown()
    return 1


if __name__ == "__main__":
    sys.exit(main())
