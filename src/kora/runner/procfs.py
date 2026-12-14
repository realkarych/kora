import codecs
import re
from collections.abc import Iterator
from typing import BinaryIO, Final

BLOCK_BYTES: Final[int] = 1024
MOUNTINFO_BYTES: Final[int] = 1_048_576
LINE_BREAKS: Final[str] = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
MOUNT_PART: Final[re.Pattern[str]] = re.compile(
    rf"[^ ,{LINE_BREAKS}]+|[ ,{LINE_BREAKS}]"
)
VISIBLE_OPTIONS: Final[frozenset[str]] = frozenset({"hidepid=0", "hidepid=off"})
SCOPE_ID_CHARACTERS: Final[int] = 256


def chunks(source: BinaryIO, total: int) -> Iterator[bytes]:
    remaining = total
    while remaining:
        block = source.read(min(BLOCK_BYTES, remaining))
        if not block:
            break
        remaining -= len(block)
        yield block


class MountLine:
    def __init__(self) -> None:
        self.column = 0
        self.word = ""
        self.proc = False
        self.details = False
        self.ignored = False
        self.hidden = False

    def add(self, piece: str) -> None:
        if not self.details or self.column <= 2:
            self.word += piece[: 16 - len(self.word)]

    def separator(self) -> None:
        if self.ignored:
            return
        if self.details:
            if self.column == 0 and self.word != "proc":
                self.hidden = True
            if self.column == 2:
                self.option()
        elif self.column > 0 and self.word == "-":
            self.ignored = self.column < 5 or not self.proc
            self.details = not self.ignored
            self.column = -1
        elif self.column == 4:
            self.proc = self.word == "/proc"
        self.column += 1
        self.word = ""

    def option(self) -> None:
        self.hidden |= self.word == "subset=pid" or (
            self.word.startswith("hidepid=") and self.word not in VISIBLE_OPTIONS
        )
        self.word = ""

    def obscures(self) -> bool:
        if not self.details:
            return False
        if self.column == 2:
            self.option()
        return self.hidden or self.column < 2


def mount_table_hides_processes(source: BinaryIO) -> bool:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="surrogateescape")
    line = MountLine()
    consumed = 0
    for block in chunks(source, MOUNTINFO_BYTES + 1):
        consumed += len(block)
        if consumed > MOUNTINFO_BYTES:
            return True
        for part in MOUNT_PART.finditer(decoder.decode(block)):
            piece = part[0]
            if len(piece) == 1 and piece in LINE_BREAKS:
                if line.obscures():
                    return True
                line = MountLine()
            elif piece == " ":
                line.separator()
            elif piece == "," and line.details and line.column == 2:
                line.option()
            else:
                line.add(piece)
    line.add(decoder.decode(b"", final=True))
    return line.obscures()


def namespace_status_matches(source: BinaryIO, pid: int) -> bool:
    expected = [b"NSpid:", str(pid).encode()]
    found = False
    while piece := source.readline(BLOCK_BYTES):
        if piece.startswith(b"NSpid:"):
            if found or len(piece) == BLOCK_BYTES or piece.split() != expected:
                return False
            found = True
        while piece and not piece.endswith(b"\n"):
            piece = source.readline(BLOCK_BYTES)
    return found


def scope_identifier(source: BinaryIO) -> str | None:
    decoder = codecs.getincrementaldecoder("utf-8")()
    identifier = ""
    pending = ""
    consumed = 0
    for block in chunks(source, MOUNTINFO_BYTES + 1):
        consumed += len(block)
        if consumed > MOUNTINFO_BYTES:
            return None
        for character in decoder.decode(block):
            if character.isspace():
                if identifier and len(pending) <= SCOPE_ID_CHARACTERS:
                    pending += character
            else:
                if len(identifier) + len(pending) >= SCOPE_ID_CHARACTERS:
                    return None
                identifier += pending + character
                pending = ""
    decoder.decode(b"", final=True)
    return identifier or None
