import stat
import threading
import zlib
from dataclasses import dataclass
from hashlib import sha256
from struct import Struct
from typing import Final

from kora.protocols.time import Clock
from kora.standalone._agent_files import (
    CHUNK_SIZE,
    MAX_MEMBER_NAME_BYTES,
    MAX_MEMBER_SIZE,
    MAX_MEMBERS,
    MAX_NAMES_SIZE,
    MAX_PACKAGE_SIZE,
    METADATA,
    AgentFiles,
    FileComparison,
    InstallationRefused,
    PackageMember,
    Reason,
)

PREPARATION_NS: Final = 10_000_000_000
EXCLUDED: Final = frozenset({"RECORD", "licenses/LICENSE"})
END: Final = Struct("<4s4H2IH")
CENTRAL: Final = Struct("<4sxBHHH4xIIIHHHH2xII")
LOCAL_SIZE: Final = 30
STORED: Final = 0
DEFLATED: Final = 8


@dataclass(frozen=True, slots=True)
class _Header:
    signature: bytes
    system: int
    version: int
    flags: int
    method: int
    crc: int
    compressed: int
    size: int
    name_length: int
    extra: int
    comment: int
    disk: int
    attributes: int
    offset: int

    def check(self, local_offset: int) -> None:
        if (
            self.signature != b"PK\x01\x02"
            or self.system != 3
            or self.version != 20
            or self.flags
            or self.method not in (STORED, DEFLATED)
            or (self.method == STORED and self.compressed != self.size)
            or self.extra
            or self.comment
            or self.disk
            or self.attributes & 0xFFFF
            or self.offset != local_offset
        ):
            raise InstallationRefused(Reason.REFERENCE)


def _directory(image: bytes) -> tuple[int, int]:
    end = len(image) - END.size
    signature, disk, first, local, count, size, offset, comment = END.unpack_from(
        image, end
    )
    if (
        signature != b"PK\x05\x06"
        or disk
        or first
        or comment
        or not 1 <= local == count <= MAX_MEMBERS + len(EXCLUDED)
        or not CENTRAL.size * count <= size <= CENTRAL.size * count + MAX_NAMES_SIZE
        or offset + size != end
    ):
        raise InstallationRefused(Reason.REFERENCE)
    return offset, count


def _contents(work: FileComparison, image: bytes, start: int, header: _Header) -> bytes:
    decoder = zlib.decompressobj(-zlib.MAX_WBITS) if header.method == DEFLATED else None
    end = start + header.compressed
    remaining = header.size
    digest = sha256()
    crc = 0
    pending = b""
    while start < end or pending or (decoder is not None and not decoder.eof):
        work.check()
        if not pending and start < end:
            pending = image[start : min(start + CHUNK_SIZE, end)]
            start += len(pending)
        if decoder is None:
            data, pending = pending, b""
        else:
            data = decoder.decompress(pending, min(remaining + 1, CHUNK_SIZE))
            if decoder.unused_data or (
                not decoder.eof
                and not data
                and len(decoder.unconsumed_tail) == len(pending)
            ):
                raise InstallationRefused(Reason.REFERENCE)
            pending = decoder.unconsumed_tail
        remaining -= len(data)
        if remaining < 0:
            raise InstallationRefused(Reason.REFERENCE)
        digest.update(data)
        crc = zlib.crc32(data, crc)
        del data
    if remaining or (decoder is not None and not decoder.eof) or crc != header.crc:
        raise InstallationRefused(Reason.REFERENCE)
    return digest.digest()


def _members(work: FileComparison, image: bytes) -> tuple[PackageMember, ...]:
    directory, count = _directory(image)
    end = len(image) - END.size
    cursor = directory
    local = 0
    total = 0
    names = 0
    selected: list[PackageMember] = []
    exclusions = set(EXCLUDED)
    distribution: str | None = None
    for _ in range(count):
        work.check()
        if cursor + CENTRAL.size > end:
            raise InstallationRefused(Reason.REFERENCE)
        header = _Header(*CENTRAL.unpack_from(image, cursor))
        name_start = cursor + CENTRAL.size
        next_entry = name_start + header.name_length
        data = local + LOCAL_SIZE + header.name_length
        following = data + header.compressed
        total += header.size
        names += header.name_length
        header.check(local)
        if (
            header.size > MAX_MEMBER_SIZE
            or total > MAX_PACKAGE_SIZE
            or not 1 <= header.name_length <= MAX_MEMBER_NAME_BYTES
            or names > MAX_NAMES_SIZE
            or next_entry > end
            or following > directory
            or image[local : local + 4] != b"PK\x03\x04"
            or image[local + 4 : local + LOCAL_SIZE] != image[cursor + 6 : cursor + 32]
            or image[local + LOCAL_SIZE : data] != image[name_start:next_entry]
        ):
            raise InstallationRefused(Reason.REFERENCE)
        path = image[name_start:next_entry].decode("ascii")
        root, _, suffix = path.partition("/")
        mode = header.attributes >> 16
        excluded = False
        if root == "kora":
            if not stat.S_ISREG(mode):
                raise InstallationRefused(Reason.REFERENCE)
        else:
            if (
                distribution not in (None, root)
                or stat.S_IFMT(mode) not in (0, stat.S_IFREG)
                or (suffix not in METADATA and suffix not in exclusions)
            ):
                raise InstallationRefused(Reason.REFERENCE)
            distribution = root
            if suffix in exclusions:
                exclusions.remove(suffix)
                excluded = True
        if not excluded and len(selected) == MAX_MEMBERS:
            raise InstallationRefused(Reason.REFERENCE)
        digest = _contents(work, image, data, header)
        if not excluded:
            selected.append(PackageMember(path, header.size, digest))
        cursor, local = next_entry, following
    if cursor != end or local != directory or exclusions:
        raise InstallationRefused(Reason.REFERENCE)
    selected.sort(key=lambda member: member.path)
    return tuple(selected)


def prepare_agent_files(
    image: bytes,
    *,
    wheel_sha256: bytes,
    manifest_sha256: bytes,
    site: str,
    interpreter: str,
    interpreter_sha256: bytes,
    library: str,
    library_sha256: bytes,
    clock: Clock,
    stop: threading.Event,
) -> AgentFiles:
    work = FileComparison(clock, clock.monotonic_ns() + PREPARATION_NS, stop)
    work.check()
    if (
        type(image) is not bytes
        or not END.size <= len(image) <= MAX_PACKAGE_SIZE
        or type(wheel_sha256) is not bytes
        or len(wheel_sha256) != 32
    ):
        raise InstallationRefused(Reason.REFERENCE)
    digest = sha256()
    for offset in range(0, len(image), CHUNK_SIZE):
        work.check()
        digest.update(image[offset : offset + CHUNK_SIZE])
    if digest.digest() != wheel_sha256:
        raise InstallationRefused(Reason.REFERENCE)
    try:
        members = _members(work, image)
    except (UnicodeDecodeError, zlib.error):
        raise InstallationRefused(Reason.REFERENCE) from None
    files = AgentFiles(
        interpreter,
        interpreter_sha256,
        library,
        library_sha256,
        site,
        members,
        manifest_sha256,
    )
    work.compare_distribution(files)
    return files
