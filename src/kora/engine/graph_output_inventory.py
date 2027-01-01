from collections.abc import Iterator
from typing import cast

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    TextBudget,
)
from kora.db.types import DIGEST_LENGTH
from kora.engine.graph_native_outputs import derive_native_output
from kora.engine.graph_native_sources import VIEW_BYTES
from kora.engine.graph_output_policy import (
    GraphOutputRefusal,
    OutputPublicationBinding,
    read_output_policy,
)
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_output_values import (
    DecodedOutputInputs,
    GraphOutputContract,
    check_inventory_sources,
    output_path,
    saved_array,
)
from kora.engine.graph_outputs import derive_output, prepared_output
from kora.engine.graph_type_references import array_text
from kora.engine.graph_types import decode_admitted_object, read_document
from kora.ir.json import JsonObject, JsonValue
from kora.ir.personal_dag import supported_dag

_NATIVE_OUTPUT_TYPES = frozenset({"AgentSession", "CommandResult", "VcsRef"})
_ENTRY_OVERHEAD = len('{"path":,"contract":,"contract_digest":""}') + DIGEST_LENGTH
_SOURCE_SCRATCH_COPIES = 2
_IR_PASSES = 4
_TYPE_PASSES = 3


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


def _reserve_source_work(
    work: TextBudget, ir_size: int, types_size: int, outputs: int
) -> int:
    fixed = _IR_PASSES * ir_size + _TYPE_PASSES * types_size
    allowance = (outputs + 1) * ir_size + types_size
    work.reserve(min(fixed, allowance))
    return min(ir_size, max(0, allowance - fixed))


def derive_inventory(
    ir_text: str,
    types_text: str,
    budget: TextBudget,
    work: TextBudget,
    binding: OutputPublicationBinding | None,
    saved: list[JsonValue],
) -> str | GraphOutputRefusal:
    checked, records = check_inventory_sources(ir_text, types_text)
    source_size = len(ir_text) + len(types_text)
    raw = decode_admitted_object(ir_text)
    by_name = {cast(str, record["name"]): record for record in records}
    paths = sorted(array_text(path, budget) for path in inventory_paths(raw))
    personal_exports = False
    budget.reserve(min(len(paths), _SOURCE_SCRATCH_COPIES) * source_size)
    export_work = _reserve_source_work(work, len(ir_text), len(types_text), len(paths))
    budget.reserve(2)
    entries: list[str] = []
    native_texts: dict[str, str] = {}
    for index, path_text in enumerate(paths):
        budget.reserve(_ENTRY_OVERHEAD + 2 * len(path_text) + int(index > 0))
        work.reserve(len(types_text) + len(path_text))
        selected = output_path(saved_array(path_text))
        if len(selected) == 5 and selected[1] == "subgraphs" and not personal_exports:
            work.reserve(export_work)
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
        inputs = DecodedOutputInputs(
            raw, records, selected, budget.remaining, budget.scratch
        )
        if name == "AgentSession":
            budget.reserve(VIEW_BYTES)
        if name in _NATIVE_OUTPUT_TYPES:
            text = derive_native_output(inputs, inventory_texts=native_texts)
            result = GraphOutputContract.from_text(text)
        else:
            if not structured_ancestry(name, by_name):
                raise GraphValueRejected(GraphValueFailure.VERSION)
            policy = (
                source.policy()
                if isinstance(source, OutputPublicationBinding)
                else read_output_policy(source.get("schema_validation"))
            )
            text = derive_output(inputs, policy, checked=checked)
            result = prepared_output(
                ir_text,
                types_text,
                text,
                source_size + len(path_text) + inputs.remaining,
                binding,
                checked=checked,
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
    budget.exhausted = OutputInventoryExceeded
    types_text = capture_inventory_types(ir_text, type_contracts, budget)
    if type(binding) is not OutputPublicationBinding:
        raise GraphValueRejected(GraphValueFailure.VERSION)
    result = derive_inventory(
        ir_text, types_text, budget, budget.scratch(max_encoded_bytes), binding, []
    )
    if isinstance(result, str):
        budget.reserve(len(result))
    return result


def read_graph_output_inventory(
    ir_text: str, type_contracts: object, value: object, *, max_encoded_bytes: int
) -> str | GraphOutputRefusal:
    budget = TextBudget(max_encoded_bytes)
    types_text = capture_inventory_types(ir_text, type_contracts, budget)
    if type(value) is not list:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    text = array_text(cast(list[object], value), budget)
    expected = derive_inventory(
        ir_text,
        types_text,
        budget,
        TextBudget(max_encoded_bytes),
        None,
        saved_array(text),
    )
    if isinstance(expected, GraphOutputRefusal):
        return expected
    if text != expected:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return text
