from typing import cast

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    TextBudget,
    render_object,
)
from kora.engine.graph_output_policy import (
    GraphOutputRefusal,
    OutputPublicationBinding,
    read_output_policy,
)
from kora.engine.graph_output_sources import (
    GraphOutputSource,
    graph_output_source,
)
from kora.engine.graph_output_values import (
    CheckedInventorySources,
    DecodedOutputInputs,
    admit_output_inputs,
    general_closure,
    read_output_text,
    require_checked_inventory_sources,
    saved_array,
)
from kora.engine.graph_output_values import (
    GraphOutputContract as GraphOutputContract,
)
from kora.engine.graph_schema_preparation import (
    prepare_graph_schema,
    prepare_installed_graph_schema,
)
from kora.engine.graph_type_references import array_text, root_reference_text
from kora.engine.graph_types import decode_admitted_object
from kora.ir.json import JsonObject, JsonValue


def declared_chain(name: str, records: dict[str, JsonObject]) -> list[str]:
    chain: list[str] = []
    seen: set[str] = set()
    while name in records and name not in seen:
        seen.add(name)
        chain.append(name)
        record = records[name]
        parent = record["parent"]
        if parent is None:
            if name != "StructuredOutput" or record["builtin_revision"] != "1":
                break
            chain.reverse()
            return chain
        name = cast(str, parent)
    raise GraphValueRejected(GraphValueFailure.INVALID)


def role(name: str | None) -> JsonObject:
    return (
        {"kind": "inline_schema"}
        if name is None
        else {"kind": "type_schema", "name": name}
    )


def constraint_text(chain: list[str], inline: bool, budget: TextBudget) -> str:
    budget.reserve(2)
    texts: list[str] = []
    for name in chain:
        budget.reserve(int(bool(texts)))
        texts.append(render_object(role(name), budget))
    if inline:
        budget.reserve(int(bool(texts)))
        texts.append(render_object(role(None), budget))
    return "[" + ",".join(texts) + "]"


def effective_text(
    source: GraphOutputSource,
    records: list[JsonObject],
    budget: TextBudget,
    schema_validation: JsonObject,
) -> str:
    by_name = {cast(str, record["name"]): record for record in records}
    chain = declared_chain(source.declared_type, by_name)
    references: list[JsonValue] = []
    if source.inline is not None:
        roots = {
            name: cast(JsonObject, record["schema"]) for name, record in by_name.items()
        }
        uris = {"urn:kora:artifact:" + name.replace("/", ":"): name for name in roots}
        references = saved_array(
            root_reference_text(
                source.inline, None, roots, uris, budget.scratch(budget.remaining)
            )
        )
    selected = general_closure(chain, references, by_name)
    header = render_object(
        {
            "execution_semantics": "kora.execution.v1",
            "declared_type": source.declared_type,
            "checker_binding": "kora.structured-output-view.v1",
        },
        budget,
    )
    budget.reserve(len(',"type_contracts":'))
    types = array_text(selected, budget)
    budget.reserve(len(',"inline_schema":'))
    if source.inline is None:
        budget.reserve(4)
        inline = "null"
    else:
        inline = render_object(
            {
                "origin": source.origin,
                "source": source.source,
                "schema": source.inline,
                "references": references,
            },
            budget,
        )
    budget.reserve(len(',"checker":'))
    checker = render_object(
        role(
            None
            if source.declared_type == "StructuredOutput" and source.inline is not None
            else source.declared_type
        ),
        budget,
    )
    budget.reserve(len(',"constraints":'))
    constraints = constraint_text(chain, source.inline is not None, budget)
    budget.reserve(len(',"schema_validation":'))
    policy = render_object(schema_validation, budget)
    return (
        header[:-1]
        + ',"type_contracts":'
        + types
        + ',"inline_schema":'
        + inline
        + ',"checker":'
        + checker
        + ',"constraints":'
        + constraints
        + ',"schema_validation":'
        + policy
        + "}"
    )


def derive_output(
    inputs: DecodedOutputInputs,
    policy: JsonObject,
    *,
    checked: CheckedInventorySources | None = None,
) -> str:
    verified = require_checked_inventory_sources(checked)
    roots = {
        cast(str, record["name"]): cast(JsonObject, record["schema"])
        for record in inputs.records
    }
    source = graph_output_source(inputs.raw, inputs.path, roots, checked=verified)
    return effective_text(
        source, inputs.records, inputs.text_budget(inputs.remaining), policy
    )


def prepared_output(
    ir_text: str,
    records: list[JsonObject] | str,
    text: str,
    max_encoded_bytes: int,
    binding: OutputPublicationBinding | None = None,
    *,
    checked: CheckedInventorySources | None = None,
) -> GraphOutputContract | GraphOutputRefusal:
    saved = decode_admitted_object(text)
    inline = saved["inline_schema"]
    candidate: JsonObject = {
        "declared_type": saved["declared_type"],
        "inline_schema": None
        if inline is None
        else {
            "source": cast(JsonObject, inline)["source"],
            "schema": cast(JsonObject, inline)["schema"],
        },
        "execution_semantics": saved["execution_semantics"],
        "checker_binding": saved["checker_binding"],
        "schema_validation": saved["schema_validation"],
    }
    prepared = (
        prepare_graph_schema(
            ir_text,
            records,
            candidate,
            max_encoded_bytes=max_encoded_bytes,
            checked=checked,
        )
        if binding is None
        else prepare_installed_graph_schema(
            ir_text,
            records,
            candidate,
            binding,
            max_encoded_bytes=max_encoded_bytes,
            checked=checked,
        )
    )
    if isinstance(prepared, GraphOutputRefusal):
        return prepared
    return GraphOutputContract.from_text(text)


def build_graph_output_contract(
    ir_text: str,
    type_contracts: object,
    path: object,
    *,
    binding: OutputPublicationBinding,
    max_encoded_bytes: int,
) -> GraphOutputContract | GraphOutputRefusal:
    if type(binding) is not OutputPublicationBinding:
        raise GraphValueRejected(GraphValueFailure.VERSION)
    inputs = admit_output_inputs(
        ir_text, type_contracts, path, TextBudget(max_encoded_bytes)
    )
    decoded = inputs.decode()
    text = derive_output(decoded, binding.policy())
    return prepared_output(ir_text, decoded.records, text, max_encoded_bytes, binding)


def read_graph_output_contract(
    ir_text: str,
    type_contracts: object,
    path: object,
    value: object,
    digest: str,
    *,
    max_encoded_bytes: int,
) -> GraphOutputContract | GraphOutputRefusal:
    budget = TextBudget(max_encoded_bytes)
    inputs = admit_output_inputs(ir_text, type_contracts, path, budget)
    text = read_output_text(value, digest, budget)
    policy = read_output_policy(decode_admitted_object(text).get("schema_validation"))
    decoded = inputs.decode()
    expected = derive_output(decoded, policy)
    if text != expected:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    return prepared_output(ir_text, decoded.records, text, max_encoded_bytes)
