import re
from collections.abc import Sequence
from typing import Final

KEY_PATTERNS: Final[tuple[bytes, ...]] = (
    rb"AKIA[0-9A-Z]{16}",
    rb"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----",
    rb"gh[pousr]_[A-Za-z0-9]{36}",
    rb"github_pat_[A-Za-z0-9_]{82}",
    rb"glpat-[A-Za-z0-9_-]{20}",
    rb"xox[abprs]-[A-Za-z0-9-]{10,48}",
    rb"sk-ant-[A-Za-z0-9_-]{32,128}",
)
PATTERN_SPAN: Final[int] = 160


class SecretMatcher:
    def __init__(self, values: Sequence[str]) -> None:
        self._literals = tuple(
            sorted({value.encode("utf-8") for value in values if value}, key=len)
        )
        self._patterns = re.compile(b"|".join(KEY_PATTERNS))
        self.overlap = max([PATTERN_SPAN, *map(len, self._literals)]) - 1

    def hits(self, data: bytes) -> bool:
        if any(literal in data for literal in self._literals):
            return True
        return self._patterns.search(data) is not None
