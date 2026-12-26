import hashlib
import os
import re
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, ValidationError

from kora.ir.vcs_ref_json import JsonRefusal, decode_strict_json
from kora.protocols.boundary import BoundaryModel
from kora.protocols.time import Clock
from kora.runner.filesystem import DirectoryAnchor, DirectoryIdentity, FilesystemError

MAX_ENTRIES = 20_000
MAX_RECEIPT = 4 * 1024 * 1024
MAX_INSTALLATION = 512 * 1024 * 1024
DIRECTORY = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_DIRECTORY
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_STANDARD_ENTRY = "bridge/dist/standard_entry.js"
_MCP_ENTRY = "bridge/dist/mcp_witness_entry.js"
_MCP_PEER = "fixture/mcp_witness_peer.py"
_MAX_PATH_PARTS = 32
_PATH_CONTROL = re.compile(r"[\x00-\x1f]")
Stamp = tuple[int, int, int, int, int, int, int, int]


class InstallationRefused(ValueError):
    def __init__(self) -> None:
        super().__init__("pi_installation_refused")


class _Directory(BoundaryModel):
    path: Annotated[str, Field(min_length=1, max_length=1024)]
    kind: Literal["directory"]


class _File(BoundaryModel):
    path: Annotated[str, Field(min_length=1, max_length=1024)]
    kind: Literal["file"]
    size: Annotated[int, Field(strict=True, ge=0, le=MAX_INSTALLATION)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


_Entry = Annotated[_Directory | _File, Field(discriminator="kind")]
_Manifest: TypeAdapter[list[_Entry]] = TypeAdapter(
    Annotated[list[_Entry], Field(max_length=MAX_ENTRIES)]
)


def _stamp(metadata: os.stat_result) -> Stamp:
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


def _safe(metadata: os.stat_result, *, directory: bool) -> None:
    if (
        metadata.st_uid != os.getuid()
        or metadata.st_mode
        & (stat.S_IWGRP | stat.S_IWOTH | stat.S_ISUID | stat.S_ISGID)
        or (
            not directory
            and (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1)
        )
    ):
        raise InstallationRefused()


def _before(cutoff_ns: int, clock: Clock) -> None:
    if clock.monotonic_ns() >= cutoff_ns:
        raise InstallationRefused()


def _manifest(root: int, expected_digest: str | None) -> bytes:
    descriptor = os.open("manifest.json", FILE, dir_fd=root)
    with os.fdopen(descriptor, "rb") as source:
        metadata = os.fstat(source.fileno())
        _safe(metadata, directory=False)
        if not 0 < metadata.st_size <= MAX_RECEIPT:
            raise InstallationRefused()
        payload = source.read(MAX_RECEIPT + 1)
        if len(payload) != metadata.st_size or _stamp(os.fstat(descriptor)) != _stamp(
            metadata
        ):
            raise InstallationRefused()
    if (
        expected_digest is not None
        and hashlib.sha256(payload).hexdigest() != expected_digest
    ):
        raise InstallationRefused()
    return payload


def _entries(payload: bytes) -> dict[str, _Directory | _File]:
    decoded = decode_strict_json(payload, MAX_RECEIPT, 4)
    if isinstance(decoded, JsonRefusal):
        raise InstallationRefused()
    try:
        entries = _Manifest.validate_python(decoded)
    except ValidationError:
        raise InstallationRefused() from None
    names: dict[str, _Directory | _File] = {}
    total = 0
    for entry in entries:
        name = entry.path
        parts = name.split("/", _MAX_PATH_PARTS)
        if (
            len(parts) > _MAX_PATH_PARTS
            or "" in parts
            or "." in parts
            or ".." in parts
            or name in names
            or _PATH_CONTROL.search(name) is not None
        ):
            raise InstallationRefused()
        names[name] = entry
        if isinstance(entry, _File):
            total += entry.size
    if total > MAX_INSTALLATION:
        raise InstallationRefused()
    return names


def _verify_file(
    descriptor: int, entry: _File, stamp: Stamp, cutoff_ns: int, clock: Clock
) -> None:
    checksum = hashlib.sha256()
    remaining = entry.size
    while remaining:
        _before(cutoff_ns, clock)
        chunk = os.read(descriptor, min(256 * 1024, remaining))
        if not chunk:
            raise InstallationRefused()
        remaining -= len(chunk)
        checksum.update(chunk)
    if (
        os.read(descriptor, 1)
        or _stamp(os.fstat(descriptor)) != stamp
        or checksum.hexdigest() != entry.sha256
    ):
        raise InstallationRefused()


def _recheck_file(
    directory: int, filename: str, entry: _File, expected: Stamp | None
) -> None:
    metadata = os.stat(filename, dir_fd=directory, follow_symlinks=False)
    _safe(metadata, directory=False)
    if _stamp(metadata) != expected or metadata.st_size != entry.size:
        raise InstallationRefused()


def _walk(
    directory: int,
    prefix: str,
    remaining: dict[str, _Directory | _File],
    stamps: dict[str, Stamp],
    cutoff_ns: int,
    clock: Clock,
    *,
    recheck: bool,
) -> None:
    with os.scandir(directory) as children:
        for child in children:
            _before(cutoff_ns, clock)
            name = prefix + child.name
            expected = remaining.pop(name, None)
            if expected is None:
                raise InstallationRefused()
            if recheck and isinstance(expected, _File):
                _recheck_file(directory, child.name, expected, stamps.get(name))
                continue
            is_directory = isinstance(expected, _Directory)
            descriptor = os.open(
                child.name, DIRECTORY if is_directory else FILE, dir_fd=directory
            )
            try:
                metadata = os.fstat(descriptor)
                _safe(metadata, directory=is_directory)
                stamp = _stamp(metadata)
                if recheck and stamps.get(name) != stamp:
                    raise InstallationRefused()
                if isinstance(expected, _Directory):
                    _walk(
                        descriptor,
                        name + "/",
                        remaining,
                        stamps,
                        cutoff_ns,
                        clock,
                        recheck=recheck,
                    )
                elif metadata.st_size != expected.size:
                    raise InstallationRefused()
                else:
                    _verify_file(descriptor, expected, stamp, cutoff_ns, clock)
                if (
                    _stamp(os.stat(child.name, dir_fd=directory, follow_symlinks=False))
                    != stamp
                ):
                    raise InstallationRefused()
                if not recheck:
                    stamps[name] = stamp
            finally:
                os.close(descriptor)


@dataclass(frozen=True, repr=False)
class PiInstallation:
    root: Path
    stamp: Stamp
    installed_stamp: Stamp
    entries: dict[str, _Directory | _File]
    stamps: dict[str, Stamp]
    witness_digest: str | None
    manifest_digest: str | None
    placement: tuple[DirectoryIdentity, ...] | None = None

    def require_file(self, path: str, digest: str) -> None:
        member = self.entries.get(path)
        if not isinstance(member, _File) or member.sha256 != digest:
            raise InstallationRefused()

    @property
    def node(self) -> Path:
        return self.root / "installed/node"

    @property
    def bridge(self) -> Path:
        entry = _STANDARD_ENTRY if self.witness_digest is None else _MCP_ENTRY
        return self.root / "installed" / entry

    def recheck(self, cutoff_ns: int, clock: Clock) -> None:
        _verify(
            self.root, cutoff_ns, clock, self.witness_digest, self.manifest_digest, self
        )

    def recheck_mcp_peer(self, cutoff_ns: int, clock: Clock) -> Path:
        if self.witness_digest is None:
            raise InstallationRefused()
        try:
            with ExitStack() as owners:
                _before(cutoff_ns, clock)
                root = DirectoryAnchor.open_path(self.root)
                owners.callback(root.close)
                if _stamp(os.fstat(root.descriptor)) != self.stamp:
                    raise InstallationRefused()
                installed = os.open("installed", DIRECTORY, dir_fd=root.descriptor)
                owners.callback(os.close, installed)
                fixture = os.open("fixture", DIRECTORY, dir_fd=installed)
                owners.callback(os.close, fixture)
                name = "mcp_witness_peer.py"
                peer = os.open(name, FILE, dir_fd=fixture)
                owners.callback(os.close, peer)
                entry = self.entries.get(_MCP_PEER)
                stamp = _stamp(os.fstat(peer))
                if not isinstance(entry, _File) or stamp != self.stamps[_MCP_PEER]:
                    raise InstallationRefused()
                _verify_file(peer, entry, stamp, cutoff_ns, clock)
                if (
                    _stamp(os.stat(name, dir_fd=fixture, follow_symlinks=False))
                    != stamp
                    or _stamp(os.fstat(fixture)) != self.stamps["fixture"]
                    or _stamp(
                        os.stat("fixture", dir_fd=installed, follow_symlinks=False)
                    )
                    != self.stamps["fixture"]
                    or _stamp(os.fstat(installed)) != self.installed_stamp
                    or _stamp(
                        os.stat(
                            "installed", dir_fd=root.descriptor, follow_symlinks=False
                        )
                    )
                    != self.installed_stamp
                    or _stamp(self.root.stat(follow_symlinks=False)) != self.stamp
                ):
                    raise InstallationRefused()
                _before(cutoff_ns, clock)
                return self.root / "installed" / _MCP_PEER
        except (OSError, FilesystemError, ValueError):
            raise InstallationRefused() from None


def verify_pi_installation(
    root: Path,
    cutoff_ns: int,
    clock: Clock,
    *,
    expected_digest: str | None = None,
    expected_directory: DirectoryIdentity | None = None,
    stable_placement: bool = False,
) -> PiInstallation:
    if (
        expected_digest is not None
        and re.fullmatch(r"[0-9a-f]{64}", expected_digest) is None
    ):
        raise InstallationRefused()
    return _verify(
        root,
        cutoff_ns,
        clock,
        None,
        expected_digest,
        None,
        expected_directory=expected_directory,
        stable_placement=stable_placement,
    )


def verify_mcp_witness_installation(
    root: Path, expected_digest: str, cutoff_ns: int, clock: Clock
) -> PiInstallation:
    if re.fullmatch(r"[0-9a-f]{64}", expected_digest) is None:
        raise InstallationRefused()
    return _verify(root, cutoff_ns, clock, expected_digest, expected_digest, None)


def _verify(
    root: Path,
    cutoff_ns: int,
    clock: Clock,
    witness_digest: str | None,
    manifest_digest: str | None,
    previous: PiInstallation | None,
    *,
    expected_directory: DirectoryIdentity | None = None,
    stable_placement: bool = False,
) -> PiInstallation:
    anchor: DirectoryAnchor | None = None
    try:
        _before(cutoff_ns, clock)
        if previous is not None:
            stable_placement = previous.placement is not None
        anchor = DirectoryAnchor.open_path(root, stable_placement=stable_placement)
        placement = anchor.ancestors if stable_placement else None
        if expected_directory is not None and anchor.identity != expected_directory:
            raise InstallationRefused()
        stamp = _stamp(os.fstat(anchor.descriptor))
        if previous is not None and (
            stamp != previous.stamp or placement != previous.placement
        ):
            raise InstallationRefused()
        for parent in (root / "installed", root, *root.parents):
            if os.path.lexists(parent / "node_modules"):
                raise InstallationRefused()
        payload = (
            _manifest(anchor.descriptor, manifest_digest)
            if previous is None or manifest_digest is not None
            else b""
        )
        captured = _entries(payload) if previous is None else previous.entries
        required = ("node", "bridge/dist/bridge.js") + (
            (_STANDARD_ENTRY,) if witness_digest is None else (_MCP_ENTRY, _MCP_PEER)
        )
        excluded = (
            (_MCP_ENTRY, _MCP_PEER) if witness_digest is None else (_STANDARD_ENTRY,)
        )
        if any(not isinstance(captured.get(name), _File) for name in required) or any(
            name in captured for name in excluded
        ):
            raise InstallationRefused()
        remaining = captured.copy()
        stamps: dict[str, Stamp] = {} if previous is None else previous.stamps
        descriptor = os.open("installed", DIRECTORY, dir_fd=anchor.descriptor)
        try:
            metadata = os.fstat(descriptor)
            _safe(metadata, directory=True)
            installed = _stamp(metadata)
            _walk(
                descriptor,
                "",
                remaining,
                stamps,
                cutoff_ns,
                clock,
                recheck=previous is not None,
            )
            if (
                (previous is not None and installed != previous.installed_stamp)
                or remaining
                or _stamp(
                    os.stat(
                        "installed", dir_fd=anchor.descriptor, follow_symlinks=False
                    )
                )
                != installed
            ):
                raise InstallationRefused()
        finally:
            os.close(descriptor)
        if (
            _stamp(root.stat(follow_symlinks=False)) != stamp
            or not stamps["node"][2] & stat.S_IXUSR
        ):
            raise InstallationRefused()
        if placement is not None:
            confirmed = DirectoryAnchor.open_path(root, stable_placement=True)
            try:
                if confirmed.ancestors != placement:
                    raise InstallationRefused()
            finally:
                confirmed.close()
        _before(cutoff_ns, clock)
        if previous is not None:
            return previous
        return PiInstallation(
            root,
            stamp,
            installed,
            captured,
            stamps,
            witness_digest,
            manifest_digest,
            placement,
        )
    except (OSError, FilesystemError, ValueError):
        raise InstallationRefused() from None
    finally:
        if anchor is not None:
            anchor.close()
