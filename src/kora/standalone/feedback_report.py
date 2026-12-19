import json
import os
import re
import sys
from typing import cast

MAX_INPUT_BYTES = 1024 * 1024
MAX_MESSAGES = 1000
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_TOPICS = ("billing", "delivery")


class FeedbackInvalid(ValueError):
    pass


def _object(value: object, fields: set[str]) -> dict[str, object]:
    if type(value) is not dict or value.keys() != fields:
        raise FeedbackInvalid()
    return cast(dict[str, object], value)


def _items(value: object, maximum: int) -> list[object]:
    if type(value) is not list or not 1 <= len(cast(list[object], value)) <= maximum:
        raise FeedbackInvalid()
    return cast(list[object], value)


def _identifier(value: object) -> str:
    if type(value) is not str or not _IDENTIFIER.fullmatch(value):
        raise FeedbackInvalid()
    return value


def _customers(data: object) -> dict[str, str]:
    messages = _object(data, {"messages"})["messages"]
    customers: dict[str, str] = {}
    for item in _items(messages, MAX_MESSAGES):
        message = _object(item, {"id", "customer_id", "text"})
        identity = _identifier(message["id"])
        text = message["text"]
        if (
            identity in customers
            or type(text) is not str
            or not 0 < len(text) <= 16384
            or len(text.encode("utf-8")) > 16384
            or not text.strip()
        ):
            raise FeedbackInvalid()
        customers[identity] = _identifier(message["customer_id"])
    return customers


def validate_data(data: object) -> None:
    _customers(data)


def build_report(data: object, groups: object) -> dict[str, object]:
    messages = _customers(data)
    assigned: set[str] = set()
    counts: dict[str, int] = {}
    topics: dict[str, list[str]] = {}
    for item in _items(_object(groups, {"groups"})["groups"], len(_TOPICS)):
        group = _object(item, {"topic", "message_ids"})
        topic = group["topic"]
        if type(topic) is not str or topic not in _TOPICS or topic in topics:
            raise FeedbackInvalid()
        members: set[str] = set()
        for raw in _items(group["message_ids"], len(messages)):
            identity = _identifier(raw)
            if identity not in messages or identity in assigned:
                raise FeedbackInvalid()
            assigned.add(identity)
            members.add(identity)
        counts[topic] = len({messages[key] for key in members})
        topics[topic] = [key for key in messages if key in members]
    if len(assigned) != len(messages):
        raise FeedbackInvalid()
    return {
        "topics": [
            {"topic": topic, "customers": counts[topic], "message_ids": topics[topic]}
            for topic in sorted(topics, key=lambda name: (-counts[name], name))
        ]
    }


def candidate_ids(data: object) -> list[str]:
    if not isinstance(data, dict) or "items" not in data:
        raise FeedbackInvalid()
    seen: dict[str, None] = {}
    for item in _items(cast(dict[str, object], data)["items"], MAX_MESSAGES):
        if not isinstance(item, dict):
            raise FeedbackInvalid()
        key = _identifier(cast(dict[str, object], item).get("id"))
        if key in seen:
            raise FeedbackInvalid()
        seen[key] = None
    return list(seen)


def _chosen(candidates: list[str], selection: object) -> set[str]:
    if not isinstance(selection, dict):
        raise FeedbackInvalid()
    ids = cast(dict[str, object], selection).get("ids")
    if type(ids) is not list or len(cast(list[object], ids)) > len(candidates):
        raise FeedbackInvalid()
    chosen = {_identifier(value) for value in cast(list[object], ids)}
    if len(chosen) != len(cast(list[object], ids)) or not chosen.issubset(candidates):
        raise FeedbackInvalid()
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
        report = checked_report(request)
        output = json.dumps(report, sort_keys=True, separators=(",", ":")).encode(
            "ascii"
        )
    except (ValueError, RecursionError):
        return 65
    os.umask(0o077)
    with open("report.json", "xb") as stream:
        stream.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
