from collections.abc import Iterator
from typing import cast

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    TextBudget,
)
from kora.db.types import DIGEST_LENGTH
from kora.engine.graph_native_outputs import (
    build_graph_native_output_contract,
    derive_native_output,
)
from kora.engine.graph_native_sources import VIEW_BYTES
from kora.engine.graph_output_policy import (
    GraphOutputRefusal,
    OutputPublicationBinding,
    read_output_policy,
)
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_output_values import (
    CheckedInventorySources,
    DecodedOutputInputs,
    GraphOutputContract,
    check_inventory_sources,
    output_path,
    read_output_source_records,
    saved_array,
)
from kora.engine.graph_outputs import (
    build_graph_output_contract,
    derive_output,
    prepared_output,
)
from kora.engine.graph_type_references import array_text
from kora.engine.graph_types import decode_admitted_object, read_document
from kora.ir.json import JsonObject, JsonValue
from kora.ir.personal_dag import supported_dag

_NATIVE_OUTPUT_TYPES = frozenset({"AgentSession", "CommandResult", "VcsRef"})
_ENTRY_OVERHEAD = len('{"path":,"contract":,"contract_digest":""}') + DIGEST_LENGTH


class OutputInventoryExceeded(GraphValueRejected):
    def __init__(self) -> None:
        super().__init__(GraphValueFailure.BUDGET)


def capture_inventory_types(
    ir_text: str, type_contracts: object, budget: TextBudget
) -> str:
    if type(ir_text) is not str or type(type_contracts) is not list:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    budget.reserve(len(ir_text))
    if not ir_text.isascii():
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return array_text(cast(list[object], type_contracts), budget)


def node_output_paths(body: JsonObject, prefix: list[str]) -> Iterator[list[str]]:
    for name, value in object_at(body, ["nodes"]).items():
        node = cast(JsonObject, value)
        for output in cast(JsonObject, node.get("outputs", {})):
            yield [*prefix, "nodes", name, "outputs", output]


def inventory_paths(raw: JsonObject) -> Iterator[list[str]]:
    graph = object_at(raw, ["graph"])
    yield from node_output_paths(graph, ["graph"])
    for name, value in cast(JsonObject, graph.get("subgraphs", {})).items():
        body = cast(JsonObject, value)
        prefix = ["graph", "subgraphs", name]
        yield from node_output_paths(body, prefix)
        for output in cast(JsonObject, body.get("outputs", {})):
            yield [*prefix, "outputs", output]


def structured_ancestry(name: str, records: dict[str, JsonObject]) -> bool:
    while name in records:
        parent = records[name]["parent"]
        if parent is None:
            return name == "StructuredOutput"
        name = cast(str, parent)
    return False


def _saved_contract(
    saved: list[JsonValue], index: int, path: list[str], name: str
) -> JsonObject:
    if index >= len(saved):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    entry = saved[index]
    if not isinstance(entry, dict) or tuple(entry) != (
        "path",
        "contract",
        "contract_digest",
    ):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    contract = entry["contract"]
    if (
        entry["path"] != path
        or not isinstance(contract, dict)
        or contract.get("declared_type") != name
    ):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return contract


def _restore_output(
    ir_text: str,
    types_text: str,
    inputs: DecodedOutputInputs,
    contract: JsonObject,
    checked: CheckedInventorySources | None,
    native_texts: dict[str, str],
    limit: int,
) -> GraphOutputContract | GraphOutputRefusal:
    if contract["declared_type"] in _NATIVE_OUTPUT_TYPES:
        text = derive_native_output(inputs, inventory_texts=native_texts)
        return GraphOutputContract.from_text(text)
    policy = read_output_policy(contract.get("schema_validation"))
    text = derive_output(inputs, policy, checked=checked)
    return prepared_output(ir_text, types_text, text, limit, checked=checked)


def derive_inventory(
    ir_text: str,
    types_text: str,
    budget: TextBudget,
    binding: OutputPublicationBinding | None,
    saved: list[JsonValue],
) -> str | GraphOutputRefusal:
    if binding is None:
        checked, records = check_inventory_sources(ir_text, types_text)
    else:
        checked = None
        records = read_output_source_records(ir_text, types_text)
    source_size = len(ir_text) + len(types_text)
    raw = decode_admitted_object(ir_text)
    by_name = {cast(str, record["name"]): record for record in records}
    paths = sorted(array_text(path, budget) for path in inventory_paths(raw))
    personal_exports = False
    budget.reserve(2)
    entries: list[str] = []
    native_texts: dict[str, str] = {}
    for index, path_text in enumerate(paths):
        budget.reserve(_ENTRY_OVERHEAD + len(path_text) + int(index > 0))
        input_size = source_size + len(path_text)
        budget.reserve(input_size)
        selected = output_path(saved_array(path_text))
        if len(selected) == 5 and selected[1] == "subgraphs" and not personal_exports:
            if not supported_dag(
                read_document(ir_text, TextBudget(len(ir_text))).graph
            ):
                raise GraphValueRejected(GraphValueFailure.VERSION)
            personal_exports = True
        name = cast(str, object_at(raw, selected)["type"])
        source = (
            binding
            if binding is not None
            else _saved_contract(saved, index, selected, name)
        )
        remaining = budget.remaining
        limit = input_size + remaining
        if name == "AgentSession":
            budget.reserve(VIEW_BYTES)
        if name not in _NATIVE_OUTPUT_TYPES and not structured_ancestry(name, by_name):
            raise GraphValueRejected(GraphValueFailure.VERSION)
        if isinstance(source, dict):
            inputs = DecodedOutputInputs(raw, records, selected, remaining)
            result = _restore_output(
                ir_text, types_text, inputs, source, checked, native_texts, limit
            )
        elif name in _NATIVE_OUTPUT_TYPES:
            result = build_graph_native_output_contract(
                ir_text, records, selected, max_encoded_bytes=limit
            )
        else:
            result = build_graph_output_contract(
                ir_text, records, selected, binding=source, max_encoded_bytes=limit
            )
        if isinstance(result, GraphOutputRefusal):
            return result
        budget.reserve(len(result.text))
        entries.append(
            '{"path":'
            + path_text
            + ',"contract":'
            + result.text
            + ',"contract_digest":"'
            + result.digest
            + '"}'
        )
    if binding is None and len(saved) != len(paths):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return "[" + ",".join(entries) + "]"


def build_graph_output_inventory(
    ir_text: str,
    type_contracts: object,
    *,
    binding: OutputPublicationBinding,
    max_encoded_bytes: int,
) -> str | GraphOutputRefusal:
    budget = TextBudget(max_encoded_bytes)
    types_text = capture_inventory_types(ir_text, type_contracts, budget)
    if type(binding) is not OutputPublicationBinding:
        raise GraphValueRejected(GraphValueFailure.VERSION)
    return derive_inventory(ir_text, types_text, budget, binding, [])


def read_graph_output_inventory(
    ir_text: str, type_contracts: object, value: object, *, max_encoded_bytes: int
) -> str | GraphOutputRefusal:
    budget = TextBudget(max_encoded_bytes)
    types_text = capture_inventory_types(ir_text, type_contracts, budget)
    if type(value) is not list:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    text = array_text(cast(list[object], value), budget)
    expected = derive_inventory(ir_text, types_text, budget, None, saved_array(text))
    if isinstance(expected, GraphOutputRefusal):
        return expected
    if text != expected:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return text
