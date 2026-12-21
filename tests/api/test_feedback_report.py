import pytest

from kora.ir.parameter_issue import ParameterIssue, ParameterRule
from kora.standalone.feedback_report import (
    FeedbackInvalid,
    build_report,
    checked_report,
    validate_data,
)
from kora.standalone.report_result import selection_parameter_issue


def message(identity: str, customer: str) -> dict[str, str]:
    return {"id": identity, "customer_id": customer, "text": "Private complaint"}


def group(topic: str, *ids: str) -> dict[str, object]:
    return {"topic": topic, "message_ids": list(ids)}


def test_customer_count_is_distinct_per_topic_and_preserves_message_order() -> None:
    repeated = [f"M{i}" for i in range(30)]
    messages = [message(identity, "C1") for identity in repeated]
    messages.extend([message("M31", "C1"), message("M30", "C2")])
    groups = [
        group("billing", *reversed(repeated)),
        group("delivery", "M30", "M31"),
    ]

    result = build_report({"messages": messages}, {"groups": groups})

    assert result == {
        "topics": [
            {"topic": "delivery", "customers": 2, "message_ids": ["M31", "M30"]},
            {"topic": "billing", "customers": 1, "message_ids": repeated},
        ]
    }


def test_topic_name_breaks_customer_count_ties() -> None:
    data = {"messages": [message("M1", "C1"), message("M2", "C1")]}
    groups = {"groups": [group("delivery", "M1"), group("billing", "M2")]}

    result = build_report(data, groups)

    assert result == {
        "topics": [
            {"topic": "billing", "customers": 1, "message_ids": ["M2"]},
            {"topic": "delivery", "customers": 1, "message_ids": ["M1"]},
        ]
    }


@pytest.mark.parametrize(
    "groups",
    [
        [],
        [group("billing", "M1")],
        [group("billing", "M1", "M1")],
        [group("billing", "M1", "M2"), group("delivery", "M2")],
        [group("billing", "M1", "M3")],
        [group("billing", "M1", "")],
        [group("billing", "M1"), group("billing", "M2")],
        [group("billing", "M1", "M2"), group("delivery")],
        [group("other", "M1", "M2")],
        [{"topic": "billing", "message_ids": ["M1", 2]}],
        [{**group("billing", "M1", "M2"), "customers": 99}],
    ],
)
def test_rejects_invalid_classification(groups: object) -> None:
    data = {"messages": [message("M1", "C1"), message("M2", "C2")]}

    with pytest.raises(FeedbackInvalid):
        build_report(data, {"groups": groups})


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [message("M1", "C1"), message("M1", "C2")],
        [message("", "C1")],
        [message("M1", " ")],
        [message("M1", "C1"), {"id": "M2", "customer_id": "C2"}],
        [{**message("M1", "C1"), "text": ""}],
        [{**message("M1", "C1"), "text": "private-\ud800"}],
        [{**message("M1", "C1"), "text": "Ж" * 8193}],
        [{**message("M1", "C1"), "extra": True}],
        [message(str(i), "C1") for i in range(1001)],
    ],
)
def test_rejects_invalid_messages_before_classification(messages: object) -> None:
    data = {"messages": messages}

    with pytest.raises(FeedbackInvalid):
        validate_data(data)


def test_empty_answers_produce_an_empty_comparison() -> None:
    data = {"items": [{"id": "one"}], "request": "missing"}

    report = checked_report({"data": data, "left": {"ids": []}, "right": {"ids": []}})

    assert report == {"both": [], "left_only": [], "right_only": []}


@pytest.mark.parametrize(
    "answer",
    [{"ids": ["a", "a"]}, {"ids": ["other"]}, {"ids": [], "extra": []}],
)
@pytest.mark.parametrize("role", ["left", "right"])
def test_comparison_rejects_invalid_answers(role: str, answer: object) -> None:
    data = {"items": [{"id": "a"}, {"id": "b"}], "request": "match"}
    request: dict[str, object] = {
        "data": data,
        "left": {"ids": []},
        "right": {"ids": []},
    }
    request[role] = answer

    with pytest.raises(FeedbackInvalid):
        checked_report(request)


@pytest.mark.parametrize(
    ("groups", "reason", "code"),
    [
        ([], "invalid_report_input", 65),
        ([group("latency", "M1")], "invalid_topic", 66),
        ([group("billing", "private-id")], "unknown_message_id", 67),
        ([group("delivery", "M1", "M1")], "duplicate_message_id", 68),
        ([group("billing", "M1")], "missing_message_id", 69),
        ([group("billing", "M1"), group("billing", "M2")], "duplicate_topic", 70),
    ],
)
def test_report_validation_returns_only_safe_reasons(
    groups: object, reason: str, code: int
) -> None:
    data = {"messages": [message("M1", "C1"), message("M2", "C2")]}

    with pytest.raises(FeedbackInvalid) as caught:
        build_report(data, {"groups": groups})

    assert str(caught.value) == caught.value.reason == reason
    assert caught.value.failure.value == code


@pytest.mark.parametrize(
    ("identity", "rule"),
    [("M1", "duplicate_message_id"), ("private message id", "invalid_id")],
)
def test_message_id_failure_reports_only_the_affected_position(
    identity: str, rule: str
) -> None:
    messages = [message(f"M{index}", "C1") for index in range(5)]
    messages.append(message(identity, "C2"))

    with pytest.raises(FeedbackInvalid) as refused:
        validate_data({"messages": messages})

    assert refused.value.field_path == "params.messages[5].id"
    assert refused.value.rule == rule
    assert identity not in str(refused.value)


@pytest.mark.parametrize(
    ("payload", "path", "rule", "expected"),
    [
        (b"{}", "params.items", ParameterRule.REQUIRED, "array of 1..1000 items"),
        (
            b'{"items":[]}',
            "params.items",
            ParameterRule.MIN_ITEMS,
            "array of 1..1000 items",
        ),
        (
            b'{"items":[{"id":"private"},{"private":true}]}',
            "params.items[1].id",
            ParameterRule.REQUIRED,
            "identifier",
        ),
        (
            b'{"items":[{"id":null}]}',
            "params.items[0].id",
            ParameterRule.INVALID_ID,
            "identifier",
        ),
        (
            b'{"items":[{"id":"private"},{"id":"private"}]}',
            "params.items[1].id",
            ParameterRule.DUPLICATE_ITEM_ID,
            "unique identifier",
        ),
    ],
)
def test_candidate_expectations_distinguish_missing_and_invalid_fields(
    payload: bytes, path: str, rule: ParameterRule, expected: str
) -> None:
    issue = ParameterIssue(path, rule, expected)

    result = selection_parameter_issue(payload)

    assert result == issue
