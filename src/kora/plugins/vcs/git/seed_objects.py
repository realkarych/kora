import errno
import fcntl
import hashlib
import os
import re
import stat
import sys
import zlib
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

TRANSFER_LIMIT: Final = 65_536
HEADER_LIMIT: Final = 128
PIN_LIMIT: Final = 16_384
OBJECT_TYPES: Final = ("commit", "tree", "blob", "blob")
SEED_TEXT: Final = b"testing composition\n"
DECOY_SCRIPT: Final = (
    b'{"end":"cli_exit_without_result","on_interrupt":"ignore","steps":[]}'
)
FILES: Final = (("seed.txt", SEED_TEXT), ("script.json", DECOY_SCRIPT))
DIRECTORY: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
REGULAR: Final = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW


def require(valid: bool) -> None:
    if not valid:
        raise ValueError("invalid seed")


def check_ids(object_format: str, ids: tuple[str, ...]) -> None:
    width = {"sha1": 40, "sha256": 64}.get(object_format)
    require(width is not None and len(ids) == len(set(ids)) == len(OBJECT_TYPES))
    for oid in ids:
        require(len(oid) == width and re.fullmatch("[0-9a-f]+", oid) is not None)


def check_seed(
    object_format: str, ids: tuple[str, ...], objects: tuple[bytes, ...]
) -> None:
    for oid, kind, body in zip(ids, OBJECT_TYPES, objects, strict=True):
        header = f"{kind} {len(body)}\0".encode("ascii")
        observed = hashlib.new(object_format, header + body, usedforsecurity=False)
        require(observed.hexdigest() == oid)
    commit, tree, text, script = objects
    _, tree_id, text_id, script_id = ids
    headers, _, message = commit.partition(b"\n\n")
    lines = headers.split(b"\n")
    require(
        text == SEED_TEXT
        and script == DECOY_SCRIPT
        and tree
        == (
            b"100644 script.json\0"
            + bytes.fromhex(script_id)
            + b"100644 seed.txt\0"
            + bytes.fromhex(text_id)
        )
        and len(lines) == 3
        and lines[0] == f"tree {tree_id}".encode("ascii")
        and lines[1].startswith(b"author kora <kora@example.invalid> ")
        and lines[2].startswith(b"committer kora <kora@example.invalid> ")
        and message == b"Seed testing repository\n"
    )


def directory_id(device: int, inode: int, uid: int) -> str:
    return f"{device}:{inode}:{uid}"


def stamp(metadata: os.stat_result) -> str:
    uid = metadata.st_uid
    key = directory_id(metadata.st_dev, metadata.st_ino, uid)
    if stat.S_ISDIR(metadata.st_mode):
        require(uid in (0, os.getuid()))
        return key
    require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1)
    require(uid == os.getuid())
    return f"{key}:{metadata.st_size}:{metadata.st_mtime_ns}:{metadata.st_ctime_ns}"


@dataclass(frozen=True)
class SeedPins:
    source: Path
    object_format: str
    ids: tuple[str, ...]
    stamps: tuple[str, ...]

    def encode(self) -> bytes:
        fields = (os.fsencode(self.source).hex(), self.object_format, *self.ids)
        data = "\n".join((*fields, *self.stamps)).encode("ascii")
        require(len(data) <= PIN_LIMIT)
        return data

    @classmethod
    def decode(cls, data: bytes) -> "SeedPins":
        require(len(data) <= PIN_LIMIT)
        path, fmt, *records = data.decode("ascii").split("\n")
        source = Path(os.fsdecode(bytes.fromhex(path)))
        ids = tuple(records[:4])
        check_ids(fmt, ids)
        pins = cls(source, fmt, ids, tuple(records[4:]))
        require(pins.encode() == data)
        return pins


def absent(parent: int, name: str) -> None:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError("unexpected entry")


def plain_store(repo: int, info: int, pack: int) -> None:
    absent(repo, "commondir")
    absent(info, "alternates")
    absent(info, "http-alternates")
    with os.scandir(pack) as entries:
        require(next(entries, None) is None)


def read_file(fd: int, limit: int) -> bytes:
    size = os.fstat(fd).st_size
    require(0 < size <= limit)
    body = os.pread(fd, size, 0)
    require(len(body) == size and os.fstat(fd).st_size == size)
    return body


class OpenSource:
    def __init__(
        self,
        held: ExitStack,
        source: Path,
        ids: tuple[str, ...],
        expected: tuple[str, ...],
    ) -> None:
        require(source.anchor == "/" and ".." not in source.parts)
        require(3 <= len(source.parts) <= 65 and source.name == "repository.git")
        self.entries: list[tuple[int, str, int, str]] = []
        self._held = held
        self._expected = expected
        parent = os.open("/", DIRECTORY)
        held.callback(os.close, parent)
        for name in source.parts[1:-2]:
            parent = self._open(parent, name)
        self.root = self._open(parent, source.parent.name)
        self.repo = parent = self._open(self.root, source.name)
        device = os.fstat(parent).st_dev
        self.config = self._open(parent, "config", regular=True)
        self.objects = objects = self._open(parent, "objects")
        self.info = self._open(objects, "info")
        self.pack = self._open(objects, "pack")
        self.files = tuple(
            self._open(self._open(objects, oid[:2]), oid[2:], regular=True)
            for oid in ids
        )
        for _, _, fd, _ in self.entries[len(source.parts) - 1 :]:
            metadata = os.fstat(fd)
            require(metadata.st_dev == device and metadata.st_uid == os.getuid())

    def _open(self, parent: int, name: str, *, regular: bool = False) -> int:
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
        require(
            stat.S_ISREG(before.st_mode) if regular else stat.S_ISDIR(before.st_mode)
        )
        observed = stamp(before)
        index = len(self.entries)
        if index < len(self._expected):
            require(observed == self._expected[index])
        fd = os.open(name, REGULAR if regular else DIRECTORY, dir_fd=parent)
        self._held.callback(os.close, fd)
        require(stamp(os.fstat(fd)) == observed)
        self.entries.append((parent, name, fd, observed))
        return fd

    def stamps(self) -> tuple[str, ...]:
        return tuple(item[3] for item in self.entries)

    def verify(self) -> None:
        for parent, name, fd, expected in self.entries:
            require(stamp(os.fstat(fd)) == expected)
            require(
                stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) == expected
            )
        for fd in (self.root, self.repo):
            require(stat.S_IMODE(os.fstat(fd).st_mode) == 0o700)
        plain_store(self.repo, self.info, self.pack)

    def check_open(self) -> None:
        self.verify()
        try:
            fcntl.flock(self.config, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as error:
            require(error.errno == errno.EWOULDBLOCK)
            return
        raise ValueError("seed closed")


def decode_objects(pins: SeedPins, files: tuple[int, ...]) -> tuple[bytes, ...]:
    remaining = TRANSFER_LIMIT
    stored = TRANSFER_LIMIT
    bodies: list[bytes] = []
    for oid, kind, fd in zip(pins.ids, OBJECT_TYPES, files, strict=True):
        compressed = read_file(fd, stored)
        stored -= len(compressed)
        stream = zlib.decompressobj()
        data = stream.decompress(compressed, remaining + 1)
        require(stream.eof and not stream.unused_data and not stream.unconsumed_tail)
        header, separator, body = data.partition(b"\0")
        require(separator == b"\0" and header == f"{kind} {len(body)}".encode("ascii"))
        header_size = len(oid) + len(header) + 2
        remaining -= header_size + len(body) + 1
        require(header_size <= HEADER_LIMIT and remaining >= 0)
        bodies.append(body)
    result = tuple(bodies)
    check_seed(pins.object_format, pins.ids, result)
    return result


@contextmanager
def candidate_entry(parent: int, name: str, *, regular: bool = False) -> Generator[int]:
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    require(stat.S_ISREG(before.st_mode) if regular else stat.S_ISDIR(before.st_mode))
    fd = os.open(name, REGULAR if regular else DIRECTORY, dir_fd=parent)
    try:
        metadata = os.fstat(fd)
        require(metadata.st_uid == os.getuid())
        require(metadata.st_dev == os.fstat(parent).st_dev)
        original = stamp(before)
        require(stamp(metadata) == original)
        yield fd
        require(original == stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)))
    finally:
        os.close(fd)


def materialize(objects: int, pins: SeedPins, bodies: tuple[bytes, ...]) -> None:
    created: set[str] = set()
    for oid, kind, body in zip(pins.ids, OBJECT_TYPES, bodies, strict=True):
        if oid[:2] not in created:
            os.mkdir(oid[:2], 0o700, dir_fd=objects)
            created.add(oid[:2])
        with candidate_entry(objects, oid[:2]) as fanout:
            data = zlib.compress(f"{kind} {len(body)}\0".encode("ascii") + body)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(oid[2:], flags, 0o444, dir_fd=fanout)
            try:
                require(os.write(fd, data) == len(data))
            finally:
                os.close(fd)


def exact_file(parent: int, name: str, expected: bytes) -> None:
    with candidate_entry(parent, name, regular=True) as fd:
        require(not os.fstat(fd).st_mode & 0o111)
        require(read_file(fd, len(expected)) == expected)


def verify_candidate(root: int, repo: int, objects: int, pins: SeedPins) -> None:
    with os.scandir(root) as entries:
        names = {".git", "seed.txt", "script.json"}
        for entry in entries:
            require(entry.name in names)
            names.remove(entry.name)
        require(not names)
    exact_file(repo, "HEAD", b"ref: refs/heads/kora-attempt\n")
    with candidate_entry(repo, "refs") as refs, candidate_entry(refs, "heads") as heads:
        exact_file(heads, "kora-attempt", pins.ids[0].encode("ascii") + b"\n")
    for name, expected in FILES:
        exact_file(root, name, expected)
    with ExitStack() as held:
        files: list[int] = []
        for oid in pins.ids:
            fanout = held.enter_context(candidate_entry(objects, oid[:2]))
            files.append(
                held.enter_context(candidate_entry(fanout, oid[2:], regular=True))
            )
        decode_objects(pins, tuple(files))


@contextmanager
def original_source(pins: SeedPins) -> Generator[OpenSource]:
    require(len(pins.stamps) == len(pins.source.parts) - 1 + 4 + 2 * len(pins.ids))
    with ExitStack() as held:
        source = OpenSource(held, pins.source, pins.ids, pins.stamps)
        require(source.stamps() == pins.stamps)
        source.check_open()
        yield source
        source.check_open()


def run(mode: str, pins: SeedPins) -> None:
    require(mode in ("copy", "verify"))
    with original_source(pins) as source, ExitStack() as held:
        root = os.open(".", DIRECTORY)
        held.callback(os.close, root)
        with (
            candidate_entry(root, ".git") as repo,
            candidate_entry(repo, "objects") as objects,
            candidate_entry(objects, "info") as info,
            candidate_entry(objects, "pack") as pack,
        ):
            plain_store(repo, info, pack)
            if mode == "copy":
                bodies = decode_objects(pins, source.files)
                source.check_open()
                materialize(objects, pins, bodies)
            else:
                verify_candidate(root, repo, objects, pins)


def main() -> int:
    try:
        _, flag, _, mode = sys.argv
        require(flag == "--git")
        run(mode, SeedPins.decode(sys.stdin.buffer.read(PIN_LIMIT + 1)))
    except (OSError, ValueError, zlib.error):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
