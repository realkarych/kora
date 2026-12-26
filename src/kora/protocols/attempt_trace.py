import hmac
import struct
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Final, Literal, Self

from pydantic import Field, StrictBool, StrictStr, ValidationError, model_validator

from kora.observability.redaction import MASK, SecretRegistry
from kora.protocols.attempt_trace_masking import (
    TraceRefused,
    TraceSecrets,
    mask_chunks,
    utf8_prefix,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Count, Identifier, Instant, Sha256

TraceVersion = Literal["attempt-trace/1"]
TraceRole = Literal["user", "assistant", "tool"]
TraceKind = Literal["message", "tool_call", "tool_result", "candidate"]
TraceView = Literal["raw_output", "turns"]
Availability = Literal["present", "masked", "truncated", "unavailable"]
ReadRange = Callable[[int, int], Awaitable[bytes]]

TRACE_VERSION: Final[TraceVersion] = "attempt-trace/1"
DEFAULT_MAX_TRACE_BYTES: Final = 262_144
MAX_TRACE_BYTES: Final = 1_048_576
MAX_TRACE_TURNS: Final = 8192
_MAGIC = TRACE_VERSION.encode() + b"\n"
_HEADER = struct.Struct(">BQII")
_START = len(_MAGIC) + _HEADER.size
_POINTER = struct.Struct(">I")
_FRAME = struct.Struct(">HI")
_BLOCK = 8192
_MAX_ESCAPED_PAGE_TEXT = (1_048_576 - 128 * 1024) // 6
_STRIDE = MAX_TRACE_BYTES + 1
_MAX_SOURCE_BYTES = 2**31 - 1
_GAP = 1
_DROPPED = 2
_DROPPED_CANDIDATE = 4


def trace_block_count(size: int) -> int:
    return (size + _BLOCK - 1) // _BLOCK


def _require(condition: bool) -> None:
    if not condition:
        raise TraceRefused()


def _check_cap(cap: int) -> None:
    _require(type(cap) is int and 1024 <= cap <= MAX_TRACE_BYTES)


class _Fields(BoundaryModel):
    role: TraceRole
    kind: TraceKind
    call_id: Identifier | None = Field(repr=False)
    tool_name: Identifier | None = Field(repr=False)
    is_error: StrictBool
    timestamp: Instant | None
    source_bytes: Count
    masked: StrictBool

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        tool = self.kind in ("tool_call", "tool_result")
        _require(
            (self.role == "tool") == (self.kind == "tool_result")
            and (self.role != "user" or self.kind == "message")
            and (tool == (self.call_id is not None))
            and (tool or self.tool_name is None)
            and (not self.is_error or self.kind == "tool_result")
        )
        return self


@dataclass(frozen=True, slots=True, repr=False)
class TraceTurn:
    seq: int
    role: TraceRole
    kind: TraceKind
    call_id: str | None
    tool_name: str | None
    is_error: bool
    text: str
    truncated: bool
    masked: bool
    timestamp: datetime | None


@dataclass(frozen=True, slots=True, repr=False)
class TraceCandidate:
    candidate_index: int
    text: str
    source_bytes: int
    retained_bytes: int
    truncated: bool
    masked: bool


@dataclass(frozen=True, slots=True)
class TraceSummary:
    availability: Availability
    raw_output_availability: Availability
    turns_availability: Availability
    source_bytes: int
    retained_bytes: int
    turn_count: int
    tool_call_count: int
    candidate_count: int
    masked: bool
    truncated: bool
    gaps_detected: bool
    raw_source_bytes: int | None


@dataclass(frozen=True, slots=True)
class TraceIndex:
    """Trusted ingest receipt. Keep the block hashes bound to the immutable version."""

    digest: str
    size: int
    blocks: tuple[bytes, ...]
    summary: TraceSummary


@dataclass(frozen=True, slots=True, repr=False)
class AttemptTrace:
    payload: bytes
    turns: tuple[TraceTurn, ...]
    candidates: tuple[TraceCandidate, ...]
    index: TraceIndex

    @property
    def summary(self) -> TraceSummary:
        return self.index.summary

    @property
    def digest(self) -> str:
        return self.index.digest


def _fields(metadata: bytes) -> _Fields:
    try:
        fields = _Fields.model_validate_json(metadata)
    except ValidationError:
        raise TraceRefused() from None
    _require(fields.model_dump_json().encode() == metadata)
    return fields


def _turn(seq: int, fields: _Fields, size: int, data: bytes) -> TraceTurn:
    try:
        text = data.decode()
    except UnicodeDecodeError:
        raise TraceRefused() from None
    return TraceTurn(
        seq,
        fields.role,
        fields.kind,
        fields.call_id,
        fields.tool_name,
        fields.is_error,
        text,
        not fields.masked and size < fields.source_bytes,
        fields.masked,
        fields.timestamp,
    )


def _candidate(
    ordinal: int, fields: _Fields, size: int, turn: TraceTurn
) -> TraceCandidate:
    return TraceCandidate(
        ordinal, turn.text, fields.source_bytes, size, turn.truncated, turn.masked
    )


def _availability(count: int, masked: bool, truncated: bool) -> Availability:
    if not count:
        return "unavailable"
    if masked:
        return "masked"
    return "truncated" if truncated else "present"


def _pointer(data: bytes, index: int) -> int:
    return int.from_bytes(data[index : index + _POINTER.size], "big")


def _header(data: bytes) -> tuple[int, int, int, int]:
    _require(len(data) >= _START and data.startswith(_MAGIC))
    flags, source, count, raw_count = _HEADER.unpack_from(data, len(_MAGIC))
    _require(
        0 <= raw_count <= count <= MAX_TRACE_TURNS
        and flags in (0, _GAP, _GAP | _DROPPED, _GAP | _DROPPED | _DROPPED_CANDIDATE)
        and source <= _MAX_SOURCE_BYTES
    )
    return flags, source, count, raw_count


def decode_trace(
    payload: bytes,
    *,
    digest: str,
    registry: SecretRegistry | None = None,
    max_bytes: int = DEFAULT_MAX_TRACE_BYTES,
) -> AttemptTrace:
    """Verify the entire wire representation once, before staging or indexing it."""
    _check_cap(max_bytes)
    _require(
        type(payload) is bytes
        and len(payload) <= max_bytes
        and sha256(payload).hexdigest() == digest
    )
    flags, source, count, raw_count = _header(payload)
    offset = _START + (count + raw_count) * _POINTER.size
    turns: list[TraceTurn] = []
    candidates: list[TraceCandidate] = []
    retained = 0
    observed = 0
    secrets = TraceSecrets(registry)
    calls: dict[str, str | None] = {}
    incomplete = False
    for seq in range(count):
        _require(
            offset + _FRAME.size <= len(payload)
            and _pointer(payload, _START + seq * _POINTER.size) == offset
        )
        length, size = _FRAME.unpack_from(payload, offset)
        start = offset + _FRAME.size
        end = start + length
        _require(length <= 2048 and end + size <= len(payload))
        metadata = payload[start:end]
        fields = _fields(metadata)
        data = payload[end : end + size]
        _require(
            not secrets.hits(data)
            and not secrets.hits(metadata)
            and (
                (fields.masked and data == MASK.encode() and fields.source_bytes > 0)
                or (not fields.masked and size <= fields.source_bytes)
            )
        )
        turn = _turn(seq, fields, size, data)
        if fields.kind == "candidate":
            ordinal = len(candidates)
            _require(
                ordinal < raw_count
                and _pointer(payload, _START + (count + ordinal) * _POINTER.size)
                == offset
            )
            candidates.append(_candidate(ordinal, fields, size, turn))
        if fields.call_id is not None:
            if fields.kind == "tool_call":
                incomplete |= fields.call_id in calls
                calls[fields.call_id] = fields.tool_name
            else:
                incomplete |= fields.call_id not in calls
                name = calls.pop(fields.call_id, None)
                incomplete |= name is not None and name != fields.tool_name
        turns.append(turn)
        observed += fields.source_bytes
        retained += size
        offset = end + size
    _require(
        len(candidates) == raw_count
        and offset == len(payload)
        and (observed <= source if flags & _DROPPED else observed == source)
        and not secrets.hits("".join(t.text for t in turns).encode())
        and not secrets.hits("".join(c.text for c in candidates).encode())
    )
    masked = any(t.masked for t in turns)
    truncated = bool(flags & _DROPPED) or any(t.truncated for t in turns)
    availability = _availability(count, masked, truncated)
    raw = _availability(
        raw_count,
        any(c.masked for c in candidates),
        bool(flags & _DROPPED_CANDIDATE) or any(c.truncated for c in candidates),
    )
    summary = TraceSummary(
        availability,
        raw,
        availability,
        source,
        retained,
        count,
        sum(t.kind == "tool_call" for t in turns),
        raw_count,
        masked,
        truncated,
        bool(flags & _GAP or incomplete or calls),
        None if flags & _DROPPED_CANDIDATE else sum(c.source_bytes for c in candidates),
    )
    blocks = tuple(
        sha256(payload[i : i + _BLOCK]).digest() for i in range(0, len(payload), _BLOCK)
    )
    secrets.check_current()
    index = TraceIndex(digest, len(payload), blocks, summary)
    return AttemptTrace(payload, tuple(turns), tuple(candidates), index)


@dataclass(frozen=True, slots=True, repr=False)
class _Record:
    metadata: bytes
    data: bytes
    candidate: bool
    masked: bool

    @property
    def overhead(self) -> int:
        return len(self.metadata) + _FRAME.size + _POINTER.size * (1 + self.candidate)

    @property
    def size(self) -> int:
        return self.overhead + len(self.data)

    def fit(self, budget: int) -> Self | None:
        space = budget - self.overhead
        if space < 0 or (self.masked and space < len(self.data)):
            return None
        return type(self)(
            self.metadata, utf8_prefix(self.data, space), self.candidate, self.masked
        )


class TraceWriter:
    """Keep bounded prefixes. Candidates take priority over non-candidate turns."""

    def __init__(
        self,
        *,
        registry: SecretRegistry | None = None,
        max_bytes: int = DEFAULT_MAX_TRACE_BYTES,
    ) -> None:
        _check_cap(max_bytes)
        self._registry = registry
        self._secrets = TraceSecrets(registry)
        self._cap = max_bytes
        self._records: list[_Record] = []
        self._spent = {False: 0, True: 0}
        self._source = 0
        self._flags = 0

    def gap(self) -> None:
        self._flags |= _GAP

    def append(
        self,
        role: TraceRole,
        kind: TraceKind,
        chunks: Iterable[bytes],
        *,
        call_id: str | None = None,
        tool_name: str | None = None,
        is_error: bool = False,
        timestamp: datetime | None = None,
    ) -> None:
        candidate = kind == "candidate"
        remaining = self._cap - _START - self._spent[candidate]
        secrets = self._secrets.for_field()
        text = mask_chunks(chunks, secrets, remaining)
        try:
            fields = _Fields(
                role=role,
                kind=kind,
                call_id=call_id,
                tool_name=tool_name,
                is_error=is_error,
                timestamp=timestamp,
                source_bytes=text.source_bytes,
                masked=text.masked,
            )
        except ValidationError:
            raise TraceRefused() from None
        metadata = fields.model_dump_json().encode()
        if secrets.hits(metadata):
            raise TraceRefused()
        _require(self._source + text.source_bytes <= _MAX_SOURCE_BYTES)
        self._source += text.source_bytes
        record = _Record(metadata, text.data, candidate, text.masked).fit(remaining)
        if (
            record is None
            or len(self._records) >= MAX_TRACE_TURNS
            or (candidate and self._flags & _DROPPED_CANDIDATE)
        ):
            self._flags |= _GAP | _DROPPED
            if candidate:
                self._flags |= _DROPPED_CANDIDATE
            return
        self._spent[candidate] += record.size
        self._records.append(record)

    def finish(self) -> AttemptTrace:
        flags = self._flags
        available = self._cap - _START - self._spent[True]
        records: list[_Record] = []
        for record in self._records:
            if not record.candidate:
                fitted = record.fit(available)
                if fitted is None:
                    flags |= _GAP | _DROPPED
                    continue
                record = fitted
                available -= record.size
            records.append(record)
        count = len(records)
        raw_count = sum(record.candidate for record in records)
        total = _START + (count + raw_count) * _POINTER.size
        payload = bytearray(
            _MAGIC + _HEADER.pack(flags, self._source, count, raw_count)
        )
        payload.extend(bytes(total - _START))
        raw = count
        for seq, record in enumerate(records):
            _POINTER.pack_into(payload, _START + seq * _POINTER.size, len(payload))
            if record.candidate:
                _POINTER.pack_into(payload, _START + raw * _POINTER.size, len(payload))
                raw += 1
            payload.extend(_FRAME.pack(len(record.metadata), len(record.data)))
            payload.extend(record.metadata)
            payload.extend(record.data)
        return decode_trace(
            bytes(payload),
            digest=sha256(payload).hexdigest(),
            registry=self._registry,
            max_bytes=self._cap,
        )


@dataclass(frozen=True, slots=True, repr=False)
class TracePage:
    turns: tuple[TraceTurn, ...]
    candidate: TraceCandidate | None
    offset_bytes: int
    next_offset: int | None


class _PageReader:
    def __init__(self, index: TraceIndex, read: ReadRange) -> None:
        self.index = index
        self.read = read
        self.cache: dict[int, bytes] = {}

    async def get(self, start: int, length: int) -> bytes:
        end = start + length
        _require(0 <= start <= end <= self.index.size <= MAX_TRACE_BYTES)
        blocks = range(start // _BLOCK, trace_block_count(end))
        missing = [number for number in blocks if number not in self.cache]
        if missing:
            base = missing[0] * _BLOCK
            size = min((missing[-1] + 1) * _BLOCK, self.index.size) - base
            chunk = await self.read(base, size)
            _require(type(chunk) is bytes and len(chunk) == size)
            for number in missing:
                position = number * _BLOCK - base
                block = chunk[position : position + _BLOCK]
                _require(
                    number < len(self.index.blocks)
                    and sha256(block).digest() == self.index.blocks[number]
                )
                self.cache[number] = block
        result = bytearray()
        for number in blocks:
            origin = number * _BLOCK
            result.extend(self.cache[number][max(0, start - origin) : end - origin])
        return bytes(result)

    async def frame(self, row: int) -> tuple[_Fields, int, int]:
        pointer = await self.get(_START + row * _POINTER.size, _POINTER.size)
        offset = _pointer(pointer, 0)
        length, size = _FRAME.unpack(await self.get(offset, _FRAME.size))
        _require(length <= 2048)
        start = offset + _FRAME.size
        fields = _fields(await self.get(start, length))
        return fields, start + length, size


async def read_trace_page(
    index: TraceIndex,
    read: ReadRange,
    view: TraceView,
    *,
    offset: int = 0,
    max_bytes: int = 65_536,
    limit: int = 20,
) -> TracePage:
    """Read authenticated blocks only for this page. Resume with next_offset."""
    _require(
        view in ("turns", "raw_output")
        and type(max_bytes) is int
        and 4 <= max_bytes <= DEFAULT_MAX_TRACE_BYTES
        and type(limit) is int
        and 1 <= limit <= 50
        and type(offset) is int
        and offset >= 0
    )
    reader = _PageReader(index, read)
    _, source, turn_count, raw_count = _header(await reader.get(0, _START))
    _require(
        source == index.summary.source_bytes
        and turn_count == index.summary.turn_count
        and raw_count == index.summary.candidate_count
    )
    raw = view == "raw_output"
    count = raw_count if raw else turn_count
    row, within = divmod(offset, _STRIDE)
    _require(row < count)
    turns: list[TraceTurn] = []
    candidate = None
    remaining = min(max_bytes, _MAX_ESCAPED_PAGE_TEXT)
    first_offset = within
    while row < count and remaining and len(turns) < limit:
        entry = row + turn_count if raw else row
        fields, start, size = await reader.frame(entry)
        _require(not raw or fields.kind == "candidate")
        _require(within < size or within == size == 0)
        data = await reader.get(start + within, min(remaining + 1, size - within))
        piece = utf8_prefix(data, remaining)
        if data and not piece:
            _require(bool(turns))
            break
        turn = _turn(row, fields, size, piece)
        if raw:
            candidate = _candidate(row, fields, size, turn)
        else:
            turns.append(turn)
        remaining -= len(piece)
        within += len(piece)
        if within == size:
            row += 1
            within = 0
        if raw or within:
            break
    following = row * _STRIDE + within if row < count else None
    _require(following is None or following > offset)
    return TracePage(tuple(turns), candidate, first_offset, following)


_ScopeId = Annotated[StrictStr, Field(min_length=1, max_length=2048)]


class TraceCursorScope(BoundaryModel):
    reader_identity: _ScopeId = Field(repr=False)
    namespace_id: _ScopeId
    run_id: _ScopeId
    attempt_id: _ScopeId
    view: Literal["turns", "raw_output", "prompt"]
    evidence_digest: Sha256

    def encode(self, key: bytes, offset: int) -> str:
        _require(
            type(key) is bytes
            and len(key) >= 32
            and type(offset) is int
            and 0 <= offset < 2**63
        )
        position = offset.to_bytes(8, "big")
        body = _MAGIC + self.model_dump_json().encode() + position
        return (position + hmac.digest(key, body, "sha256")).hex()

    def decode(self, key: bytes, token: str) -> int:
        _require(type(token) is str and len(token) == 80 and token.isascii())
        try:
            offset = int.from_bytes(bytes.fromhex(token[:16]), "big")
        except ValueError:
            raise TraceRefused() from None
        _require(hmac.compare_digest(self.encode(key, offset), token))
        return offset
