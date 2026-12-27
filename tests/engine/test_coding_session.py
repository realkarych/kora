import pytest

from kora.engine.agent_records import AgentRecordsRefused, checked_session_metadata
from kora.ir.json import JsonObject, JsonValue


def session(harness: str, turns: JsonValue, digest: str | None) -> JsonObject:
    return {
        "metadata": {
            "harness": harness,
            "provenance": {"image_digest": digest},
            "stop_reason": "completed",
            "turns": turns,
        },
        "denials": {"complete": True, "items": [], "total": 0},
    }


@pytest.mark.parametrize("turns", [1, 2, 128])
def test_personal_pi_session_accepts_bounded_turn_counts(turns: int) -> None:
    record = session("pi", turns, None)

    approved = checked_session_metadata(record, harness="pi", personal=True)

    assert approved == record["metadata"]


@pytest.mark.parametrize(
    ("harness", "personal", "digest", "turns"),
    [
        ("pi", False, None, 2),
        ("codex", False, None, 2),
        ("codex", True, None, 2),
        ("pi", True, "sha256:" + "a" * 64, 2),
        ("pi", True, None, True),
        ("pi", True, None, 0),
        ("pi", True, None, 129),
        ("pi", True, None, 1.0),
        ("pi", True, None, "1"),
    ],
)
def test_rejects_out_of_contract_turns(
    harness: str, personal: bool, digest: str | None, turns: JsonValue
) -> None:
    record = session(harness, turns, digest)

    with pytest.raises(AgentRecordsRefused) as caught:
        checked_session_metadata(
            record, harness=harness, image_digest=digest, personal=personal
        )

    assert str(caught.value) == ""
