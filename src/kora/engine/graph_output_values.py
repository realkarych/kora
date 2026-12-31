import hashlib
from dataclasses import dataclass
from typing import cast

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    TextBudget,
    render_object,
)
from kora.db.types import DIGEST_LENGTH
from kora.engine.graph_output_sources import output_path
from kora.engine.graph_type_references import array_text
from kora.engine.graph_types import (
    decode_admitted_object,
    read_document,
    read_graph_type_contracts,
)
from kora.ir.json import JsonObject, JsonValue
from kora.ir.output_schemas import validate_output_schemas

_CHECKED_INVENTORY_SOURCES = object()


@dataclass(frozen=True, slots=True, repr=False)
class GraphOutputContract:
    text: str
    digest: str

    @classmethod
    def from_text(cls, text: str) -> "GraphOutputContract":
        return cls(text, _output_digest(text))


def _output_digest(text: str) -> str:
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def read_output_text(value: object, digest: str, budget: TextBudget) -> str:
    text = render_object(value, budget)
    if (
        type(digest) is not str
        or len(digest) != DIGEST_LENGTH
        or any(character not in "0123456789abcdef" for character in digest)
    ):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    if _output_digest(text) != digest:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return text


@dataclass(frozen=True, slots=True, repr=False)
class DecodedOutputInputs:
    raw: JsonObject
    records: list[JsonObject]
    path: list[str]
    remaining: int


@dataclass(frozen=True, slots=True, repr=False)
class OutputInputs:
    ir_text: str
    types_text: str
    path_text: str
    remaining: int

    def decode(
        self, checked: "CheckedInventorySources | None" = None
    ) -> DecodedOutputInputs:
        records = read_output_source_records(
            self.ir_text, self.types_text, checked=checked
        )
        path = output_path(saved_array(self.path_text))
        return DecodedOutputInputs(
            decode_admitted_object(self.ir_text), records, path, self.remaining
        )


@dataclass(frozen=True, slots=True, repr=False, init=False)
class CheckedInventorySources:
    _ir_text: str
    _types_text: str

    def __init__(self, ir_text: str, types_text: str, *, issuer: object) -> None:
        if hasattr(self, "_ir_text"):
            raise AttributeError("checked inventory sources are immutable")
        if issuer is not _CHECKED_INVENTORY_SOURCES:
            raise TypeError("inventory sources require complete verification")
        object.__setattr__(self, "_ir_text", ir_text)
        object.__setattr__(self, "_types_text", types_text)

    def require_match(self, ir_text: str, types_text: str) -> None:
        if ir_text != self._ir_text or types_text != self._types_text:
            raise GraphValueRejected(GraphValueFailure.INVALID)


def read_output_source_records(
    ir_text: str, types_text: str, *, checked: CheckedInventorySources | None = None
) -> list[JsonObject]:
    if checked is not None:
        checked.require_match(ir_text, types_text)
        return cast(list[JsonObject], saved_array(types_text))
    document = read_document(ir_text, TextBudget(len(ir_text)))
    records = cast(list[JsonObject], saved_array(types_text))
    canonical = read_graph_type_contracts(
        ir_text, records, max_encoded_bytes=len(ir_text) + len(types_text)
    )
    if (
        canonical != types_text
        or not validate_output_schemas(document).output_schemas_valid
    ):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return records


def check_inventory_sources(
    ir_text: str, types_text: str
) -> tuple[CheckedInventorySources, list[JsonObject]]:
    records = read_output_source_records(ir_text, types_text)
    return CheckedInventorySources(
        ir_text, types_text, issuer=_CHECKED_INVENTORY_SOURCES
    ), records


def admit_output_inputs(
    ir_text: str, type_contracts: object, path: object, budget: TextBudget
) -> OutputInputs:
    if (
        type(ir_text) is not str
        or type(type_contracts) is not list
        or type(path) is not list
    ):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    budget.reserve(len(ir_text))
    if not ir_text.isascii():
        raise GraphValueRejected(GraphValueFailure.INVALID)
    types_text = array_text(cast(list[object], type_contracts), budget)
    path_text = array_text(cast(list[object], path), budget)
    return OutputInputs(ir_text, types_text, path_text, budget.remaining)


def saved_array(text: str) -> list[JsonValue]:
    value = decode_admitted_object('{"v":' + text + "}")["v"]
    if not isinstance(value, list):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return value


def general_closure(
    chain: list[str], references: list[JsonValue], records: dict[str, JsonObject]
) -> list[JsonObject]:
    selected = set(chain)
    queue = list(chain)
    for reference in references:
        name = cast(JsonObject, reference)["target_type"]
        if isinstance(name, str) and name not in selected:
            selected.add(name)
            queue.append(name)
    cursor = 0
    while cursor < len(queue):
        record = records[queue[cursor]]
        parent = record["parent"]
        if isinstance(parent, str) and parent not in selected:
            selected.add(parent)
            queue.append(parent)
        for reference in cast(list[JsonValue], record["references"]):
            name = cast(str, cast(JsonObject, reference)["target_type"])
            if name not in selected:
                selected.add(name)
                queue.append(name)
        cursor += 1
    return [records[name] for name in sorted(selected)]
