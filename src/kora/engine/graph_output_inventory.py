from collections.abc import Iterator
from typing import cast

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    ObjectReader,
    TextBudget,
)
from kora.engine.graph_native_outputs import build_graph_native_output_contract
from kora.engine.graph_native_sources import VIEW_BYTES
from kora.engine.graph_output_policy import (
    GraphOutputRefusal,
    OutputPublicationBinding,
    read_output_policy,
)
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_output_values import (
    admit_output_inputs,
    check_inventory_sources,
    read_output_source_records,
    saved_array,
)
from kora.engine.graph_outputs import (
    build_graph_output_contract,
    derive_output,
    prepared_output,
)
from kora.engine.graph_type_references import array_text
from kora.engine.graph_types import read_document
from kora.ir.json import JsonObject, JsonValue
from kora.ir.personal_dag import supported_dag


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
    raw = ObjectReader(ir_text).object()
    by_name = {cast(str, record["name"]): record for record in records}
    paths: list[str] = []
    personal_exports = False
    for path in inventory_paths(raw):
        paths.append(array_text(path, budget))
    paths.sort()
    budget.reserve(2)
    entries: list[str] = []
    for index, path_text in enumerate(paths):
        budget.reserve(
            len('{"path":,"contract":,"contract_digest":""}')
            + 64
            + len(path_text)
            + int(bool(entries))
        )
        prepaid = source_size + len(path_text)
        budget.reserve(prepaid)
        selected = cast(list[str], saved_array(path_text))
        if len(selected) == 5 and selected[1] == "subgraphs" and not personal_exports:
            if not supported_dag(
                read_document(ir_text, TextBudget(len(ir_text))).graph
            ):
                raise GraphValueRejected(GraphValueFailure.VERSION)
            personal_exports = True
        name = cast(str, object_at(raw, selected)["type"])
        if binding is None:
            if index >= len(saved):
                raise GraphValueRejected(GraphValueFailure.INVALID)
            entry = saved[index]
            if (
                not isinstance(entry, dict)
                or tuple(entry) != ("path", "contract", "contract_digest")
                or entry["path"] != selected
                or not isinstance(entry["contract"], dict)
                or entry["contract"].get("declared_type") != name
            ):
                raise GraphValueRejected(GraphValueFailure.INVALID)
        if name == "AgentSession":
            budget.reserve(VIEW_BYTES)
            prepaid += VIEW_BYTES
        limit = prepaid + budget.remaining
        if name in {"AgentSession", "CommandResult", "VcsRef"}:
            result = build_graph_native_output_contract(
                ir_text, records, selected, max_encoded_bytes=limit, checked=checked
            )
        elif structured_ancestry(name, by_name):
            if binding is not None:
                result = build_graph_output_contract(
                    ir_text,
                    records,
                    selected,
                    binding=binding,
                    max_encoded_bytes=limit,
                )
            else:
                entry = saved[index]
                if not isinstance(entry, dict) or not isinstance(
                    entry.get("contract"), dict
                ):
                    raise GraphValueRejected(GraphValueFailure.INVALID)
                contract = cast(JsonObject, entry["contract"])
                policy = read_output_policy(contract.get("schema_validation"))
                inputs = admit_output_inputs(
                    ir_text, records, selected, TextBudget(limit)
                )
                text, leaf_records = derive_output(inputs, policy, checked=checked)
                result = prepared_output(
                    ir_text, leaf_records, text, limit, checked=checked
                )
        else:
            raise GraphValueRejected(GraphValueFailure.VERSION)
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
