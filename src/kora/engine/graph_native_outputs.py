from typing import cast

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    TextBudget,
    render_object,
)
from kora.engine.graph_native_sources import VIEW_BYTES, agent_session_checker
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_output_values import (
    CheckedInventorySources,
    DecodedOutputInputs,
    GraphOutputContract,
    admit_output_inputs,
    general_closure,
    read_output_text,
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
    inputs: DecodedOutputInputs,
    saved_size: int = 0,
    *,
    inventory_texts: dict[str, str] | None = None,
) -> str:
    name = native_output_type(inputs.raw, inputs.path)
    by_name = {cast(str, record["name"]): record for record in inputs.records}
    if name not in by_name or by_name[name]["builtin_revision"] != "1":
        raise GraphValueRejected(GraphValueFailure.VERSION)
    budget = inputs.text_budget(inputs.remaining)
    if inventory_texts is not None and name in inventory_texts:
        text = inventory_texts[name]
        if name == "AgentSession":
            budget.reserve(VIEW_BYTES)
        budget.reserve(len(text))
        return text
    checker: JsonObject
    binding: str | None
    if name == "AgentSession":
        checker = agent_session_checker(
            inputs.text_budget(inputs.remaining - saved_size)
        )
        budget.reserve(VIEW_BYTES)
        binding = "kora.agent-session-view.v1"
    else:
        checker = {"kind": "declared_type", "name": name}
        binding = None
    text = render_object(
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
    if inventory_texts is not None:
        inventory_texts[name] = text
    return text


def build_graph_native_output_contract(
    ir_text: str,
    type_contracts: object,
    path: object,
    *,
    max_encoded_bytes: int,
    checked: CheckedInventorySources | None = None,
) -> GraphOutputContract:
    inputs = admit_output_inputs(
        ir_text, type_contracts, path, TextBudget(max_encoded_bytes)
    )
    text = derive_native_output(inputs.decode(checked))
    return GraphOutputContract.from_text(text)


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
    text = read_output_text(value, digest, budget)
    expected = derive_native_output(inputs.decode(), len(text))
    if text != expected:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return GraphOutputContract(text, digest)
