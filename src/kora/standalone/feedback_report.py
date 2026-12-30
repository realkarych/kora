import json
import os
import re
import sys
from enum import IntEnum
from typing import cast

MAX_INPUT_BYTES = 1024 * 1024
MAX_MESSAGES = 1000
_ITEMS_EXPECTED = f"array of 1..{MAX_MESSAGES} items"
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_MAX_TOPICS = 128
_DEFAULT_TOPICS = ("billing", "delivery")


class ReportFailure(IntEnum):
    INVALID_REPORT_INPUT = 65
    INVALID_TOPIC = 66
    UNKNOWN_MESSAGE_ID = 67
    DUPLICATE_MESSAGE_ID = 68
    MISSING_MESSAGE_ID = 69
    DUPLICATE_TOPIC = 70
    UNKNOWN_CANDIDATE_ID = 71
    DUPLICATE_CANDIDATE_ID = 72

    @property
    def reason(self) -> str:
        return self.name.lower()


class FeedbackInvalid(ValueError):
    def __init__(
        self,
        rule: str = "schema",
        field_path: str = "params",
        expected: str | None = None,
        *,
        failure: ReportFailure = ReportFailure.INVALID_REPORT_INPUT,
    ) -> None:
        self.failure = failure
        self.reason = failure.reason
        super().__init__(self.reason)
        self.rule = rule
        self.field_path = field_path
        self.expected = expected


def _valid_text(text: object) -> bool:
    if type(text) is not str or not 0 < len(text) <= 16384 or not text.strip():
        return False
    try:
        return len(text.encode("utf-8")) <= 16384
    except UnicodeEncodeError:
        return False


def _object(value: object, fields: set[str], path: str = "params") -> dict[str, object]:
    if type(value) is not dict:
        raise FeedbackInvalid("type", path, "object")
    if value.keys() != fields:
        for name in sorted(fields):
            if name not in value:
                raise FeedbackInvalid("required", f"{path}.{name}", "required field")
        raise FeedbackInvalid("additionalProperties", path, "no additional properties")
    return cast(dict[str, object], value)


def _items(value: object, maximum: int, path: str = "params") -> list[object]:
    expected = _ITEMS_EXPECTED if maximum == MAX_MESSAGES else None
    if type(value) is not list:
        raise FeedbackInvalid("type", path, expected)
    if not value:
        raise FeedbackInvalid("minItems", path, expected)
    if len(cast(list[object], value)) > maximum:
        raise FeedbackInvalid("maxItems", path, expected)
    return cast(list[object], value)


def _identifier(value: object, path: str = "params") -> str:
    if type(value) is not str or not _IDENTIFIER.fullmatch(value):
        raise FeedbackInvalid("invalid_id", path, "identifier")
    return value


def _customers(data: object) -> dict[str, str]:
    messages = _object(data, {"messages"})["messages"]
    customers: dict[str, str] = {}
    for index, item in enumerate(_items(messages, MAX_MESSAGES, "params.messages")):
        path = f"params.messages[{index}]"
        message = _object(item, {"id", "customer_id", "text"}, path)
        identity = _identifier(message["id"], path + ".id")
        if identity in customers:
            raise FeedbackInvalid(
                "duplicate_message_id",
                path + ".id",
                "unique identifier",
                failure=ReportFailure.DUPLICATE_MESSAGE_ID,
            )
        text = message["text"]
        if not _valid_text(text):
            raise FeedbackInvalid(
                "invalid_text",
                path + ".text",
                "nonblank string up to 16384 UTF-8 bytes",
            )
        customers[identity] = _identifier(message["customer_id"], path + ".customer_id")
    return customers


def validate_data(data: object) -> None:
    _customers(data)


def _topic_rules(value: object) -> tuple[tuple[str, ...], ...]:
    rules: list[tuple[str, ...]] = []
    names: set[str] = set()
    for row in _items(value, MAX_MESSAGES + 1):
        choices = tuple(_identifier(name) for name in _items(row, _MAX_TOPICS))
        names.update(choices)
        if len(set(choices)) != len(choices) or len(names) > _MAX_TOPICS:
            raise FeedbackInvalid()
        rules.append(choices)
    return tuple(rules)


def build_report(data: object, groups: object) -> dict[str, object]:
    return _rank(data, groups, (_DEFAULT_TOPICS,))


def _rank(
    data: object, groups: object, rules: tuple[tuple[str, ...], ...]
) -> dict[str, object]:
    messages = _customers(data)
    assigned: set[str] = set()
    counts: dict[str, int] = {}
    topics: dict[str, list[str]] = {}
    limit = max(len(_DEFAULT_TOPICS), len({name for row in rules for name in row}))
    entries = _items(_object(groups, {"groups"})["groups"], limit)
    for index, item in enumerate(entries):
        group = _object(item, {"topic", "message_ids"})
        topic = group["topic"]
        allowed = rules[min(index, len(rules) - 1)]
        if type(topic) is not str or topic not in allowed:
            raise FeedbackInvalid(failure=ReportFailure.INVALID_TOPIC)
        if topic in topics:
            raise FeedbackInvalid(failure=ReportFailure.DUPLICATE_TOPIC)
        members: set[str] = set()
        for raw in _items(group["message_ids"], MAX_MESSAGES):
            identity = _identifier(raw)
            if identity not in messages:
                raise FeedbackInvalid(failure=ReportFailure.UNKNOWN_MESSAGE_ID)
            if identity in assigned:
                raise FeedbackInvalid(failure=ReportFailure.DUPLICATE_MESSAGE_ID)
            assigned.add(identity)
            members.add(identity)
        counts[topic] = len({messages[key] for key in members})
        topics[topic] = [key for key in messages if key in members]
    if len(assigned) != len(messages):
        raise FeedbackInvalid(failure=ReportFailure.MISSING_MESSAGE_ID)
    return {
        "topics": [
            {"topic": topic, "customers": counts[topic], "message_ids": topics[topic]}
            for topic in sorted(topics, key=lambda name: (-counts[name], name))
        ]
    }


def candidate_ids(data: object) -> list[str]:
    if not isinstance(data, dict):
        raise FeedbackInvalid("type", "params", "object")
    if "items" not in data:
        raise FeedbackInvalid("required", "params.items", _ITEMS_EXPECTED)
    seen: dict[str, None] = {}
    items = _items(cast(dict[str, object], data)["items"], MAX_MESSAGES, "params.items")
    for index, item in enumerate(items):
        path = f"params.items[{index}]"
        if not isinstance(item, dict):
            raise FeedbackInvalid("type", path, "object")
        if "id" not in item:
            raise FeedbackInvalid("required", path + ".id", "identifier")
        key = _identifier(cast(dict[str, object], item)["id"], path + ".id")
        if key in seen:
            raise FeedbackInvalid(
                "duplicate_item_id",
                path + ".id",
                "unique identifier",
                failure=ReportFailure.DUPLICATE_CANDIDATE_ID,
            )
        seen[key] = None
    return list(seen)


def _chosen(candidates: list[str], selection: object) -> set[str]:
    if not isinstance(selection, dict):
        raise FeedbackInvalid()
    ids = cast(dict[str, object], selection).get("ids")
    if type(ids) is not list or len(cast(list[object], ids)) > MAX_MESSAGES:
        raise FeedbackInvalid()
    chosen = {_identifier(value) for value in cast(list[object], ids)}
    if len(chosen) != len(cast(list[object], ids)):
        raise FeedbackInvalid(failure=ReportFailure.DUPLICATE_CANDIDATE_ID)
    if not chosen.issubset(candidates):
        raise FeedbackInvalid(failure=ReportFailure.UNKNOWN_CANDIDATE_ID)
    return chosen


def selection_report(data: object, selection: object, mode: str) -> dict[str, object]:
    candidates = candidate_ids(data)
    chosen = _chosen(candidates, selection)
    ordered = [key for key in candidates if key in chosen]
    if mode == "matches":
        return {"selected": ordered}
    if mode == "suggestions":
        return {"review": candidates, "suggested": ordered}
    raise FeedbackInvalid()


def worker_report(request: dict[str, object]) -> dict[str, object]:
    if request.keys() != {"request", "topics"}:
        return checked_report(request)
    inputs = _object(request["request"], {"data", "groups"})
    return _rank(inputs["data"], inputs["groups"], _topic_rules(request["topics"]))


def checked_report(request: dict[str, object]) -> dict[str, object]:
    if request.keys() == {"data", "groups"}:
        return build_report(request["data"], request["groups"])
    for mode in ("matches", "suggestions"):
        if request.keys() == {"data", mode}:
            return selection_report(request["data"], request[mode], mode)
    if request.keys() != {"data", "left", "right"}:
        raise FeedbackInvalid()
    candidates = candidate_ids(request["data"])
    left = _chosen(candidates, _object(request["left"], {"ids"}))
    right = _chosen(candidates, _object(request["right"], {"ids"}))
    return {
        "both": [key for key in candidates if key in left and key in right],
        "left_only": [key for key in candidates if key in left and key not in right],
        "right_only": [key for key in candidates if key in right and key not in left],
    }


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise FeedbackInvalid()
    return result


def _main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise FeedbackInvalid()
        document: object = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if type(document) is not dict:
            raise FeedbackInvalid()
        request = cast(dict[str, object], document)
        if sys.flags.isolated and sys.argv == ["-c"]:
            report = worker_report(request)
        else:
            report = checked_report(request)
        output = json.dumps(report, sort_keys=True, separators=(",", ":")).encode(
            "ascii"
        )
    except FeedbackInvalid as error:
        return error.failure.value
    except (ValueError, RecursionError):
        return ReportFailure.INVALID_REPORT_INPUT.value
    os.umask(0o077)
    with open("report.json", "xb") as stream:
        stream.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
