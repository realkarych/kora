import hashlib
from typing import cast

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    ObjectReader,
    TextBudget,
    render_object,
)
from kora.engine.graph_native_sources import VIEW_BYTES, agent_session_checker
from kora.engine.graph_output_sources import object_at, output_path
from kora.engine.graph_output_values import (
    CheckedInventorySources,
    GraphOutputContract,
    OutputInputs,
    admit_output_inputs,
    general_closure,
    read_output_source_records,
    saved_array,
)
from kora.ir.json import JsonObject
from kora.ir.output_schemas import is_native_output_role


def native_output_type(raw: JsonObject, path: list[str]) -> str:
    node = object_at(raw, path[:-2])
    declaration = object_at(raw, path)
    name = declaration["type"]
    kind = node["kind"]
    if (
        "schema" in declaration
        or not isinstance(name, str)
        or not isinstance(kind, str)
        or not is_native_output_role(kind, path[-1], name)
    ):
        raise GraphValueRejected(GraphValueFailure.VERSION)
    return name


def derive_native_output(
    inputs: OutputInputs,
    saved_size: int = 0,
    *,
    checked: CheckedInventorySources | None = None,
) -> str:
    records = read_output_source_records(
        inputs.ir_text, inputs.types_text, checked=checked
    )
    path = output_path(saved_array(inputs.path_text))
    name = native_output_type(ObjectReader(inputs.ir_text).object(), path)
    by_name = {cast(str, record["name"]): record for record in records}
    if name not in by_name or by_name[name]["builtin_revision"] != "1":
        raise GraphValueRejected(GraphValueFailure.VERSION)
    budget = TextBudget(inputs.remaining)
    checker: JsonObject
    binding: str | None
    if name == "AgentSession":
        checker = agent_session_checker(TextBudget(inputs.remaining - saved_size))
        budget.reserve(VIEW_BYTES)
        binding = "kora.agent-session-view.v1"
    else:
        checker = {"kind": "declared_type", "name": name}
        binding = None
    return render_object(
        {
            "execution_semantics": "kora.execution.v1",
            "declared_type": name,
            "type_contracts": general_closure([name], [], by_name),
            "inline_schema": None,
            "checker_binding": binding,
            "checker": checker,
            "validation": {"kind": "published_builtin", "name": name},
        },
        budget,
    )


def build_graph_native_output_contract(
    ir_text: str, type_contracts: object, path: object, *, max_encoded_bytes: int
) -> GraphOutputContract:
    inputs = admit_output_inputs(
        ir_text, type_contracts, path, TextBudget(max_encoded_bytes)
    )
    return native_output_contract(inputs)


def native_output_contract(
    inputs: OutputInputs, *, checked: CheckedInventorySources | None = None
) -> GraphOutputContract:
    text = derive_native_output(inputs, checked=checked)
    return GraphOutputContract(text, hashlib.sha256(text.encode("ascii")).hexdigest())


def read_graph_native_output_contract(
    ir_text: str,
    type_contracts: object,
    path: object,
    value: object,
    digest: str,
    *,
    max_encoded_bytes: int,
) -> GraphOutputContract:
    budget = TextBudget(max_encoded_bytes)
    inputs = admit_output_inputs(ir_text, type_contracts, path, budget)
    text = render_object(value, budget)
    if (
        type(digest) is not str
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
    ):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    if hashlib.sha256(text.encode("ascii")).hexdigest() != digest:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    expected = derive_native_output(inputs, len(text))
    if text != expected:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return GraphOutputContract(text, digest)
