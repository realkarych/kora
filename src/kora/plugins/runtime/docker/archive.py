import base64
import json
import re
import tarfile
from typing import Final, cast

from kora.ir.agent_session_validation import MAX_LOGICAL_BYTES
from kora.ir.json import MAX_CANONICAL_BYTES
from kora.ir.vcs_ref_json import refuse_constant, unique_object
from kora.plugins.runtime.docker.spec import validate_non_root_user
from kora.protocols.runtime import MAX_CAPTURE_BYTES

REQUEST: Final = "request.json"
RESULT: Final = "result.json"
LOGS: Final = ("stdout", "stderr")
OUTPUTS: Final = (RESULT, *LOGS)
_LIMITS: Final = {
    REQUEST: MAX_CANONICAL_BYTES,
    RESULT: MAX_LOGICAL_BYTES,
    "stdout": MAX_CAPTURE_BYTES,
    "stderr": MAX_CAPTURE_BYTES,
}
_BLOCK: Final = tarfile.BLOCKSIZE
_END: Final = bytes(2 * _BLOCK)
MAX_ARCHIVE_BYTES: Final = sum(_LIMITS.values()) + (len(_LIMITS) + 3) * _BLOCK


class ArchiveError(ValueError):
    """A workspace archive is outside the supported Docker transfer format."""


def verify_work_directory(encoded: str) -> None:
    if len(encoded) > 4096:
        raise ArchiveError
    try:
        metadata: object = json.loads(
            base64.b64decode(encoded, validate=True).decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=refuse_constant,
        )
    except (ValueError, RecursionError):
        raise ArchiveError from None
    if not isinstance(metadata, dict):
        raise ArchiveError
    fields = cast(dict[str, object], metadata)
    mode = fields.get("mode")
    size = fields.get("size")
    if (
        fields.get("name") != "work"
        or fields.get("linkTarget") != ""
        or type(size) is not int
        or size < 0
        or type(mode) is not int
        or mode & ~0o777 != 1 << 31
    ):
        raise ArchiveError


def _owner(user: str) -> tuple[int, int]:
    try:
        uid, gid = validate_non_root_user(user).split(":")
        return int(uid), int(gid)
    except ValueError:
        raise ArchiveError from None


def request_archive(payload: bytes, user: str) -> bytes:
    if not 0 < len(payload) <= _LIMITS[REQUEST]:
        raise ArchiveError
    uid, gid = _owner(user)
    parts: list[bytes] = []
    for name in _LIMITS:
        entry = tarfile.TarInfo(name)
        entry.uid, entry.gid = uid, gid
        entry.mode = 0o400 if name == REQUEST else 0o600
        entry.size = len(payload) if name == REQUEST else 0
        try:
            parts.append(entry.tobuf(tarfile.USTAR_FORMAT))
        except ValueError:
            raise ArchiveError from None
        if name == REQUEST:
            parts.extend((payload, bytes(-len(payload) % _BLOCK)))
    return b"".join((*parts, _END))


def _header(block: bytes, kind: bytes) -> tarfile.TarInfo:
    if (
        len(block) != _BLOCK
        or block[156:157] != kind
        or block[257:265] != b"ustar\x0000"
        or any(block[157:257])
        or any(block[345:])
        or not re.fullmatch(rb"[0-7]{11}\x00", block[124:136])
    ):
        raise ArchiveError
    try:
        return tarfile.TarInfo.frombuf(block, "ascii", "strict")
    except (tarfile.TarError, ValueError):
        raise ArchiveError from None


def work_files(data: bytes, user: str) -> dict[str, bytes]:
    if (
        not 3 * _BLOCK <= len(data) <= MAX_ARCHIVE_BYTES
        or len(data) % _BLOCK
        or not data.endswith(_END)
    ):
        raise ArchiveError
    root = _header(data[:_BLOCK], tarfile.DIRTYPE)
    if data[:100] != b"work/".ljust(100, b"\0") or root.size != 0:
        raise ArchiveError
    owner = _owner(user)
    files: dict[str, bytes] = {}
    offset = _BLOCK
    end = len(data) - len(_END)
    while offset < end:
        block = data[offset : offset + _BLOCK]
        entry = _header(block, tarfile.REGTYPE)
        name = entry.name.removeprefix("work/")
        if (
            name not in _LIMITS
            or name in files
            or block[:100] != f"work/{name}".encode().ljust(100, b"\0")
            or (entry.uid, entry.gid) != owner
            or entry.mode != (0o400 if name == REQUEST else 0o600)
            or not 0 <= entry.size <= _LIMITS[name]
        ):
            raise ArchiveError
        start = offset + _BLOCK
        stop = start + entry.size
        offset = stop + (-entry.size % _BLOCK)
        if offset > end or any(data[stop:offset]):
            raise ArchiveError
        files[name] = data[start:stop]
    return files
