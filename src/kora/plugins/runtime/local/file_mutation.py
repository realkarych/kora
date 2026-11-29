import os
import re
from bisect import bisect_left
from codecs import BOM_UTF8
from collections.abc import Callable

from kora.plugins.runtime.local.file_role_protocol import (
    EditAction,
    EditRefused,
    MutationAction,
    MutationSize,
    MutationTerminal,
    Refused,
)
from kora.plugins.runtime.local.workspace_target import (
    FILE_BYTES,
    AbsentMutationProof,
    MutationTargetProof,
    TargetRefusal,
    WorkspaceTarget,
    WorkspaceTargetError,
)

LINE_BREAK = re.compile(rb"\r\n?|\n")
IO_CALLS = 16


def read_body(
    fd: int,
    check: Callable[[], None],
    read_at: Callable[[int, int, int], bytes] = os.pread,
) -> bytearray | Refused:
    body = bytearray()
    for _ in range(IO_CALLS):
        check()
        chunk = read_at(fd, min(1024, FILE_BYTES + 1 - len(body)), len(body))
        if not chunk:
            try:
                body.decode("utf-8")
            except UnicodeDecodeError:
                return Refused(code="encoding")
            return body
        body.extend(chunk)
        if len(body) > FILE_BYTES:
            break
    return Refused(code="overflow")


def _ending(source: bytes, offset: int) -> bytes:
    line_feed = source.find(b"\n", offset)
    if line_feed < 0:
        line_feed = source.rfind(b"\n", 0, offset)
    if line_feed < 0:
        return b"\r" if b"\r" in source else b"\n"
    return b"\r\n" if line_feed > 0 and source[line_feed - 1] == 13 else b"\n"


def _splice(output: bytearray, part: bytes) -> None:
    if output.endswith(b"\r") and part.startswith(b"\n"):
        output.extend(b"\n")
    output.extend(part)


def _edited(source: bytes, action: EditAction) -> bytes | Refused | EditRefused:
    if b"\0" in source:
        return Refused(code="encoding")
    bom = BOM_UTF8 if source.startswith(BOM_UTF8) else b""
    source = source[len(bom) :]
    normalized = LINE_BREAK.sub(b"\n", source)
    matches: list[tuple[int, int, bytes]] = []
    for edit in action.edits:
        old = edit.oldText.encode("utf-8")
        start = normalized.find(old)
        if start < 0 or normalized.find(old, start + 1) >= 0:
            return EditRefused()
        matches.append((start, start + len(old), edit.newText.encode("utf-8")))
    matches.sort()

    crlf_offsets = [
        match.start() - index
        for index, match in enumerate(re.finditer(rb"\r\n", source))
    ]
    output = bytearray(bom)
    last = 0
    for start, end, replacement in matches:
        native_start = start + bisect_left(crlf_offsets, start)
        if native_start < last:
            return EditRefused()
        _splice(output, source[last:native_start])
        _splice(output, replacement.replace(b"\n", _ending(source, native_start)))
        last = end + bisect_left(crlf_offsets, end)
        if len(output) > FILE_BYTES:
            return Refused(code="overflow")
    _splice(output, source[last:])
    if len(output) > FILE_BYTES:
        return Refused(code="overflow")
    if LINE_BREAK.sub(b"\n", output[len(bom) :]) == normalized:
        return EditRefused()
    return bytes(output)


def write_body(
    descriptor: int,
    body: bytes,
    check: Callable[[], None],
    write_at: Callable[[int, memoryview, int], int] = os.pwrite,
) -> int:
    offset = 0
    view = memoryview(body)
    for _ in range(IO_CALLS):
        if offset == len(body):
            break
        check()
        wrote = write_at(descriptor, view[offset:], offset)
        if not 0 < wrote <= len(body) - offset:
            raise WorkspaceTargetError(TargetRefusal.UNAVAILABLE)
        offset += wrote
    if offset != len(body):
        raise WorkspaceTargetError(TargetRefusal.UNAVAILABLE)
    return offset


def mutate(
    target: WorkspaceTarget,
    proof: MutationTargetProof,
    action: MutationAction,
    check: Callable[[], None],
) -> MutationTerminal:
    try:
        if isinstance(action, EditAction):
            source = read_body(target.edit_source(), check)
            if isinstance(source, Refused):
                return source
            result = _edited(bytes(source), action)
            if not isinstance(result, bytes):
                return result
        else:
            result = action.content.encode("utf-8")
        descriptor = target.revalidate()
    except (WorkspaceTargetError, OSError):
        return Refused(code="stale")

    check()
    creating = isinstance(proof, AbsentMutationProof)
    if creating:
        try:
            descriptor = target.create()
        except FileExistsError:
            return Refused(code="stale")
    offset = write_body(descriptor, result, check)
    if not creating:
        check()
        os.ftruncate(descriptor, len(result))
    target.verify_written(descriptor, len(result))
    return MutationSize(size=offset)
