from collections.abc import Iterator
from typing import cast

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    TextBudget,
    render_object,
)
from kora.engine.graph_output_policy import GraphOutputRefusal, OutputPublicationBinding
from kora.engine.graph_output_values import (
    CheckedInventorySources,
    require_checked_inventory_sources,
    saved_array,
    validate_inventory_inline_schema,
)
from kora.engine.graph_type_references import array_text
from kora.engine.graph_types import (
    decode_admitted_object,
    read_graph_type_contracts,
)
from kora.ir.json import JsonObject, JsonValue
from kora.ir.schema_locations import Location, schema_sites
from kora.ir.standard_output_preparation import (
    PreparedStandardOutput,
    StandardOutputInput,
    prepare_standard_output,
)
from kora.ir.standard_schema_policy import SchemaDomain, SchemaRefused
from kora.ir.structured_schema_evaluation_policy import bind_evaluation_policy
from kora.ir.structured_schema_input import (
    PreparedStructuredSchemaInput,
    StructuredSchemaPreparationInput,
)
from kora.ir.structured_schema_preparation import prepare_structured_schema_input
from kora.protocols.effective_artifact_type import (
    EffectiveArtifactType,
    EffectiveRefusal,
    prepare_effective_artifact_type,
)

CANDIDATE_FIELDS: frozenset[str] = frozenset(
    {
        "declared_type",
        "inline_schema",
        "execution_semantics",
        "checker_binding",
        "schema_validation",
    }
)
EXECUTABLE_REFERENCES: frozenset[str] = frozenset({"$ref", "$dynamicRef"})


def admit_inputs(
    ir_text: str,
    type_contracts: object,
    candidate: object,
    max_encoded_bytes: int,
    *,
    checked: CheckedInventorySources | None = None,
) -> tuple[str, str]:
    verified = require_checked_inventory_sources(checked)
    budget = TextBudget(max_encoded_bytes)
    types_text = (
        type_contracts if type(type_contracts) is str and verified is not None else None
    )
    if type(ir_text) is not str or (
        types_text is None and type(type_contracts) is not list
    ):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    budget.reserve(len(ir_text))
    if not ir_text.isascii() or type(candidate) is not dict:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    if types_text is None:
        types_text = array_text(cast(list[object], type_contracts), budget)
    else:
        budget.reserve(len(types_text))
    candidate_text = render_object(cast(dict[object, object], candidate), budget)
    if verified is not None:
        verified.require_match(ir_text, types_text)
    return types_text, candidate_text


def checked_inline(
    value: JsonValue,
    roots: dict[str, JsonObject],
    *,
    checked: CheckedInventorySources | None = None,
) -> JsonObject | bool | None:
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() != {"source", "schema"}:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    schema = value["schema"]
    if type(schema) is bool:
        return schema
    if not isinstance(schema, dict):
        raise GraphValueRejected(GraphValueFailure.INVALID)
    validate_inventory_inline_schema(
        schema, roots, Location(("inline_schema",)), checked=checked
    )
    return schema


def inline_targets(schema: JsonObject, uris: dict[str, str]) -> Iterator[str]:
    for position, _ in schema_sites(schema, Location(())):
        if not isinstance(position, dict):
            continue
        for keyword in EXECUTABLE_REFERENCES:
            reference = position.get(keyword)
            if isinstance(reference, str):
                base, _, _ = reference.partition("#")
                if base:
                    yield uris[base]


def record_targets(record: JsonObject) -> Iterator[str]:
    parent = record["parent"]
    if isinstance(parent, str):
        yield parent
    for value in cast(list[JsonValue], record["references"]):
        reference = cast(JsonObject, value)
        path = cast(list[JsonValue], reference["path"])
        if path[-1] in EXECUTABLE_REFERENCES:
            yield cast(str, reference["target_type"])


def select_records(
    records: list[JsonObject], declared: JsonValue, inline: JsonObject | bool | None
) -> list[JsonObject]:
    by_name = {cast(str, record["name"]): record for record in records}
    if type(declared) is not str or declared not in by_name:
        return []
    selected: set[str] = {declared}
    queue = [declared]
    if isinstance(inline, dict):
        uris = {"urn:kora:artifact:" + name.replace("/", ":"): name for name in by_name}
        for name in inline_targets(inline, uris):
            if name not in selected:
                selected.add(name)
                queue.append(name)
    cursor = 0
    while cursor < len(queue):
        for name in record_targets(by_name[queue[cursor]]):
            if name not in selected:
                selected.add(name)
                queue.append(name)
        cursor += 1
    return [
        {key: value for key, value in by_name[name].items() if key != "references"}
        for name in sorted(selected)
    ]


def checked_graph_schema_input(
    ir_text: str,
    type_contracts: object,
    candidate: object,
    *,
    max_encoded_bytes: int,
    checked: CheckedInventorySources | None = None,
) -> StandardOutputInput:
    types_text, candidate_text = admit_inputs(
        ir_text, type_contracts, candidate, max_encoded_bytes, checked=checked
    )
    saved = saved_array(types_text)
    owned = decode_admitted_object(candidate_text)
    if owned.keys() != CANDIDATE_FIELDS:
        raise GraphValueRejected(GraphValueFailure.INVALID)
    if checked is None:
        read_graph_type_contracts(
            ir_text, saved, max_encoded_bytes=len(ir_text) + len(types_text)
        )
    records = cast(list[JsonObject], saved)
    roots = {
        cast(str, record["name"]): cast(JsonObject, record["schema"])
        for record in records
    }
    inline = checked_inline(owned["inline_schema"], roots, checked=checked)
    selected = select_records(records, owned["declared_type"], inline)
    return StandardOutputInput(
        declared_type=owned["declared_type"],
        type_contracts=selected,
        inline_schema=owned["inline_schema"],
        execution_semantics=owned["execution_semantics"],
        checker_binding=owned["checker_binding"],
        schema_validation=owned["schema_validation"],
    )


def prepare_graph_schema(
    ir_text: str,
    type_contracts: object,
    candidate: object,
    *,
    max_encoded_bytes: int,
    checked: CheckedInventorySources | None = None,
) -> PreparedStructuredSchemaInput | PreparedStandardOutput | GraphOutputRefusal:
    value = checked_graph_schema_input(
        ir_text,
        type_contracts,
        candidate,
        max_encoded_bytes=max_encoded_bytes,
        checked=checked,
    )
    binding = value.schema_validation
    if (
        type(binding) is dict
        and cast(dict[object, object], binding).get("policy")
        == SchemaDomain.OUTPUT.value
    ):
        try:
            return prepare_standard_output(value)
        except SchemaRefused as refused:
            return EffectiveRefusal(refused.reason)
    policy = bind_evaluation_policy(value.schema_validation)
    return prepare_structured_schema_input(
        StructuredSchemaPreparationInput(
            declared_type=cast(str, value.declared_type),
            type_contracts=value.type_contracts,
            inline_schema=value.inline_schema,
            execution_semantics=cast(str, value.execution_semantics),
            checker_binding=cast(str, value.checker_binding),
            preparation_parameters=policy.preparation_parameters(),
        )
    )


def prepare_installed_graph_schema(
    ir_text: str,
    type_contracts: object,
    candidate: object,
    binding: OutputPublicationBinding,
    *,
    max_encoded_bytes: int,
    checked: CheckedInventorySources | None = None,
) -> GraphOutputRefusal | None:
    value = checked_graph_schema_input(
        ir_text,
        type_contracts,
        candidate,
        max_encoded_bytes=max_encoded_bytes,
        checked=checked,
    )
    prepared = prepare_effective_artifact_type(value, binding.behaviors)
    if isinstance(prepared, EffectiveRefusal):
        return prepared
    if not isinstance(prepared, EffectiveArtifactType):
        raise GraphValueRejected(GraphValueFailure.VERSION)
    return None
