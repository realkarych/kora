from collections.abc import Generator, Iterator
from contextlib import closing
from typing import Protocol, cast

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.events import (
    DocumentEndEvent,
    DocumentStartEvent,
    Event,
    MappingEndEvent,
    MappingStartEvent,
    ScalarEvent,
    SequenceEndEvent,
    SequenceStartEvent,
    StreamEndEvent,
    StreamStartEvent,
)
from ruamel.yaml.nodes import ScalarNode
from ruamel.yaml.resolver import VersionedResolver

from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import finite_float

YamlPath = tuple[str | int, ...]
YamlLines = dict[YamlPath, int]
MAX_SOURCE_LINES = 16_384


def _remember(
    lines: YamlLines, parent: YamlPath | None, key: str | int, event: Event
) -> YamlPath | None:
    if (
        parent is None
        or len(parent) >= 8
        or len(lines) >= MAX_SOURCE_LINES
        or (not parent and key != "graph")
        or (len(parent) == 1 and key not in ("nodes", "subgraphs"))
    ):
        return None
    path = (*parent, key)
    mark: object = getattr(event, "start_mark", None)
    line: object = getattr(mark, "line", None)
    if type(line) is int and line >= 0:
        lines[path] = line + 1
    return path


class YamlDocumentError(ValueError):
    def __init__(self, mark: object) -> None:
        super().__init__("invalid YAML")
        self.position: tuple[int, int] | None = None
        line: object = getattr(mark, "line", None)
        column: object = getattr(mark, "column", None)
        if type(line) is int and type(column) is int and min(line, column) >= 0:
            self.position = (line + 1, column + 1)


class _Parser(Protocol):
    def parse(self, stream: str) -> Generator[Event, None, None]: ...


class _Document(Protocol):
    version: tuple[int, int] | None
    tags: dict[str, str] | None


class _Node(Protocol):
    anchor: str | None
    tag: str | None


class _Scalar(Protocol):
    value: str
    style: str | None


class _Resolver(Protocol):
    def resolve(
        self, kind: type[ScalarNode], value: str, implicit: tuple[bool, bool]
    ) -> object: ...


def _scalar(event: _Scalar, resolver: _Resolver) -> JsonValue:
    text = event.value
    text.encode("utf-8")
    if event.style is not None:
        return text
    tag = str(resolver.resolve(ScalarNode, text, (True, False)))
    match tag:
        case (
            "tag:yaml.org,2002:str"
            | "tag:yaml.org,2002:timestamp"
            | "tag:yaml.org,2002:value"
        ):
            return text
        case "tag:yaml.org,2002:null":
            return None
        case "tag:yaml.org,2002:bool":
            return text.lower() == "true"
        case "tag:yaml.org,2002:int":
            literal = text.replace("_", "")
            base = 0 if literal.lstrip("+-").startswith(("0o", "0b", "0x")) else 10
            return int(literal, base)
        case "tag:yaml.org,2002:float":
            return finite_float(text.replace("_", ""))
        case _:
            raise ValueError


def _value(
    event: Event,
    events: Iterator[Event],
    resolver: _Resolver,
    lines: YamlLines,
    path: YamlPath | None,
) -> JsonValue:
    if not isinstance(event, (ScalarEvent, MappingStartEvent, SequenceStartEvent)):
        raise ValueError
    node = cast("_Node", event)
    if node.anchor is not None or node.tag is not None:
        raise ValueError
    if isinstance(event, ScalarEvent):
        return _scalar(cast("_Scalar", event), resolver)
    if isinstance(event, SequenceStartEvent):
        items: list[JsonValue] = []
        while not isinstance(item := next(events), SequenceEndEvent):
            child = _remember(lines, path, len(items), item)
            items.append(_value(item, events, resolver, lines, child))
        return items
    fields: JsonObject = {}
    while not isinstance(key := next(events), MappingEndEvent):
        if not isinstance(key, ScalarEvent):
            raise ValueError
        name = _value(key, events, resolver, lines, path)
        if not isinstance(name, str) or name in fields:
            raise YamlDocumentError(getattr(key, "start_mark", None))
        child = _remember(lines, path, name, key)
        fields[name] = _value(next(events), events, resolver, lines, child)
    return fields


def read_yaml_document(text: str, lines: YamlLines | None = None) -> JsonValue:
    parser = cast("_Parser", YAML(typ="safe", pure=True))
    try:
        with closing(parser.parse(text)) as events:
            if not isinstance(next(events), StreamStartEvent):
                raise ValueError
            start = next(events)
            if not isinstance(start, DocumentStartEvent):
                raise ValueError
            header = cast("_Document", start)
            if header.version not in (None, (1, 2)) or header.tags:
                raise ValueError
            resolver = cast("_Resolver", VersionedResolver(version=(1, 2)))
            document = _value(
                next(events), events, resolver, lines if lines is not None else {}, ()
            )
            if not isinstance(next(events), DocumentEndEvent) or not isinstance(
                next(events), StreamEndEvent
            ):
                raise ValueError
            return document
    except YAMLError as error:
        raise YamlDocumentError(getattr(error, "problem_mark", None)) from None
    except (AssertionError, OverflowError, StopIteration):
        raise ValueError from None
