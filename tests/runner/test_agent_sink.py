import asyncio
import json
from enum import Enum
from pathlib import Path
from typing import Annotated, Final, Literal, get_args, get_origin

import pytest
from pydantic import BaseModel

from kora.conformance.capture import Capture
from kora.ir.cost import Money
from kora.ir.json import CanonicalBudget, JsonObject, spend_string
from kora.ir.vcs_ref_json import canonical_bytes
from kora.observability.redaction import MASK, SecretRegistry
from kora.protocols.errors import KoraProtocolError
from kora.protocols.harness import EVENT_ADAPTER, MAX_TEXT_BYTES, NormalisedEvent
from kora.protocols.identity_records import MAX_COUNT
from kora.protocols.secret_value import registered_forms
from kora.protocols.time import SystemClock
from kora.runner.calls import TRACKING_CEILING
from kora.runner.journal import JournalAppendOutcome, RunningJournal
from kora.runner.liveness import watch_liveness
from kora.runner.sink import (
    ADAPTER_KINDS,
    IDENTIFIER_FIELDS,
    MAX_ERROR_EVENTS,
    MAX_RECORD_BYTES,
    QUEUE_RECORDS,
    TEXT_FIELDS,
    Liveness,
    RunnerSink,
)
from tests.plugins.harness.fake.fake_support import observation
from tests.runner.agent_support import (
    FailingWriter,
    HeldWriter,
    SteppedClock,
    drained,
    private_directory,
    run,
    sink_for,
)

SUPERVISOR_KINDS: Final[tuple[str, ...]] = (
    "phase",
    "runner.started",
    "runner.candidate_started",
    "runner.outputs_sealed",
    "runner.quiescence",
    "runner.retired",
    "runner.journal_gap",
    "runner.cap_reached",
    "runner.session_spec",
    "runner.session_result",
    "runner.session_failed",
    "runtime.retired_without_runner",
    "transfer.materialised",
    "transfer.rejected",
    "control.attached",
    "control.detached",
    "control.auth_failed",
    "dispatcher.quiescence",
    "output",
    "command_exited",
)
ADMITTED_VALUE: Final[str] = "kora-dummy-secret-7f3a"
SHORT_VALUE: Final[str] = "k0r4s3cr"


def turn(text: str | None = None, message_id: str = "m1") -> JsonObject:
    data: JsonObject = {"message_id": message_id, "truncated": False}
    if text is not None:
        data["text"] = text
    return data


def journal_lines(root: Path) -> list[bytes]:
    return (root / "journal.jsonl").read_bytes().splitlines()


def journal_records(root: Path) -> list[JsonObject]:
    return [json.loads(line) for line in journal_lines(root)]


def canonical_text_size(text: str) -> int:
    budget = CanonicalBudget(MAX_TEXT_BYTES)
    spend_string(budget, text, "text", 0)
    return MAX_TEXT_BYTES - budget.remaining


def test_adapter_cannot_emit_supervisor_kinds(tmp_path: Path) -> None:
    attempt = private_directory(tmp_path / "attempt")
    journal = RunningJournal(attempt, SystemClock())

    async def emitted() -> tuple[list[KoraProtocolError], tuple[bool, bool]]:
        sink = sink_for(journal)
        refusals: list[KoraProtocolError] = []
        for kind in SUPERVISOR_KINDS:
            with pytest.raises(KoraProtocolError) as raised:
                sink.emit(kind, {"omitted": 1})
            refusals.append(raised.value)
        sink.emit("turn", turn())
        return refusals, await drained(sink)

    refusals, complete = run(emitted())
    journal.close()

    assert {error.code for error in refusals} == {"event_kind_refused"}
    assert all(error.__cause__ is None for error in refusals)
    assert all(error.__suppress_context__ for error in refusals)
    assert all(error.details == {} for error in refusals)
    assert [record["kind"] for record in journal_records(tmp_path / "attempt")] == [
        "turn"
    ]
    assert complete == (True, True)


def test_journal_backpressure_never_blocks_held_writer() -> None:
    writer = HeldWriter()

    async def emitted() -> tuple[int, str | None, tuple[bool, bool]]:
        sink = sink_for(writer, max_events=QUEUE_RECORDS)
        sink.emit("turn", turn(message_id="m0"))
        assert await asyncio.to_thread(writer.entered.wait, 10)
        for index in range(QUEUE_RECORDS + 100):
            sink.emit("turn", turn(message_id=f"m{index + 1}"))
        omitted = sink.omitted()
        cause = sink.enforcement().cause
        writer.gate.set()
        return omitted, cause, await drained(sink)

    omitted, cause, complete = run(emitted())

    kinds = [kind for kind, _ in writer.appended]
    assert omitted == 100
    assert cause == "max_events"
    assert kinds.count("turn") == QUEUE_RECORDS + 1
    assert kinds[-1] == "runner.journal_gap"
    assert writer.appended[-1][1] == {"omitted": 100}
    assert complete == (False, True)


def test_journal_backpressure_never_blocks_byte_bound() -> None:
    writer = HeldWriter()
    text = "x" * (MAX_TEXT_BYTES - 2)

    async def emitted() -> tuple[int, tuple[bool, bool]]:
        sink = sink_for(writer)
        sink.emit("turn", turn())
        assert await asyncio.to_thread(writer.entered.wait, 10)
        for _ in range(80):
            sink.emit("turn", turn(text))
        omitted = sink.omitted()
        writer.gate.set()
        return omitted, await drained(sink)

    omitted, complete = run(emitted())

    turns = [kind for kind, _ in writer.appended if kind == "turn"]
    assert 0 < omitted < 80
    assert len(turns) + omitted == 81
    assert writer.appended[-1] == ("runner.journal_gap", {"omitted": omitted})
    assert complete == (False, True)


def test_journal_backpressure_never_blocks_failing_writer() -> None:
    writer = FailingWriter()

    async def emitted() -> tuple[str, str | None, int, tuple[bool, bool]]:
        sink = sink_for(writer)
        sink.emit("turn", turn())
        cause = await sink.termination()
        sink.emit("turn", turn(message_id="m2"))
        return cause, sink.enforcement().cause, sink.omitted(), await drained(sink)

    cause, enforced, omitted, complete = run(emitted())

    assert cause == "journal_unavailable"
    assert enforced == "journal_unavailable"
    assert omitted == 2
    assert writer.attempts == 1
    assert complete == (False, True)


def test_journal_backpressure_never_blocks_closed_journal(tmp_path: Path) -> None:
    attempt = private_directory(tmp_path / "attempt")
    journal = RunningJournal(attempt, SystemClock())
    journal.close()

    async def emitted() -> str:
        sink = sink_for(journal)
        sink.emit("turn", turn())
        cause = await sink.termination()
        await drained(sink)
        return cause

    assert run(emitted()) == "journal_unavailable"


def test_journal_backpressure_never_blocks_journal_closed_after_fence(
    tmp_path: Path,
) -> None:
    attempt = private_directory(tmp_path / "attempt")
    journal = RunningJournal(attempt, SystemClock())

    async def emitted() -> tuple[str | None, tuple[bool, bool]]:
        sink = sink_for(journal)
        sink.terminate("cancel")
        sink.fence()
        journal.close()
        sink.emit("turn", turn())
        complete = await drained(sink)
        return sink.cause(), complete

    cause, complete = run(emitted())

    assert cause == "cancel"
    assert complete == (False, True)


def test_event_content_is_bounded_and_classified_masking(
    tmp_path: Path, kora_capture: Capture
) -> None:
    attempt = private_directory(tmp_path / "attempt")
    journal = RunningJournal(attempt, SystemClock())
    kora_capture.scope.admit(ADMITTED_VALUE)
    kora_capture.scope.admit(SHORT_VALUE)
    registry = kora_capture.diagnostics.registry
    grown = SHORT_VALUE * ((MAX_TEXT_BYTES - 2) // len(SHORT_VALUE))
    escaped = "\x01" * 20_000

    async def emitted() -> tuple[bool, bool]:
        sink = sink_for(journal, registry)
        sink.emit("turn", turn(f"before {ADMITTED_VALUE} after"))
        sink.emit("turn", turn(grown, "m2"))
        sink.emit(
            "tool_result",
            {
                "tool_use_id": "t1",
                "is_error": False,
                "content": escaped,
                "truncated": False,
            },
        )
        sink.emit(
            "error",
            {"code": "harness_failed", "text": ADMITTED_VALUE, "truncated": False},
        )
        return await drained(sink)

    complete = run(emitted())
    journal.close()

    masked, regrown, cut, error = [
        record["data"] for record in journal_records(tmp_path / "attempt")
    ]
    assert isinstance(masked, dict)
    assert isinstance(regrown, dict)
    assert isinstance(cut, dict)
    assert isinstance(error, dict)
    assert masked["text"] == f"before {MASK} after"
    assert masked["truncated"] is False
    assert regrown["truncated"] is True
    assert isinstance(regrown["text"], str)
    assert regrown["text"].startswith(MASK)
    assert canonical_text_size(regrown["text"]) <= MAX_TEXT_BYTES
    assert cut["truncated"] is True
    assert isinstance(cut["content"], str)
    assert cut["content"] == "\x01" * ((MAX_TEXT_BYTES - 2) // 6)
    assert error["text"] == MASK
    assert (
        ADMITTED_VALUE.encode()
        not in (tmp_path / "attempt" / "journal.jsonl").read_bytes()
    )
    assert complete == (True, True)


def test_event_content_is_bounded_and_classified_record_bound(tmp_path: Path) -> None:
    attempt = private_directory(tmp_path / "attempt")
    journal = RunningJournal(attempt, SystemClock())
    widest = '"' * 256
    text = '"' * ((MAX_TEXT_BYTES - 2) // 2)

    async def emitted() -> tuple[bool, bool]:
        sink = sink_for(journal)
        sink.emit(
            "turn",
            {
                "message_id": widest,
                "agent_id": widest,
                "text": text,
                "truncated": False,
            },
        )
        return await drained(sink)

    complete = run(emitted())
    journal.close()

    [line] = journal_lines(tmp_path / "attempt")
    [record] = journal_records(tmp_path / "attempt")
    assert len(line) <= MAX_RECORD_BYTES
    assert len(canonical_bytes(record)) <= MAX_RECORD_BYTES
    assert isinstance(record["data"], dict)
    assert record["data"]["text"] == text
    assert record["data"]["truncated"] is False
    assert complete == (True, True)


def test_event_content_is_bounded_and_classified_error_cap(tmp_path: Path) -> None:
    attempt = private_directory(tmp_path / "attempt")
    journal = RunningJournal(attempt, SystemClock())

    async def emitted() -> tuple[str | None, tuple[bool, bool]]:
        sink = sink_for(journal)
        for _ in range(MAX_ERROR_EVENTS + 5):
            sink.emit("error", {"code": "harness_failed", "truncated": False})
        return sink.enforcement().cause, await drained(sink)

    cause, complete = run(emitted())
    journal.close()

    records = journal_records(tmp_path / "attempt")
    kinds = [record["kind"] for record in records]
    assert kinds.count("error") == MAX_ERROR_EVENTS
    assert records[-1]["kind"] == "runner.cap_reached"
    assert records[-1]["data"] == {"kind": "error_events", "omitted": 5}
    assert cause is None
    assert complete == (True, True)


def test_event_content_is_bounded_and_classified_invalid_event() -> None:
    writer = HeldWriter()
    writer.gate.set()

    async def emitted() -> KoraProtocolError:
        sink = sink_for(writer)
        with pytest.raises(KoraProtocolError) as raised:
            sink.emit("turn", {"message_id": "m1", "text": 7, "truncated": False})
        await drained(sink)
        return raised.value

    refusal = run(emitted())

    assert refusal.code == "event_refused"
    assert refusal.__cause__ is None
    assert writer.appended == []


def test_termination_survives_a_cancelled_waiter() -> None:
    writer = HeldWriter()
    writer.gate.set()

    async def waited() -> tuple[str, str]:
        sink = sink_for(writer)
        abandoned = asyncio.ensure_future(sink.termination())
        asyncio.get_running_loop().call_soon(abandoned.cancel)
        await asyncio.wait({abandoned})
        sink.terminate("cancel")
        sink.terminate("journal_unavailable")
        first = await sink.termination()
        second = await sink.termination()
        await drained(sink)
        return first, second

    assert run(waited()) == ("cancel", "cancel")


def test_journal_backpressure_never_blocks_absent_after_gap() -> None:
    writer = HeldWriter(JournalAppendOutcome.ABSENT)
    emitted_records = QUEUE_RECORDS + 4

    async def emitted() -> tuple[int, str, tuple[bool, bool]]:
        sink = sink_for(writer)
        sink.emit("turn", turn(message_id="m0"))
        assert await asyncio.to_thread(writer.entered.wait, 10)
        for index in range(emitted_records - 1):
            sink.emit("turn", turn(message_id=f"m{index + 1}"))
        writer.gate.set()
        cause = await sink.termination()
        return sink.omitted(), cause, await drained(sink)

    omitted, cause, complete = run(emitted())

    assert omitted == emitted_records
    assert cause == "journal_unavailable"
    assert complete == (False, True)


def test_event_content_is_bounded_and_classified_straddling_secret(
    tmp_path: Path, kora_capture: Capture
) -> None:
    attempt = private_directory(tmp_path / "attempt")
    journal = RunningJournal(attempt, SystemClock())
    kora_capture.scope.admit(ADMITTED_VALUE)
    kept = MAX_TEXT_BYTES - 2
    prefix = "a" * (kept - 8)
    text = prefix + ADMITTED_VALUE + "b" * 20_000

    async def emitted() -> tuple[bool, bool]:
        sink = sink_for(journal, kora_capture.diagnostics.registry)
        sink.emit("turn", turn(text))
        return await drained(sink)

    complete = run(emitted())
    journal.close()

    [record] = journal_records(tmp_path / "attempt")
    assert record["data"] == {
        "message_id": "m1",
        "agent_id": None,
        "text": (prefix + MASK)[:kept],
        "truncated": True,
    }
    assert ADMITTED_VALUE[:8].encode() not in journal_lines(tmp_path / "attempt")[0]
    assert complete == (True, True)


def test_event_content_is_bounded_and_classified_dense_secret(
    tmp_path: Path, kora_capture: Capture
) -> None:
    attempt = private_directory(tmp_path / "attempt")
    journal = RunningJournal(attempt, SystemClock())
    dense = "s3cr" * 500
    kora_capture.scope.admit(dense)
    text = dense * 200 + " tail-content-xyz"

    async def emitted() -> tuple[bool, bool]:
        sink = sink_for(journal, kora_capture.diagnostics.registry)
        sink.emit("turn", turn(text))
        return await drained(sink)

    complete = run(emitted())
    journal.close()

    [record] = journal_records(tmp_path / "attempt")
    assert isinstance(record["data"], dict)
    assert record["data"]["truncated"] is True
    assert "tail-content-xyz" not in str(record["data"]["text"])
    assert dense not in str(record["data"]["text"])
    assert complete == (True, True)


@pytest.mark.asyncio
async def test_liveness_advances_before_error_cap_and_ignores_invalid_events() -> None:
    writer = HeldWriter()
    writer.gate.set()
    clock = SteppedClock()
    sink = RunnerSink(writer, SecretRegistry(), clock, None, 60_000_000_000)

    try:
        for _ in range(MAX_ERROR_EVENTS):
            sink.emit("error", {"code": "harness_failed", "truncated": False})
        await clock.advance_to(10)
        sink.emit("error", {"code": "harness_failed", "truncated": False})
        capped = sink.liveness()
        await clock.advance_to(20)
        with pytest.raises(KoraProtocolError):
            sink.emit("turn", {"message_id": 1})
        invalid = sink.liveness()
        sink.observe_dropped("sdk_message")
        dropped = sink.liveness()
    finally:
        await drained(sink)

    assert capped.last_event_ns == 10
    assert invalid == capped
    assert dropped.last_event_ns == 20
    assert not dropped.calls_open


class NearSaturationSink(RunnerSink):
    def seed_turn_before_saturation(self) -> None:
        with self._state:
            self._dropped["turn"] = MAX_COUNT - 1


@pytest.mark.asyncio
async def test_dropped_observations_use_bounded_non_journal_counters() -> None:
    writer = HeldWriter()
    writer.gate.set()
    clock = SteppedClock()
    sink = NearSaturationSink(writer, SecretRegistry(), clock, None, 60_000_000_000)

    try:
        assert sink.dropped_observations() == ()
        for kind in ADAPTER_KINDS:
            sink.observe_dropped(kind)
        for index in range(256):
            sink.observe_dropped(f"unknown-{index}")
        await clock.advance_to(42)
        sink.observe_dropped("discarded-observation" * 1000)
        assert sink.liveness().last_event_ns == 42
        observed = sink.dropped_observations()
        assert len(observed) == 11
        assert dict(observed) == {
            **dict.fromkeys(ADAPTER_KINDS, 1),
            "other": 257,
        }

        sink.seed_turn_before_saturation()
        sink.observe_dropped("turn")
        assert dict(sink.dropped_observations())["turn"] == MAX_COUNT
        sink.observe_dropped("turn")
        assert dict(sink.dropped_observations())["turn"] == MAX_COUNT
        assert sink.omitted() == 0
        assert sink.cause() is None
    finally:
        complete = await drained(sink)

    assert complete == (True, True)
    assert writer.appended == []


@pytest.mark.parametrize("closed_by", ["tool_result", "permission_denied"])
@pytest.mark.asyncio
async def test_last_open_call_closure_wakes_liveness(closed_by: str) -> None:
    writer = HeldWriter()
    writer.gate.set()
    clock = SteppedClock()
    sink = RunnerSink(writer, SecretRegistry(), clock, None, 60_000_000_000)
    call: JsonObject = {"tool": "Bash", "tool_use_id": "c1", "output_channel": False}
    sink.emit("tool_call", call)
    sink.emit("tool_call", {**call, "tool_use_id": "c2"})
    timer = asyncio.create_task(
        watch_liveness(sink, clock, 60_000_000_000, None, lambda: False)
    )

    try:
        await clock.advance_to(70_000_000_000)
        sink.emit(
            "tool_result", {"tool_use_id": "c1", "is_error": False, "truncated": False}
        )
        one_open = sink.liveness().calls_open
        closing: JsonObject = (
            {"tool_use_id": "c2", "is_error": False, "truncated": False}
            if closed_by == "tool_result"
            else {
                "tool": "Bash",
                "tool_use_id": "c2",
                "source": "harness",
                "code": "harness_rule",
            }
        )
        sink.emit(closed_by, closing)
        await clock.requested(130_000_000_000)
        await clock.advance_to(130_000_000_000)
        cause = await sink.termination()
        await timer
    finally:
        timer.cancel()
        await asyncio.gather(timer, return_exceptions=True)
        await drained(sink)

    assert one_open
    assert not sink.liveness().calls_open
    assert cause == "stall"


@pytest.mark.asyncio
async def test_writer_progress_closes_full_episode() -> None:
    writer = HeldWriter()
    clock = SteppedClock()
    sink = RunnerSink(writer, SecretRegistry(), clock, None, 90_000_000_000)

    try:
        sink.emit("turn", turn())
        barrier = asyncio.create_task(sink.settle(10_000_000_000))
        assert await asyncio.to_thread(writer.entered.wait, 10)
        for _ in range(QUEUE_RECORDS + 1):
            sink.emit("turn", turn())
        full = sink.liveness()
        await sink.changed()
        timer = asyncio.create_task(
            watch_liveness(sink, clock, 90_000_000_000, None, lambda: False)
        )
        await clock.requested(30_000_000_000)
        await clock.advance_to(29_000_000_000)
        writer.gate.set()
        await barrier
        await sink.settle(89_000_000_000)
        recovered = sink.liveness()
        await clock.advance_to(30_000_000_000)
        await clock.requested(90_000_000_000)
        cause = sink.cause()
        sink.terminate("cancel")
        await timer
    finally:
        writer.gate.set()
        await drained(sink)

    assert full.full_since_ns == 0
    assert recovered.full_since_ns is None
    assert cause is None


@pytest.mark.asyncio
async def test_open_call_tracking_stays_bounded_during_termination() -> None:
    writer = HeldWriter()
    sink = RunnerSink(writer, SecretRegistry(), SystemClock(), None, 900_000_000_000)

    try:
        for index in range(TRACKING_CEILING + 1):
            sink.emit(
                "tool_call",
                {"tool": "Bash", "tool_use_id": f"c{index}", "output_channel": False},
            )
        cause = sink.cause()
        for index in range(TRACKING_CEILING):
            sink.emit(
                "tool_result",
                {"tool_use_id": f"c{index}", "is_error": False, "truncated": False},
            )
        calls_open = sink.liveness().calls_open
    finally:
        writer.gate.set()
        await drained(sink)

    assert cause == "max_events"
    assert not calls_open


FIXED_FORMAT_STRING_TYPES: Final[tuple[object, ...]] = (Money,)


def annotation_models(annotation: object) -> set[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return {annotation}
    arguments = get_args(annotation)
    if get_origin(annotation) is Annotated:
        return annotation_models(arguments[0])
    return {model for argument in arguments for model in annotation_models(argument)}


def holds_free_string(annotation: object) -> bool:
    if annotation in FIXED_FORMAT_STRING_TYPES or get_origin(annotation) is Literal:
        return False
    if isinstance(annotation, type):
        return issubclass(annotation, str) and not issubclass(annotation, Enum)
    arguments = get_args(annotation)
    if get_origin(annotation) is Annotated:
        return holds_free_string(arguments[0])
    return any(holds_free_string(argument) for argument in arguments)


def test_event_content_is_bounded_and_classified_identifier_fields_cover_models() -> (
    None
):
    events = annotation_models(NormalisedEvent)
    seen_fields: set[str] = set()
    unclassified: set[tuple[str, str, str]] = set()
    kinds: set[str] = set()

    for event in events:
        kind = str(get_args(event.model_fields["kind"].annotation)[0])
        kinds.add(kind)
        data_models = annotation_models(event.model_fields["data"].annotation)
        pending = set(data_models)
        visited: set[type[BaseModel]] = set()
        while pending:
            model = pending.pop()
            if model in visited:
                continue
            visited.add(model)
            for name, field in model.model_fields.items():
                seen_fields.add(name)
                annotation = field.rebuild_annotation()
                pending.update(annotation_models(annotation))
                if (
                    holds_free_string(annotation)
                    and name not in IDENTIFIER_FIELDS
                    and not (model in data_models and name == TEXT_FIELDS.get(kind))
                ):
                    unclassified.add((kind, model.__name__, name))

    assert len(events) == 10
    assert kinds == ADAPTER_KINDS
    assert unclassified == set()
    assert IDENTIFIER_FIELDS <= seen_fields


@pytest.mark.parametrize(
    ("kind", "field"),
    [
        ("session_started", "session_id"),
        ("session_started", "harness_version"),
        ("session_started", "plugins_digest"),
        ("session_started", "mcp_sources"),
        ("turn", "message_id"),
        ("turn", "agent_id"),
        ("tool_call", "tool_use_id"),
        ("tool_call", "tool"),
        ("tool_call", "agent_id"),
        ("tool_result", "tool_use_id"),
        ("permission_denied", "tool"),
        ("permission_denied", "tool_use_id"),
        ("permission_denied", "pattern"),
        ("usage", "message_id"),
        ("usage", "agent_id"),
        ("usage", "model"),
        ("usage", "observation_id"),
        ("usage", "coverage"),
        ("provider_limited", "model"),
        ("provider_limited", "vendor_group"),
        ("provider_limited", "binding"),
        ("provider_retrying", "model"),
        ("result", "subtype"),
        ("result", "terminal_reason"),
        ("error", "code"),
    ],
)
@pytest.mark.parametrize("spelling", registered_forms('identifier-secret-"\\'))
def test_event_content_is_bounded_and_classified_secret_identifier(
    tmp_path: Path, kora_capture: Capture, kind: str, field: str, spelling: str
) -> None:
    attempt = private_directory(tmp_path / "attempt")
    journal = RunningJournal(attempt, SystemClock())
    kora_capture.scope.admit('identifier-secret-"\\')
    identifier = f"prefix-{spelling}-suffix"
    event_data: dict[str, JsonObject] = {
        "session_started": {
            "session_id": "session",
            "harness_version": "fake-1",
            "billing_class": "api_key",
            "plugins_digest": "sha256:" + "0" * 64,
            "mcp_sources": [],
        },
        "turn": turn(),
        "tool_call": {
            "tool": "Bash",
            "tool_use_id": "clean-call",
            "output_channel": False,
        },
        "tool_result": {
            "tool_use_id": "clean-call",
            "is_error": False,
            "truncated": False,
        },
        "permission_denied": {
            "tool": "Bash",
            "tool_use_id": "clean-call",
            "source": "policy",
            "pattern": "node.deny.0",
            "code": "denied",
        },
        "usage": observation("m1", 1).model_dump(mode="json"),
        "provider_limited": {
            "retry_after": None,
            "scope": "rate",
            "vendor_group": None,
            "model": "model",
            "binding": "binding",
        },
        "provider_retrying": {"model": "model", "retry_number": 1},
        "result": {"subtype": "success", "is_error": False, "terminal_reason": None},
        "error": {"code": "harness_failed", "truncated": False},
    }
    data = event_data[kind]
    constrained_identifiers = {
        "code": "identifier_secret_code",
        "subtype": "identifier_secret_subtype",
        "terminal_reason": "identifier_secret_terminal_reason",
        "plugins_digest": "sha256:" + "a" * 64,
        "pattern": "node.deny.1785",
    }
    if field in constrained_identifiers:
        identifier = constrained_identifiers[field]
        kora_capture.scope.admit(identifier)
    if field == "coverage":
        coverage = data["coverage"]
        assert isinstance(coverage, dict)
        data["coverage"] = {**coverage, "observation_id": identifier}
    elif field == "mcp_sources":
        data[field] = [identifier]
    else:
        data[field] = identifier
    EVENT_ADAPTER.validate_python(
        {"i": 0, "at": SystemClock().now(), "kind": kind, "data": data}
    )
    kora_capture.scope.admit("policy_error")
    fixed_denial: JsonObject = {
        "tool": "Bash",
        "tool_use_id": "clean-call",
        "source": "harness",
        "pattern": None,
        "code": "policy_error",
    }

    async def emitted() -> tuple[
        KoraProtocolError, Liveness, Liveness, int, tuple[bool, bool]
    ]:
        sink = sink_for(journal, kora_capture.diagnostics.registry)
        before = sink.liveness()
        try:
            with pytest.raises(KoraProtocolError) as raised:
                sink.emit(kind, data)
            after = sink.liveness()
            omitted = sink.omitted()
            sink.emit("permission_denied", fixed_denial)
            return raised.value, before, after, omitted, await drained(sink)
        finally:
            sink.close()

    try:
        refusal, before, after, omitted, complete = run(emitted())
    finally:
        journal.close()
        attempt.close()

    assert after == before
    assert omitted == 0
    assert refusal.code == "event_refused"
    assert refusal.details == {}
    assert refusal.__cause__ is None
    assert identifier not in str(refusal)
    records = journal_records(tmp_path / "attempt")
    assert [(record["kind"], record["data"]) for record in records] == [
        ("permission_denied", fixed_denial)
    ]
    assert complete == (True, True)
