import codecs
import re
from collections.abc import Iterable
from dataclasses import dataclass

from kora.observability import current_diagnostics
from kora.observability.redaction import MASK, MAX_CHUNK_BYTES, SecretRegistry, Snapshot
from kora.protocols.secret_patterns import SecretMatcher
from kora.protocols.secret_value import registered_forms

_SENSITIVE = re.compile(
    rb"\bbearer[ \t]{1,32}[a-z0-9._~+/-]"
    rb"|\bbasic[ \t]{1,32}[a-z0-9+/]{12}"
    rb"|\b(?:sk-|whsec_)[a-z0-9_-]{12}"
    rb"|(?:password|passwd|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    rb"client[_-]?secret|authorization|private[_-]?key|credentials?|"
    rb"process\.env|env|environ|environment|stderr|user_profile)[\"']?[ \t]{0,32}[:=]"
    rb"|(?:^|\n)(?:export )?(?:PATH|HOME|USER|SHELL|KORA_[A-Z_]{1,64})=",
    re.IGNORECASE,
)


class TraceRefused(ValueError):
    def __init__(self) -> None:
        super().__init__("invalid attempt trace")


class TraceSecrets(SecretMatcher):
    def __init__(
        self,
        registry: SecretRegistry | None = None,
        initial: tuple[Snapshot, ...] = (),
    ) -> None:
        self._registry = registry
        self._active = self._snapshots()
        values = {value for snap in initial + self._active for value in snap.values}
        super().__init__([form for value in values for form in registered_forms(value)])

    def _snapshots(self) -> tuple[Snapshot, ...]:
        current = current_diagnostics()
        registries = (self._registry, current.registry if current else None)
        return tuple(entry.snapshot() for entry in registries if entry is not None)

    def for_field(self) -> "TraceSecrets":
        if self._active == self._snapshots():
            return self
        return TraceSecrets(self._registry, self._active)

    def check_current(self) -> None:
        if self._active != self._snapshots():
            raise TraceRefused()

    def hits(self, data: bytes) -> bool:
        return super().hits(data) or _SENSITIVE.search(data) is not None


@dataclass(frozen=True, slots=True, repr=False)
class MaskedText:
    data: bytes
    source_bytes: int
    masked: bool


def utf8_prefix(data: bytes, limit: int) -> bytes:
    if len(data) <= limit:
        return data
    while limit and data[limit] & 0xC0 == 0x80:
        limit -= 1
    return data[:limit]


def mask_chunks(
    chunks: Iterable[bytes], secrets: TraceSecrets, limit: int
) -> MaskedText:
    """Scan each logical field through EOF before releasing a retained prefix."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    pending = bytearray()
    retained = bytearray()
    overlap = b""
    source = 0
    masked = False

    def scan() -> None:
        nonlocal overlap, masked
        data = bytes(pending)
        pending.clear()
        try:
            decoder.decode(data)
        except UnicodeDecodeError:
            raise TraceRefused() from None
        if masked:
            return
        window = overlap + data
        if secrets.hits(window):
            retained.clear()
            overlap = b""
            masked = True
            return
        overlap = window[-secrets.overlap :]
        retained.extend(data[: max(0, limit + 1 - len(retained))])

    for chunk in chunks:
        source += len(chunk)
        position = 0
        while position < len(chunk):
            size = min(len(chunk) - position, MAX_CHUNK_BYTES - len(pending))
            pending.extend(chunk[position : position + size])
            position += size
            if len(pending) == MAX_CHUNK_BYTES:
                scan()
    scan()
    secrets.check_current()
    if decoder.getstate()[0]:
        raise TraceRefused()
    text = MASK.encode() if masked else bytes(retained)
    return MaskedText(utf8_prefix(text, limit), source, masked)
