from __future__ import annotations

import codecs
import os
import stat
import sys
from collections.abc import Iterable, Iterator

BLOCK_SIZE = 64 * 1024
MARKER = "\n```mermaid"


def blocks(descriptor: int) -> Iterator[bytes]:
    while chunk := os.read(descriptor, BLOCK_SIZE):
        yield chunk


def write_all(data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = os.write(1, remaining)
        if written == 0:
            raise OSError("incomplete output")
        remaining = remaining[written:]


def path_list(*, forward: bool) -> int:
    count = 0
    at_start = True
    decoder = codecs.getincrementaldecoder("utf-8")()
    for chunk in blocks(0):
        decoder.decode(chunk)
        if (at_start and chunk.startswith(b"\0")) or b"\0\0" in chunk:
            raise ValueError("empty path")
        count += chunk.count(b"\0")
        at_start = chunk.endswith(b"\0")
        if forward:
            write_all(chunk)
    decoder.decode(b"", final=True)
    if not count or not at_start:
        raise ValueError("incomplete list")
    return count


def has_fence(chunks: Iterable[bytes]) -> bool:
    decoder = codecs.getincrementaldecoder("utf-8")()
    first = True
    matched = False
    tail = "\n"
    for chunk in chunks:
        text = decoder.decode(chunk)
        if "\0" in text:
            raise ValueError("NUL in Markdown")
        if first and text:
            text = text.removeprefix("\ufeff")
            first = False
        if not matched:
            window = tail + text
            matched = MARKER in window
            tail = window[1 - len(MARKER) :]
    decoder.decode(b"", final=True)
    return matched


def selected(path: bytes) -> bool:
    path.decode("utf-8")
    parts = path.split(b"/")
    if any(part in (b"", b".", b"..") for part in parts):
        raise ValueError("invalid relative path")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    parent = None
    try:
        for part in parts[:-1]:
            previous = parent
            parent = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            if previous is not None:
                os.close(previous)
        name = parts[-1]
        if not stat.S_ISREG(
            os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
        ):
            raise ValueError("not a regular file")
        descriptor = os.open(name, flags, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("not a regular file")
            return has_fence(blocks(descriptor))
        finally:
            os.close(descriptor)
    finally:
        if parent is not None:
            os.close(parent)


def main(arguments: list[str]) -> int:
    if arguments == ["--paths"]:
        path_list(forward=True)
    elif arguments == ["--count"]:
        count = path_list(forward=False)
        write_all(f"{count}\n".encode("ascii"))
    elif arguments and arguments[0] == "--":
        matched = False
        for argument in arguments[1:]:
            path = os.fsencode(argument)
            if selected(path):
                write_all(path + b"\0")
                matched = True
        if not matched:
            sys.stderr.write("Mermaid discovery found no match in a batch\n")
            return 1
    else:
        raise ValueError("invalid arguments")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (OSError, ValueError) as error:
        sys.stderr.write(f"Mermaid discovery failed ({type(error).__name__})\n")
        raise SystemExit(2) from None
