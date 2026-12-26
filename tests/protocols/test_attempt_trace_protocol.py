import asyncio
import json
from collections.abc import Iterator
from dataclasses import FrozenInstanceError, fields, replace
from hashlib import sha256

import pytest

from kora.observability.redaction import MASK, MAX_CHUNK_BYTES, SecretRegistry
from kora.protocols.attempt_trace import (
    DEFAULT_MAX_TRACE_BYTES,
    MAX_TRACE_BYTES,
    TRACE_VERSION,
    AttemptTrace,
    TraceCursorScope,
    TraceRefused,
    TraceView,
    TraceWriter,
    decode_trace,
    read_trace_page,
)


class Ranges:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.calls: list[tuple[int, int]] = []

    async def read(self, offset: int, length: int) -> bytes:
        self.calls.append((offset, length))
        return self.data[offset : offset + length]


def candidate(data: bytes, *, cap: int = DEFAULT_MAX_TRACE_BYTES) -> AttemptTrace:
    writer = TraceWriter(max_bytes=cap)
    writer.append("assistant", "candidate", [data])
    return writer.finish()


def test_default_cap_includes_framing_and_does_not_duplicate_raw_output() -> None:
    original = "🤖".encode() * 100_000

    trace = candidate(original)
    verified = decode_trace(trace.payload, digest=trace.digest)

    assert verified == trace
    assert trace.payload.startswith(TRACE_VERSION.encode())
    assert len(trace.payload) == trace.index.size
    assert len(trace.payload) <= DEFAULT_MAX_TRACE_BYTES == 262_144
    assert trace.summary.source_bytes == len(original)
    assert trace.summary.retained_bytes > 260_000
    assert trace.summary.turn_count == trace.summary.candidate_count == 1
    assert trace.summary.truncated
    assert trace.summary.raw_output_availability == "truncated"
    assert not trace.summary.gaps_detected
    assert trace.candidates[0].truncated
    assert trace.candidates[0].text == trace.turns[0].text
    assert len(trace.candidates[0].text.encode()) == trace.summary.retained_bytes
    for field in fields(trace.candidates[0]):
        with pytest.raises(FrozenInstanceError):
            setattr(trace.candidates[0], field.name, "changed")


def test_configured_cap_is_enforced_at_both_boundaries() -> None:
    large = b"a" * 400_000

    trace = candidate(large, cap=MAX_TRACE_BYTES)
    verified = decode_trace(
        trace.payload, digest=trace.digest, max_bytes=MAX_TRACE_BYTES
    )

    assert not verified.summary.truncated
    with pytest.raises(TraceRefused):
        decode_trace(trace.payload, digest=trace.digest)
    with pytest.raises(TraceRefused):
        TraceWriter(max_bytes=MAX_TRACE_BYTES + 1)
    with pytest.raises(TraceRefused):
        TraceWriter(max_bytes=0)


def test_late_candidate_precedes_an_oversized_prompt_in_the_budget() -> None:
    writer = TraceWriter(max_bytes=1024)
    writer.append("user", "message", [b"x" * 4096])
    writer.append("assistant", "candidate", [b" {partial "])

    trace = writer.finish()

    assert trace.turns[0].truncated
    assert trace.summary.availability == "truncated"
    assert trace.summary.raw_output_availability == "present"
    assert trace.candidates[0].text == " {partial "
    assert trace.summary.source_bytes == 4106
    assert len(trace.payload) <= 1024


def test_record_overflow_is_explicit_and_leaves_a_bounded_prefix() -> None:
    writer = TraceWriter(max_bytes=1024)

    for index in range(200):
        writer.append("assistant", "candidate", [str(index).encode()])
    trace = writer.finish()

    assert trace.summary.gaps_detected
    assert trace.summary.raw_output_availability == "truncated"
    assert 0 < trace.summary.candidate_count < 200
    assert len(trace.payload) <= 1024
    assert [item.candidate_index for item in trace.candidates] == list(
        range(trace.summary.candidate_count)
    )


@pytest.mark.parametrize("view", ["raw_output", "turns"])
@pytest.mark.asyncio
async def test_pages_progress_across_utf8_empty_and_oversized_records(
    view: TraceView,
) -> None:
    writer = TraceWriter()
    texts = ["xy🌲☀️e\u0301", "", "🌲🌲a", "x", "🌲"]
    for text in texts:
        writer.append("assistant", "candidate", [text.encode()])
    trace = writer.finish()
    ranges = Ranges(trace.payload)
    observed: dict[int, str] = {}
    offsets: list[int] = []
    offset: int | None = 0

    while offset is not None and len(offsets) < 20:
        offsets.append(offset)
        page = await read_trace_page(
            trace.index, ranges.read, view, offset=offset, max_bytes=4, limit=2
        )
        pieces = [(item.seq, item.text) for item in page.turns]
        if page.candidate is not None:
            raw = page.candidate
            pieces.append((raw.candidate_index, raw.text))
            assert page.offset_bytes == len(
                observed.get(raw.candidate_index, "").encode()
            )
            assert raw.retained_bytes == len(texts[raw.candidate_index].encode())
        assert 1 <= len(pieces) <= 2
        assert sum(len(text.encode()) for _, text in pieces) <= 4
        for seq, text in pieces:
            observed[seq] = observed.get(seq, "") + text
        offset = page.next_offset

    assert offset is None
    assert offsets == sorted(set(offsets))
    assert list(observed.values()) == texts


@pytest.mark.parametrize("view", ["raw_output", "turns"])
@pytest.mark.asyncio
async def test_late_page_reads_only_index_and_touched_blocks(view: TraceView) -> None:
    trace = candidate(b"x" * 245_760 + b"tail")
    ranges = Ranges(trace.payload)

    page = await read_trace_page(
        trace.index, ranges.read, view, offset=245_760, max_bytes=1024
    )

    assert page.next_offset is None
    assert page.offset_bytes == 245_760
    if view == "raw_output":
        assert page.candidate is not None
        assert page.candidate.text == "tail"
    else:
        assert page.turns[0].text == "tail"
    assert sum(size for _, size in ranges.calls) <= 16_384
    assert all(start == 0 or start >= 245_760 for start, _ in ranges.calls)


@pytest.mark.asyncio
async def test_many_small_turns_do_not_require_a_linear_seek() -> None:
    writer = TraceWriter()
    for seq in range(1000):
        writer.append("assistant", "message", [str(seq).encode()])
    trace = writer.finish()
    ranges = Ranges(trace.payload)
    position = 0

    for _ in range(19):
        page = await read_trace_page(
            trace.index, ranges.read, "turns", offset=position, limit=50
        )
        assert page.next_offset is not None
        position = page.next_offset
    ranges.calls.clear()
    last = await read_trace_page(
        trace.index, ranges.read, "turns", offset=position, limit=2
    )

    assert [turn.text for turn in last.turns] == ["950", "951"]
    assert sum(size for _, size in ranges.calls) <= 24_576


@pytest.mark.asyncio
async def test_authenticated_raw_pointer_must_reference_a_candidate() -> None:
    writer = TraceWriter()
    writer.append("assistant", "message", [b"commentary"])
    writer.append("assistant", "candidate", [b"{}"])
    trace = writer.finish()
    table = len(TRACE_VERSION.encode()) + 1 + 17
    data = bytearray(trace.payload)
    data[table + 8 : table + 12] = data[table : table + 4]
    digest = sha256(data)
    index = replace(trace.index, digest=digest.hexdigest(), blocks=(digest.digest(),))
    reader = Ranges(bytes(data))

    with pytest.raises(TraceRefused):
        await read_trace_page(index, reader.read, "raw_output")

    assert reader.calls == [(0, len(data))]


@pytest.mark.parametrize("defect", ["short", "tampered"])
@pytest.mark.asyncio
async def test_changed_content_fails_range_authentication(defect: str) -> None:
    trace = candidate(b"x" * 240_000)
    altered = trace.payload[:-1] + (b"z" if defect == "tampered" else b"")
    reader = Ranges(altered)

    with pytest.raises(TraceRefused):
        await read_trace_page(trace.index, reader.read, "raw_output", offset=239_990)

    assert len(reader.calls) == 2


@pytest.mark.parametrize(
    ("offset", "budget", "limit"),
    [(-1, 4, 1), (1, 4, 1), (4, 4, 1), (0, 3, 1), (0, 262145, 1), (0, 4, 51)],
)
@pytest.mark.asyncio
async def test_invalid_page_is_refused(offset: int, budget: int, limit: int) -> None:
    trace = candidate("🌲".encode())
    ranges = Ranges(trace.payload)

    with pytest.raises(TraceRefused):
        await read_trace_page(
            trace.index,
            ranges.read,
            "turns",
            offset=offset,
            max_bytes=budget,
            limit=limit,
        )


@pytest.mark.parametrize(
    "name",
    [
        "reader_identity",
        "namespace_id",
        "run_id",
        "attempt_id",
        "view",
        "evidence_digest",
    ],
)
def test_cursor_requires_the_same_identity_evidence_view_and_mac(name: str) -> None:
    scope = TraceCursorScope(
        reader_identity="reader-1",
        namespace_id="n",
        run_id="run",
        attempt_id="attempt",
        view="turns",
        evidence_digest="a" * 64,
    )
    key = bytes(range(32))
    changed = "b" * 64 if name == "evidence_digest" else "raw_output"
    foreign = TraceCursorScope.model_validate({**scope.model_dump(), name: changed})

    token = scope.encode(key, 17)

    assert scope.decode(key, token) == 17
    assert "reader-1" not in token
    with pytest.raises(TraceRefused):
        foreign.decode(key, token)
    with pytest.raises(TraceRefused):
        scope.decode(key[::-1], token)
    with pytest.raises(TraceRefused):
        scope.decode(key, "1" + token[1:])
    with pytest.raises(TraceRefused):
        scope.decode(key, token + "0")


def test_format_index_metadata_and_trailing_data_are_checked_even_with_new_hash() -> (
    None
):
    trace = candidate(b"visible")
    data = trace.payload
    corrupt = [
        b"invalid",
        data.replace(b"trace/1", b"trace/2"),
        data[:33] + bytes(4) + data[37:],
        data.replace(b'"assistant"', b'"reasoning"'),
        data.replace(b'"masked":false', b'"masked":true '),
        data[:-1],
        data[:-1] + b"\xff",
        data + b"\x00",
    ]

    with pytest.raises(TraceRefused):
        decode_trace(data, digest="0" * 64)
    for malformed in corrupt:
        with pytest.raises(TraceRefused):
            decode_trace(malformed, digest=sha256(malformed).hexdigest())


@pytest.mark.parametrize("escaped", [False, True])
def test_registered_forms_split_at_scan_boundary_before_clipping(escaped: bool) -> None:
    registry = SecretRegistry()
    registered = 'kora-test-🌲"\nvalue'
    registry.register(registered)
    spelling = json.dumps(registered)[1:-1] if escaped else registered
    data = b"a" * (MAX_CHUNK_BYTES - 4) + spelling.encode() + b"more"
    writer = TraceWriter(registry=registry, max_bytes=1024)

    writer.append(
        "assistant", "candidate", (data[i : i + 3] for i in range(0, len(data), 3))
    )
    trace = writer.finish()

    assert trace.summary.masked
    assert (
        trace.summary.availability == trace.summary.raw_output_availability == "masked"
    )
    assert trace.candidates[0].text == MASK
    assert trace.candidates[0].source_bytes == len(data)
    assert trace.candidates[0].retained_bytes == len(MASK)
    assert b"kora-test" not in trace.payload


@pytest.mark.parametrize(
    "token",
    [b"AKIA" + b"Q" * 16, b"ghp_" + b"T" * 36, b"Bearer " + b"a" * 32],
)
def test_scanner_masks_split_credentials_and_refuses_unmasked_ingest(
    token: bytes,
) -> None:
    writer = TraceWriter()
    prefix = b"a" * (MAX_CHUNK_BYTES - 5) + b" "
    clean = candidate(b"x" * len(token))
    forged = clean.payload[: -len(token)] + token

    writer.append("assistant", "candidate", [prefix, token[:6], token[6:]])
    trace = writer.finish()

    assert trace.candidates[0].masked
    assert trace.candidates[0].text == MASK
    assert token[:4] not in trace.payload
    with pytest.raises(TraceRefused):
        decode_trace(forged, digest=sha256(forged).hexdigest())


def test_registered_values_are_checked_again_on_ingest_and_across_records() -> None:
    registry = SecretRegistry()
    registered = "known-at-ingest"
    writer = TraceWriter()
    writer.append("assistant", "candidate", [b"known-"])
    writer.append("assistant", "candidate", [b"at-ingest"])
    trace = writer.finish()

    registry.register(registered)

    with pytest.raises(TraceRefused):
        decode_trace(trace.payload, digest=trace.digest, registry=registry)
    assert registered not in repr(trace)


def test_invalid_utf8_after_clipping_refuses_the_whole_field() -> None:
    writer = TraceWriter(max_bytes=1024)

    with pytest.raises(TraceRefused):
        writer.append("assistant", "candidate", [b"x" * 4096, b"\xf0\x9f"])

    assert writer.finish().summary.availability == "unavailable"


@pytest.mark.asyncio
async def test_cancelling_a_page_releases_the_storage_read() -> None:
    trace = candidate(b"output")
    entered = asyncio.Event()
    released = asyncio.Event()
    wait = asyncio.Event()

    async def read(offset: int, length: int) -> bytes:
        try:
            entered.set()
            await wait.wait()
            return trace.payload[offset : offset + length]
        finally:
            released.set()

    operation = asyncio.create_task(read_trace_page(trace.index, read, "raw_output"))
    await entered.wait()
    operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation

    assert released.is_set()


@pytest.mark.asyncio
async def test_expanded_control_characters_stay_inside_response_budget() -> None:
    trace = candidate(bytes(DEFAULT_MAX_TRACE_BYTES))
    store = Ranges(trace.payload)

    page = await read_trace_page(
        trace.index, store.read, "raw_output", max_bytes=DEFAULT_MAX_TRACE_BYTES
    )

    assert page.candidate is not None
    assert page.next_offset is not None
    assert len(json.dumps(page.candidate.text)) < 1_048_576
    assert len(store.calls) == 2


def test_missing_tool_call_is_a_gap_even_for_direct_writers() -> None:
    writer = TraceWriter()
    writer.append("tool", "tool_result", (), call_id="orphan", is_error=True)

    trace = writer.finish()

    assert trace.summary.gaps_detected
    assert not trace.summary.truncated
    assert trace.summary.candidate_count == 0
    assert trace.turns[0].is_error


def test_registration_after_writer_creation_masks_before_cutoff() -> None:
    registry = SecretRegistry()
    writer = TraceWriter(registry=registry, max_bytes=1024)
    cutoff = candidate(b"x" * 1100, cap=1024).summary.retained_bytes
    registered = "registered-before-inference"
    registry.register(registered)

    writer.append(
        "assistant",
        "candidate",
        [b"x" * (cutoff - 10), registered.encode(), b"y" * 200],
    )
    trace = writer.finish()

    assert trace.summary.masked
    assert trace.turns[0].text == MASK
    assert b"registered" not in trace.payload


def test_registry_change_inside_stream_refuses_the_field() -> None:
    registry = SecretRegistry()
    writer = TraceWriter(registry=registry)

    def changing() -> Iterator[bytes]:
        yield b"x" * MAX_CHUNK_BYTES
        registry.register("new-registration")
        yield b"new-registration"

    with pytest.raises(TraceRefused):
        writer.append("assistant", "candidate", changing())

    assert not writer.finish().turns
