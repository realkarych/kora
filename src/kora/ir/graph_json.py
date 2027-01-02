import json
import math
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from json.encoder import encode_basestring, encode_basestring_ascii
from types import MappingProxyType
from typing import cast

from pydantic_core import to_json

from kora.ir.json import JsonObject, JsonValue

NUMBER: re.Pattern[str] = re.compile(
    r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
)
PLAIN_ASCII: re.Pattern[str] = re.compile(r"""[\x00-\x1f\x7f"\\]""")
SHORT_ESCAPES: Mapping[str, str] = MappingProxyType(
    {'"': '"', "\\": "\\", "\b": "b", "\f": "f", "\n": "n", "\r": "r", "\t": "t"}
)


class GraphValueFailure(StrEnum):
    BUDGET = "graph value byte budget exceeded"
    INVALID = "invalid graph value representation"
    VERSION = "unsupported graph value encoding"


class GraphValueRejected(ValueError):
    def __init__(self, reason: GraphValueFailure) -> None:
        self.reason: GraphValueFailure = reason
        super().__init__(reason.value)


def _budget_failure() -> GraphValueRejected:
    return GraphValueRejected(GraphValueFailure.BUDGET)


@dataclass
class TextBudget:
    remaining: int
    ascii_only: bool = True
    exhausted: Callable[[], GraphValueRejected] = field(
        default=_budget_failure, kw_only=True, repr=False
    )

    def __post_init__(self) -> None:
        if type(self.remaining) is not int or self.remaining <= 0:
            raise self.exhausted()

    def reserve(self, count: int) -> None:
        if count > self.remaining:
            raise self.exhausted()
        self.remaining -= count

    def scratch(self, limit: int) -> "TextBudget":
        return TextBudget(limit, self.ascii_only, exhausted=self.exhausted)


def utf8_width(point: int) -> int:
    if point <= 0x7F:
        return 1
    if point <= 0x7FF:
        return 2
    if point <= 0xFFFF:
        return 3
    return 4


def quoted_character_width(character: str, ascii_only: bool = True) -> int:
    point = ord(character)
    if character in SHORT_ESCAPES:
        return 2
    if point < 0x20 or 0xD800 <= point <= 0xDFFF:
        return 6
    if ascii_only and point >= 0x7F:
        return 6 if point <= 0xFFFF else 12
    return utf8_width(point)


def plain_ascii_text(value: str) -> bool:
    return value.isascii() and PLAIN_ASCII.search(value) is None


def quoted(value: str, budget: TextBudget) -> str:
    if type(budget) is TextBudget and plain_ascii_text(value):
        budget.reserve(len(value) + 2)
    else:
        budget.reserve(2)
        for character in value:
            budget.reserve(quoted_character_width(character, budget.ascii_only))
    return (
        encode_basestring_ascii(value)
        if budget.ascii_only
        else encode_basestring(value)
        .encode("utf-8", "backslashreplace")
        .decode("utf-8")
    )


def scalar_text(value: object, budget: TextBudget) -> str:
    if type(value) is str:
        return quoted(value, budget)
    if type(value) is int:
        integer = value
        available = budget.remaining - (integer < 0)
        bits = integer.bit_length()
        if available < 1 or bits > 4 * available:
            raise budget.exhausted()
        if (bits * 30103) // 100000 + 1 > available and abs(integer) >= 10**available:
            raise budget.exhausted()
        rendered = to_json(integer).decode("ascii")
    elif value is None:
        rendered = "null"
    elif type(value) is bool:
        rendered = "true" if value else "false"
    elif type(value) is float and math.isfinite(value):
        rendered = json.dumps(value, allow_nan=False, separators=(",", ":"))
    else:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    budget.reserve(len(rendered))
    return rendered


@dataclass
class WriteFrame:
    identity: int
    entries: Iterator[tuple[object, object]]
    ending: str
    names: set[str] = field(default_factory=set[str])
    first: bool = True


def write_frame(value: object, budget: TextBudget, sort_keys: bool) -> WriteFrame:
    budget.reserve(2)
    if type(value) is dict:
        mapping = cast(dict[object, object], value)
        if sort_keys:
            if len(mapping) > (budget.remaining + 1) // 5:
                raise budget.exhausted()
            if any(type(key) is not str for key in mapping):
                raise GraphValueRejected(GraphValueFailure.INVALID)
            keys = sorted(cast(dict[str, object], value))
            return WriteFrame(id(mapping), ((key, mapping[key]) for key in keys), "}")
        return WriteFrame(id(mapping), iter(mapping.items()), "}")
    sequence = cast(list[object], value)
    return WriteFrame(id(value), iter(enumerate(sequence)), "]")


def render_object(
    value: object,
    budget: TextBudget,
    *,
    reject_aliases: bool = False,
    sort_keys: bool = False,
) -> str:
    if type(value) is not dict:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    root = cast(dict[object, object], value)
    frames = [write_frame(root, budget, sort_keys)]
    active = {id(root)}
    fragments = ["{"]
    while frames:
        frame = frames[-1]
        entry = next(frame.entries, None)
        if entry is None:
            fragments.append(frame.ending)
            if not reject_aliases:
                active.remove(frame.identity)
            frames.pop()
            continue
        if not frame.first:
            budget.reserve(1)
            fragments.append(",")
        frame.first = False
        key, member = entry
        if frame.ending == "}":
            if type(key) is not str:
                raise GraphValueRejected(GraphValueFailure.INVALID)
            budget.reserve(1)
            name = quoted(key, budget)
            decoded = key if key.isascii() else decoded_string(name, 0)[0]
            if decoded in frame.names:
                raise GraphValueRejected(GraphValueFailure.INVALID)
            frame.names.add(decoded)
            fragments.extend((name, ":"))
        if type(member) in (dict, list):
            if id(member) in active:
                raise GraphValueRejected(GraphValueFailure.INVALID)
            child = write_frame(member, budget, sort_keys)
            frames.append(child)
            active.add(child.identity)
            fragments.append("{" if child.ending == "}" else "[")
        else:
            fragments.append(scalar_text(member, budget))
    return "".join(fragments)


def render_deployment_ir(value: object, max_bytes: int) -> str:
    return render_object(value, TextBudget(max_bytes), sort_keys=True)


def integer_value(token: str) -> int:
    start = int(token.startswith("-"))
    value = 0
    for offset in range(start, len(token), 9):
        chunk = token[offset : offset + 9]
        value = value * 10 ** len(chunk) + int(chunk)
    return -value if start else value


def decoded_string(text: str, position: int) -> tuple[str, int]:
    return _read_string(text, position, json.JSONDecoder())


def _read_string(
    text: str, position: int, decoder: json.JSONDecoder
) -> tuple[str, int]:
    if not text.startswith('"', position):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    try:
        parsed: object
        parsed, end = decoder.raw_decode(text, position)
    except json.JSONDecodeError:
        raise GraphValueRejected(GraphValueFailure.INVALID) from None
    if not isinstance(parsed, str):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return parsed, end


@dataclass
class ReadFrame:
    container: JsonObject | list[JsonValue]
    first: bool = True


@dataclass
class ObjectReader:
    text: str
    position: int = 0
    allow_whitespace: bool = False

    def space(self) -> None:
        if self.allow_whitespace:
            while self.text[self.position : self.position + 1] in (
                " ",
                "\t",
                "\n",
                "\r",
            ):
                self.position += 1

    def take(self, expected: str) -> None:
        self.space()
        if not self.text.startswith(expected, self.position):
            raise GraphValueRejected(GraphValueFailure.INVALID)
        self.position += len(expected)

    def string(self) -> str:
        return self._string(json.JSONDecoder())

    def _string(self, decoder: json.JSONDecoder) -> str:
        self.space()
        value, self.position = _read_string(self.text, self.position, decoder)
        return value

    def value(self) -> JsonValue:
        return self._value(json.JSONDecoder())

    def _value(self, decoder: json.JSONDecoder) -> JsonValue:
        self.space()
        character = self.text[self.position : self.position + 1]
        if character == '"':
            return self._string(decoder)
        if character == "{":
            self.position += 1
            return {}
        if character == "[":
            self.position += 1
            return []
        for token, scalar in (("null", None), ("true", True), ("false", False)):
            if self.text.startswith(token, self.position):
                self.position += len(token)
                return scalar
        match = NUMBER.match(self.text, self.position)
        if match is None:
            raise GraphValueRejected(GraphValueFailure.INVALID)
        token = match.group()
        self.position = match.end()
        if "." not in token and "e" not in token and "E" not in token:
            return integer_value(token)
        number = float(token)
        if not math.isfinite(number):
            raise GraphValueRejected(GraphValueFailure.INVALID)
        return number

    def object(self) -> JsonObject:
        self.take("{")
        decoder = json.JSONDecoder()
        root: JsonObject = {}
        frames = [ReadFrame(root)]
        while frames:
            self.space()
            frame = frames[-1]
            container = frame.container
            ending = "}" if isinstance(container, dict) else "]"
            if self.text.startswith(ending, self.position):
                self.position += 1
                frames.pop()
                continue
            if not frame.first:
                self.take(",")
            frame.first = False
            if isinstance(container, dict):
                key = self._string(decoder)
                if key in container:
                    raise GraphValueRejected(GraphValueFailure.INVALID)
                self.take(":")
                value = self._value(decoder)
                container[key] = value
            else:
                value = self._value(decoder)
                container.append(value)
            if isinstance(value, dict | list):
                frames.append(ReadFrame(value))
        self.space()
        if self.position != len(self.text):
            raise GraphValueRejected(GraphValueFailure.INVALID)
        return root
