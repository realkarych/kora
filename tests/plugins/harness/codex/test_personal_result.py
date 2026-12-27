import asyncio
import re
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from kora.ir.node import ErrorClass
from kora.ir.validation_diagnosis import JsonType, ValidationDiagnosis
from kora.plugins.harness.codex.app_server_usage import ConfirmedUsage, TokenCounts
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn, run_chatgpt_turn
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.personal_result import (
    PersonalResult,
    PersonalResultError,
    PersonalUsageSink,
    prepare_personal_result,
)
from kora.plugins.harness.codex.terminal_result import TerminalResult
from kora.plugins.harness.codex.usage_events import CodexUsageEvents, UsageStamp
from kora.protocols.harness import OutputCandidate, ResultData
from kora.runner.session_result import digest_of
from kora.runner.usage import UsageLedger
from kora.testing.local import TESTING_PRICE_TABLE
from tests.plugins.harness.codex.test_app_server_output import (
    item,
    terminal_frame,
    terminal_params,
)
from tests.plugins.harness.codex.test_app_server_turn import TURN, frame
from tests.plugins.harness.codex.test_app_server_usage import FIRST, notice
from tests.plugins.harness.codex.test_chatgpt import HOME, SCRATCH, WORKSPACE, begin
from tests.plugins.harness.codex.test_selected_startup import THREAD_ID
from tests.plugins.harness.codex.wire_fixture import future_deadline, wire

CANARY = "private-summary"
ANSWER = OutputCandidate(source="result_text", value={"topic": CANARY})
SUCCESS = ResultData(subtype="codex_completed", is_error=False, terminal_reason=None)
TERMINAL = TerminalResult(SUCCESS, None, None, ANSWER, None)
TURN_RESULT = ChatGPTTurn("fixture", TERMINAL, None, False)


def prepare(
    turn: ChatGPTTurn,
    ledger: UsageLedger,
    *,
    attempt_id: str = "attempt-1",
    request_digest: str = digest_of(b"request"),
) -> PersonalResult:
    return prepare_personal_result(
        turn,
        ledger,
        attempt_id=attempt_id,
        node_path="triage",
        worker_id="local-worker",
        price=TESTING_PRICE_TABLE,
        duration_ms=271,
        request_digest=request_digest,
    )


@pytest.mark.asyncio
async def test_personal_turn_binds_subscription_usage_and_result_once() -> None:
    sink = PersonalUsageSink()
    usage = notice(FIRST, thread_id=THREAD_ID, turn_id=TURN)
    tokens = frame({"method": usage.method, "params": usage.params})
    answer = terminal_frame(
        terminal_params([item('{"topic":"billing"}')], thread=THREAD_ID, turn=TURN)
    )
    async with wire() as connection:
        task = connection.start(
            run_chatgpt_turn(
                connection.rpc,
                home=HOME,
                workspace=WORKSPACE,
                scratch=SCRATCH,
                prompt="Classify",
                output_schema={"type": "object"},
                deadline=future_deadline(),
                sink=sink,
                source_time=lambda: datetime(2026, 12, 16, tzinfo=UTC),
                next_usage_stamp=lambda: UsageStamp("subscription-1", 1),
                stop=asyncio.Event(),
            )
        )
        await begin(connection)
        await connection.send(tokens, tokens, answer)
        turn = await task

    result = prepare(turn, sink.ledger)
    replayed = prepare(turn, sink.ledger)

    assert replayed == result
    assert result.summary == {"topic": "billing"}
    assert re.fullmatch("[0-9a-f]{64}", result.source_binding_digest)
    (row,) = result.usage
    assert row.model == "fixture"
    assert row.billing_class == "subscription"
    assert (row.input_tokens, row.cached_input_tokens, row.cache_creation_tokens) == (
        50,
        20,
        30,
    )
    assert (row.output_tokens, row.reasoning_tokens) == (10, 4)
    assert result.usage_coverage.completeness == "partial"
    assert result.session == {
        "metadata": {
            "harness": "codex",
            "installed_version": CODEX_VERSION,
            "session_id": None,
            "billing_class": "subscription",
            "usage": [
                row.model_dump(mode="json", exclude={"source"}) | {"usd_estimate": None}
            ],
            "usage_coverage": result.usage_coverage.model_dump(mode="json"),
            "price_table_id": TESTING_PRICE_TABLE.id,
            "turns": 1,
            "duration_ms": 271,
            "stop_reason": "completed",
            "provenance": {"worker_id": "local-worker", "image_digest": None},
        },
        "denials": {"items": [], "total": 0, "complete": True},
        "transcript": {"capture": "unavailable"},
    }
    with pytest.raises(PersonalResultError):
        prepare(replace(turn, model="different"), sink.ledger)
    with pytest.raises(PersonalResultError):
        prepare(turn, UsageLedger())


def test_source_binds_request_attempt_and_detached_summary_without_usage() -> None:
    ledger = UsageLedger()

    first = prepare(TURN_RESULT, ledger)
    other = prepare(TURN_RESULT, ledger, attempt_id="attempt-2")
    changed = prepare(TURN_RESULT, ledger, request_digest=digest_of(b"other"))
    first.summary.clear()

    assert first.usage == ()
    assert first.usage_coverage.completeness == "unavailable"
    assert other.summary == {"topic": CANARY}
    assert len({item.source_binding_digest for item in (first, other, changed)}) == 3
    assert CANARY not in repr(other)


def test_partial_counts_preserve_known_fields_and_gaps() -> None:
    sink = PersonalUsageSink()
    counts = TokenCounts(100, 20, None, 10, 4)
    turn = replace(TURN_RESULT, tokens=counts, usage_gap=True)
    events = CodexUsageEvents(
        sink,
        message_id="codex-chatgpt-turn",
        next_stamp=lambda: UsageStamp("subscription-1", 1),
        billing_class="subscription",
        model=turn.model,
    )
    events.observe(ConfirmedUsage(counts, datetime(2026, 12, 16, tzinfo=UTC), False))

    result = prepare(turn, sink.ledger)

    (row,) = result.usage
    assert row.known_token_fields == {
        "cached_input_tokens",
        "output_tokens",
        "reasoning_tokens",
    }
    assert (row.cached_input_tokens, row.output_tokens, row.reasoning_tokens) == (
        20,
        10,
        4,
    )
    assert result.usage_coverage.observation_gap
    assert result.usage_coverage.completeness == "partial"
    with pytest.raises(PersonalResultError):
        prepare(replace(turn, tokens=replace(counts, output_tokens=11)), sink.ledger)


@pytest.mark.parametrize(
    "terminal",
    [
        replace(
            TERMINAL, data=SUCCESS.model_copy(update={"subtype": "codex_interrupted"})
        ),
        replace(TERMINAL, data=SUCCESS.model_copy(update={"subtype": "codex_failed"})),
        replace(TERMINAL, data=SUCCESS.model_copy(update={"is_error": True})),
        replace(
            TERMINAL, data=SUCCESS.model_copy(update={"terminal_reason": "failure"})
        ),
        replace(TERMINAL, output=None),
        replace(TERMINAL, output_diagnostic="output_missing"),
        replace(TERMINAL, http_status=429),
        replace(TERMINAL, output=OutputCandidate(source="structured_output", value={})),
        replace(TERMINAL, output=OutputCandidate(source="result_text", value=[CANARY])),
        replace(TERMINAL, output=OutputCandidate(source="result_text", value=None)),
    ],
)
def test_personal_result_rejects_incomplete_or_inconsistent_answers(
    terminal: TerminalResult,
) -> None:
    turn = replace(TURN_RESULT, result=terminal)

    with pytest.raises(PersonalResultError) as error:
        prepare(turn, UsageLedger())

    assert not error.value.args
    assert error.value.__context__ is None


@pytest.mark.parametrize(
    ("value", "actual"),
    [
        ([CANARY], "array"),
        (CANARY, "string"),
        (False, "boolean"),
        (None, "null"),
        (23, "integer"),
        (2.5, "number"),
    ],
    ids=["array", "string", "boolean", "null", "integer", "number"],
)
def test_non_object_result_text_reports_only_the_root_type(
    value: object, actual: JsonType
) -> None:
    output = OutputCandidate(source="result_text", value=value)
    turn = replace(TURN_RESULT, result=replace(TERMINAL, output=output))

    with pytest.raises(PersonalResultError) as error:
        prepare(turn, UsageLedger())

    assert error.value.error_class == ErrorClass.ARTIFACT_INVALID
    assert error.value.diagnosis == ValidationDiagnosis(
        stage="schema", rule="type", instance_path="", expected="object", actual=actual
    )
    assert not error.value.args
    assert error.value.__context__ is None
    assert CANARY not in repr(error.value.diagnosis)


@pytest.mark.parametrize(
    "terminal",
    [
        replace(
            TERMINAL, output=OutputCandidate(source="structured_output", value=[CANARY])
        ),
        replace(
            TERMINAL,
            output=OutputCandidate(source="result_text", value=[CANARY]),
            http_status=429,
        ),
        replace(
            TERMINAL,
            output=OutputCandidate(source="result_text", value=[CANARY]),
            output_diagnostic="output_missing",
        ),
    ],
)
def test_invalid_result_metadata_precludes_a_type_diagnosis(
    terminal: TerminalResult,
) -> None:
    turn = replace(TURN_RESULT, result=terminal)

    with pytest.raises(PersonalResultError) as error:
        prepare(turn, UsageLedger())

    assert error.value.diagnosis is None
    assert error.value.__context__ is None
    assert not error.value.args


def test_invalid_request_binding_is_refused_without_content() -> None:
    ledger = UsageLedger()

    with pytest.raises(PersonalResultError) as error:
        prepare(TURN_RESULT, ledger, request_digest=CANARY)

    assert not error.value.args
    assert error.value.__context__ is None


def test_usage_sink_rejects_invalid_observations_without_content() -> None:
    sink = PersonalUsageSink()

    with pytest.raises(PersonalResultError) as error:
        sink.emit("usage", {"billing_class": CANARY})

    assert error.value.__context__ is None
    assert not error.value.args
    assert sink.ledger.rows() == ()
