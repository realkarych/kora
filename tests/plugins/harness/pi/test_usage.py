import pytest

from kora.ir.cost import MAX_TOKEN
from kora.ir.json import JsonObject, JsonValue
from kora.plugins.harness.pi.usage import PiUsage

NONCE = "0123456789abcdef0123456789abcdef"
MODEL = "claude-sonnet-5-5"
TIME_1 = "2026-12-19T12:00:00.000Z"
TIME_2 = "2026-12-19T12:00:01.000Z"


def _frame(
    stage: str,
    *,
    response: JsonValue = 1,
    model: JsonValue = MODEL,
    gap: JsonValue = False,
    observed_at: JsonValue = TIME_1,
    **extra: JsonValue,
) -> JsonObject:
    base: JsonObject = {
        "kind": "usage",
        "response": response,
        "model": model,
        "stage": stage,
        "gap": gap,
        "observed_at": observed_at,
    }
    return base | extra


def test_complete_single_response_settles_with_price_table_api_key() -> None:
    usage = PiUsage(NONCE, MODEL)

    assert usage.accept(
        _frame(
            "start",
            input_tokens=10,
            cache_creation_tokens=6,
            cache_5m=2,
            cache_1h=4,
        )
    )
    assert usage.accept(
        _frame(
            "delta",
            input_tokens=10,
            cached_input_tokens=3,
            cache_creation_tokens=6,
            output_tokens=8,
            reasoning_tokens=2,
            cache_5m=2,
            cache_1h=4,
        )
    )
    assert usage.accept(_frame("end"))
    partial_rows, partial = usage.snapshot(False)
    settled_rows, settled = usage.snapshot(True)

    assert usage.message_id() == f"pi-{NONCE}-1"
    assert len(partial_rows) == 1
    assert partial.completeness == "partial"
    assert not partial.observation_gap
    (row,) = settled_rows
    assert row.basis == "price_table"
    assert row.billing_class == "api_key"
    assert row.input_tokens == 10
    assert row.cached_input_tokens == 3
    assert row.cache_creation_tokens == 6
    assert row.output_tokens == 8
    assert row.reasoning_tokens == 2
    assert row.cache_creation_by_ttl == {"5m": 2, "1h": 4}
    assert row.known_token_fields == frozenset(
        {
            "input_tokens",
            "cached_input_tokens",
            "cache_creation_tokens",
            "output_tokens",
            "reasoning_tokens",
        }
    )
    assert settled.completeness == "complete"
    assert not settled.observation_gap
    assert not settled.attribution_gap


def test_empty_usage_snapshot_is_unavailable_without_gap() -> None:
    usage = PiUsage(NONCE, MODEL)

    rows, coverage = usage.snapshot(True)

    assert rows == ()
    assert coverage.completeness == "unavailable"
    assert coverage.observation_id is None
    assert coverage.observation_sequence is None
    assert not coverage.observation_gap


def test_note_gap_prevents_settling_to_complete() -> None:
    usage = PiUsage(NONCE, MODEL)
    assert usage.accept(_frame("start", input_tokens=5))
    assert usage.accept(_frame("delta", output_tokens=7))
    assert usage.accept(_frame("end"))

    usage.note_gap()
    rows, coverage = usage.snapshot(True)

    assert len(rows) == 1
    assert coverage.completeness == "partial"
    assert coverage.observation_gap


def test_progress_frames_require_installed_mode_stage_and_budget() -> None:
    standard = PiUsage(NONCE, MODEL, installed=False)
    installed = PiUsage(NONCE, MODEL, installed=True)
    progress: JsonObject = {
        "kind": "usage",
        "response": 1,
        "model": MODEL,
        "stage": "progress",
    }

    assert not standard.accept(progress)
    assert not installed.accept(progress)
    assert installed.accept(_frame("start", input_tokens=4))
    assert not installed.accept({**progress, "gap": False})
    assert not installed.accept({**progress, "model": "other-model"})
    assert not installed.accept({**progress, "response": True})
    assert all(installed.accept(progress) for _ in range(4096))
    exhausted = installed.accept(progress)

    assert not exhausted


@pytest.mark.parametrize(
    "frame",
    [
        _frame("start", model="unexpected-model", input_tokens=1),
        _frame("start", response=2, input_tokens=1),
        _frame("start", response=True, input_tokens=1),
        _frame("delta", input_tokens=1),
        _frame("start", gap="false", input_tokens=1),
        _frame("start", unexpected=1),
        _frame("start", observed_at="not-a-timestamp"),
        _frame("start", observed_at="2026-02-30T00:00:00.000Z"),
        _frame("start", observed_at=None, input_tokens=1),
    ],
    ids=[
        "wrong-model",
        "wrong-response",
        "bool-response",
        "wrong-stage",
        "non-bool-gap",
        "extra-field",
        "bad-timestamp-format",
        "invalid-calendar-date",
        "missing-timestamp-for-accepted-count",
    ],
)
def test_accept_rejects_malformed_frames(frame: JsonObject) -> None:
    usage = PiUsage(NONCE, MODEL)

    accepted = usage.accept(frame)

    assert not accepted


def test_rejected_delta_leaves_stage_counts_and_coverage_unchanged() -> None:
    usage = PiUsage(NONCE, MODEL)
    assert usage.accept(_frame("start", input_tokens=5))
    missing_time = _frame("delta", output_tokens=9, gap=True, observed_at=None)

    first_attempt = usage.accept(missing_time)
    retried = usage.accept(_frame("delta", output_tokens=3, observed_at=TIME_2))
    ended = usage.accept(_frame("end", observed_at=TIME_2))
    rows, coverage = usage.snapshot(True)

    assert not first_attempt
    assert retried
    assert ended
    assert rows[0].output_tokens == 3
    assert coverage.completeness == "complete"
    assert not coverage.observation_gap


def test_accept_allows_null_observed_at_when_no_counts_accepted() -> None:
    usage = PiUsage(NONCE, MODEL)

    assert usage.accept(_frame("start", observed_at=None))
    assert usage.accept(_frame("delta", observed_at=None))
    assert usage.accept(_frame("end", observed_at=None))
    rows, coverage = usage.snapshot(True)

    assert rows == ()
    assert coverage.completeness == "unavailable"
    assert coverage.observation_gap


def test_end_frame_rejects_extra_fields_gap_or_mismatched_timestamp() -> None:
    usage = PiUsage(NONCE, MODEL)
    assert usage.accept(_frame("start", input_tokens=5, observed_at=TIME_1))
    assert usage.accept(_frame("delta", output_tokens=3, observed_at=TIME_1))

    extra = usage.accept(_frame("end", input_tokens=5, observed_at=TIME_1))
    with_gap = usage.accept(_frame("end", gap=True, observed_at=TIME_1))
    wrong_time = usage.accept(_frame("end", observed_at=TIME_2))
    valid = usage.accept(_frame("end", observed_at=TIME_1))

    assert not extra
    assert not with_gap
    assert not wrong_time
    assert valid


def test_end_notes_gap_when_input_or_delta_output_is_missing() -> None:
    missing_input = PiUsage(NONCE, MODEL)
    assert missing_input.accept(_frame("start", output_tokens=1))
    assert missing_input.accept(_frame("delta", output_tokens=2))
    assert missing_input.accept(_frame("end"))
    missing_output = PiUsage(NONCE, MODEL)
    assert missing_output.accept(_frame("start", input_tokens=3, output_tokens=1))
    assert missing_output.accept(_frame("delta", input_tokens=3))
    assert missing_output.accept(_frame("end"))

    _, input_coverage = missing_input.snapshot(True)
    _, output_coverage = missing_output.snapshot(True)

    assert input_coverage.observation_gap
    assert input_coverage.completeness == "partial"
    assert output_coverage.observation_gap
    assert output_coverage.completeness == "partial"


@pytest.mark.parametrize(
    "bad_delta",
    [
        {"input_tokens": 5},
        {"input_tokens": -1},
        {"input_tokens": True},
        {"reasoning_tokens": 11, "output_tokens": 10},
        {"cache_5m": 1, "cache_1h": None, "cache_creation_tokens": 1},
        {"cache_5m": 2, "cache_1h": 2, "cache_creation_tokens": 5},
    ],
    ids=[
        "decreasing-input",
        "negative-input",
        "bool-count",
        "reasoning-above-output",
        "partial-ttl",
        "ttl-sum-mismatch",
    ],
)
def test_invalid_counts_or_ttl_record_observation_gap(
    bad_delta: JsonObject,
) -> None:
    usage = PiUsage(NONCE, MODEL)
    assert usage.accept(_frame("start", input_tokens=10))

    assert usage.accept(_frame("delta", **bad_delta))
    assert usage.accept(_frame("end"))
    _, coverage = usage.snapshot(True)

    assert coverage.observation_gap
    assert coverage.completeness == "partial"


def test_cache_split_alone_updates_the_observation_for_the_previous_total() -> None:
    usage = PiUsage(NONCE, MODEL)
    assert usage.accept(_frame("start", input_tokens=5, cache_creation_tokens=6))
    split = _frame("delta", cache_5m=2, cache_1h=4, observed_at=TIME_2)

    accepted = usage.accept(split)
    rows, coverage = usage.snapshot(False)

    assert accepted
    assert rows[0].cache_creation_tokens == 6
    assert rows[0].cache_creation_by_ttl == {"5m": 2, "1h": 4}
    assert rows[0].observation_sequence == 1
    assert not coverage.observation_gap


def test_ttl_split_retention_and_non_monotonic_rejection() -> None:
    usage = PiUsage(NONCE, MODEL)
    assert usage.accept(
        _frame(
            "start", input_tokens=5, cache_creation_tokens=10, cache_5m=4, cache_1h=6
        )
    )

    assert usage.accept(
        _frame(
            "delta",
            output_tokens=2,
            cache_creation_tokens=10,
            cache_5m=3,
            cache_1h=7,
        )
    )
    rows, coverage = usage.snapshot(False)
    usage.advance()
    assert usage.accept(
        _frame(
            "start",
            response=2,
            input_tokens=2,
            cache_creation_tokens=5,
            cache_5m=2,
            cache_1h=3,
        )
    )
    assert usage.accept(
        _frame("delta", response=2, output_tokens=1, cache_creation_tokens=6)
    )
    second_rows, second_coverage = usage.snapshot(False)

    assert rows[0].cache_creation_by_ttl == {"5m": 4, "1h": 6}
    assert coverage.observation_gap
    assert second_rows[0].cache_creation_by_ttl is None
    assert second_coverage.observation_gap


def test_advance_accumulates_responses_and_enforces_limit_and_max_token() -> None:
    usage = PiUsage(NONCE, MODEL, installed=False)
    assert usage.accept(_frame("start", response=1, input_tokens=MAX_TOKEN))
    assert usage.accept(_frame("delta", response=1, output_tokens=4))
    assert usage.accept(_frame("end", response=1))

    usage.advance()
    first_id = usage.message_id()
    assert usage.accept(_frame("start", response=2, input_tokens=1))
    assert usage.accept(_frame("delta", response=2, output_tokens=2))
    assert usage.accept(_frame("end", response=2))
    usage.advance()
    over_limit = usage.accept(_frame("start", response=3, input_tokens=1))
    rows, coverage = usage.snapshot(True)

    assert first_id == f"pi-{NONCE}-2"
    assert not over_limit
    assert len(rows) == 1
    assert rows[0].input_tokens == MAX_TOKEN
    assert rows[0].output_tokens == 6
    assert coverage.observation_gap
    assert coverage.completeness == "partial"


def test_advance_before_end_notes_gap_and_installed_allows_six_responses() -> None:
    usage = PiUsage(NONCE, MODEL, installed=True)

    for response in range(1, 7):
        assert usage.accept(_frame("start", response=response, input_tokens=1))
        assert usage.accept(_frame("delta", response=response, output_tokens=1))
        if response < 6:
            assert usage.accept(_frame("end", response=response))
            usage.advance()
    unfinished_advance = PiUsage(NONCE, MODEL)
    assert unfinished_advance.accept(_frame("start", response=1, input_tokens=1))
    unfinished_advance.advance()
    _, unfinished_coverage = unfinished_advance.snapshot(True)
    usage.advance()
    beyond = usage.accept(_frame("start", response=7, input_tokens=1))

    assert unfinished_coverage.observation_gap
    assert not beyond
